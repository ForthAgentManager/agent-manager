import argparse
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import worker_hub as hub


class WorkerTests(unittest.TestCase):
    def test_run_streams_prompt_and_does_not_mark_verified(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prompt = root / 'input.txt'
            prompt.write_text('literal $() ` & " prompt', encoding='utf-8')
            # A stdin lane: agy lanes take the prompt as an argument instead (test_run_files_e2e).
            args = argparse.Namespace(workspace=str(root), timeout=10, lane='worker', prompt_file=str(prompt), category='editing')
            fake = [sys.executable, '-c', 'import sys,json; print(json.dumps({"model":"test-model", "prompt":sys.stdin.read()}))']
            with patch.object(hub, 'JOBS_ROOT', root / 'jobs'), patch.object(hub, 'command', return_value=fake):
                directory = hub.create_job(args, {'lanes': {'worker': {'provider':'fake','model':'requested'}}, 'default_timeout':10})
                record = hub.execute(directory)
            self.assertEqual(record['status'], 'completed')
            self.assertEqual(record['reviews'], [])
            self.assertEqual(record['resolved_models'], ['test-model'])
            output = json.loads((directory / 'stdout.jsonl').read_text())
            self.assertEqual(output['prompt'], hub.WORKER_PREFIX + prompt.read_text())

    def test_timeout_and_missing_executable_are_infrastructure(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'prompt.txt').write_text('test')
            record = {'command':[sys.executable,'-c','import time; time.sleep(30)'], 'workspace':temporary, 'timeout':0.1, 'reviews':[]}
            hub.save(directory / 'job.json', record)
            result = hub.execute(directory)
            self.assertEqual(result['status'], 'timeout')
            self.assertFalse(result['reviews'])
            record['command'] = [str(directory / 'nonexistent.exe')]
            hub.save(directory / 'job.json', record)
            self.assertEqual(hub.execute(directory)['status'], 'infrastructure_failure')

    def test_escalation_separates_infrastructure_and_latest_review(self):
        records = [{'lane':'flash-high','category':'build','reviews':[{'outcome':o}]} for o in ('quota','infrastructure_failure','reasoning_failure')]
        self.assertNotIn('Escalate', hub.advise(records)[0]['advice'])
        records.append({'lane':'flash-high','category':'build','reviews':[{'outcome':'reasoning_failure'}]})
        self.assertIn('Escalate', hub.advise(records)[0]['advice'])
        records[-1]['reviews'].append({'outcome':'pass'})
        self.assertNotIn('Escalate', hub.advise(records)[0]['advice'])
        records.append({'lane':'luna','category':'design','reviews':[{'outcome':'scope_failure'}]})
        self.assertIn('Escalate', hub.advise(records)[1]['advice'])

    def test_agy_response_reports_completion(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'out'
            path.write_text(json.dumps({'status': 'SUCCESS', 'response': 'ready\nSTATUS: COMPLETE'}))
            self.assertEqual(hub.worker_status(hub.last_message(path)), 'complete')
            self.assertEqual(hub.resolved_models(path), [])

    def test_models_require_structured_identity(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'out'
            path.write_text('{"text":"I am Pro"}\n{"modelUsage":{"sonnet-real":{}}}\n')
            self.assertEqual(hub.resolved_models(path), ['sonnet-real'])

    def test_native_failed_result_is_not_cli_completion(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'prompt.txt').write_text('test')
            hub.save(directory / 'job.json', {'command':[sys.executable,'-c','print(\'{"type":"result","is_error":true}\')'], 'workspace':temporary, 'timeout':10, 'reviews':[]})
            result = hub.execute(directory)
            self.assertEqual(result['exit_code'], 0)
            self.assertEqual(result['status'], 'cli_failed')

    def test_reconnects_are_not_native_errors_and_status_line_is_read(self):
        with tempfile.TemporaryDirectory() as temporary:
            path = Path(temporary) / 'out'
            path.write_text('{"type":"thread.started","thread_id":"t-1"}\n'
                            '{"type":"error","message":"Reconnecting... 2/5 (workspace routing discovery timed out)"}\n'
                            '{"type":"item.completed","item":{"type":"agent_message","text":"done\\nSTATUS: COMPLETE"}}\n')
            self.assertFalse(hub.native_error(path))
            self.assertEqual(hub.thread_id(path), 't-1')
            self.assertEqual(hub.worker_status(hub.last_message(path)), 'complete')
            with path.open('a') as f:
                f.write('{"type":"turn.failed"}\n')
            self.assertTrue(hub.native_error(path))
        self.assertEqual(hub.worker_status('x\nSTATUS: INCOMPLETE: blocked'), 'incomplete')
        self.assertEqual(hub.worker_status('I will hand back'), 'unknown')
        self.assertEqual(hub.worker_status('**STATUS: COMPLETE**'), 'complete')

    def test_codex_lane_resumes_until_complete(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'prompt.txt').write_text('task')
            first = ('import sys; sys.stdin.read(); print(\'{"type":"thread.started","thread_id":"t-9"}\'); '
                     'print(\'{"type":"item.completed","item":{"type":"agent_message","text":"partial"}}\')')
            resume = [sys.executable, '-c', 'import sys,json; p=sys.stdin.read(); print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"finished\\nSTATUS: COMPLETE"}}))']
            hub.save(directory / 'job.json', {'command': [sys.executable, '-c', first], 'workspace': temporary, 'timeout': 600,
                                               'reviews': [], 'lane': 'terra'})
            cfg = {'lanes': {'terra': {'provider': 'codex', 'model': 'm', 'effort': 'high', 'continue_rounds': 2}}}
            with patch.object(hub, 'config', return_value=cfg), patch.object(hub, 'resume_command', return_value=resume) as rc:
                result = hub.execute(directory)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(result['worker_status'], 'complete')
            self.assertEqual(len(result['continuations']), 1)
            self.assertEqual(rc.call_args[0][2], 't-9')
            self.assertEqual(result['continuations'][0]['worker_status'], 'complete')

    def test_status_is_running_during_a_resume_round(self):
        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            (directory / 'prompt.txt').write_text('task')
            first = ('import sys; sys.stdin.read(); print(\'{"type":"thread.started","thread_id":"t-2"}\'); '
                     'print(\'{"type":"item.completed","item":{"type":"agent_message","text":"partial"}}\')')
            probe = ('import sys,json,pathlib; sys.stdin.read(); s=json.loads(pathlib.Path(sys.argv[1]).read_text())["status"]; '
                     'print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"seen "+s+"\\nSTATUS: COMPLETE"}}))')
            resume = [sys.executable, '-c', probe, str(directory / 'job.json')]
            hub.save(directory / 'job.json', {'command': [sys.executable, '-c', first], 'workspace': temporary, 'timeout': 600,
                                               'reviews': [], 'lane': 'terra'})
            cfg = {'lanes': {'terra': {'provider': 'codex', 'model': 'm', 'effort': 'high', 'continue_rounds': 1}}}
            with patch.object(hub, 'config', return_value=cfg), patch.object(hub, 'resume_command', return_value=resume):
                result = hub.execute(directory)
            self.assertIn('seen running', hub.last_message(directory / 'stdout.jsonl'))
            self.assertEqual(result['status'], 'completed')

    def test_codex_options_skip_user_config_and_apps(self):
        args = hub.codex_options({'model': 'gpt-x', 'effort': 'xhigh'})
        self.assertIn('--ignore-user-config', args)
        self.assertIn('apps', args[args.index('--disable') + 1])
        self.assertIn('model_reasoning_effort=xhigh', args)

    def test_paths_and_invalid_timeout_rejected(self):
        with self.assertRaises(ValueError):
            hub.job_path('../outside')
        args = argparse.Namespace(workspace=str(hub.ROOT), timeout=0)
        with self.assertRaises(ValueError):
            hub.create_job(args, {})

    def test_worker_hub_job_env_in_execute_and_resume_and_dispatch_id(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            prompt = root / 'input.txt'
            prompt.write_text('task', encoding='utf-8')
            first = (
                'import os, sys, json; sys.stdin.read(); '
                'print(json.dumps({"type":"thread.started","thread_id":"t-env"})); '
                'print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"env1=" + os.environ.get("WORKER_HUB_JOB","")}}))'
            )
            resume_script = (
                'import os, sys, json; sys.stdin.read(); '
                'print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"env2=" + os.environ.get("WORKER_HUB_JOB","") + "\\nSTATUS: COMPLETE"}}))'
            )
            args = argparse.Namespace(workspace=str(root), timeout=600, lane='terra', prompt_file=str(prompt), category='impl')
            cfg = {'lanes': {'terra': {'provider': 'codex', 'model': 'gpt-6.1-terra', 'effort': 'high', 'continue_rounds': 1}}, 'default_timeout': 600}
            with patch.object(hub, 'JOBS_ROOT', root / 'jobs'), \
                 patch.object(hub, 'command', return_value=[sys.executable, '-c', first]), \
                 patch.object(hub, 'config', return_value=cfg), \
                 patch.object(hub, 'resume_command', return_value=[sys.executable, '-c', resume_script]):
                directory = hub.create_job(args, cfg, dispatch_id='pkt-123.1')
                job_data = json.loads((directory / 'job.json').read_text(encoding='utf-8'))
                self.assertEqual(job_data['dispatch_id'], 'pkt-123.1')
                result = hub.execute(directory)
            self.assertEqual(result['status'], 'completed')
            self.assertEqual(result['worker_status'], 'complete')
            lines = [json.loads(l) for l in (directory / 'stdout.jsonl').read_text(encoding='utf-8').splitlines() if l.strip()]
            texts = [l['item']['text'] for l in lines if l.get('type') == 'item.completed']
            self.assertEqual(texts[0], f'env1={directory.name}')
            self.assertEqual(texts[1], f'env2={directory.name}\nSTATUS: COMPLETE')

    def test_terra_medium_in_config_json(self):
        cfg = hub.config()
        self.assertIn('terra-medium', cfg['lanes'])
        spec = cfg['lanes']['terra-medium']
        self.assertEqual(spec['model'], 'gpt-6.1-terra')
        self.assertEqual(spec['effort'], 'medium')
        self.assertEqual(spec['continue_rounds'], 3)


if __name__ == '__main__':
    unittest.main()
