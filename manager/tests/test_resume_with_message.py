import argparse
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import worker_hub as hub
from dispatch import cli, engine


class ResumeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.prompt = self.root / 'assignment.txt'
        self.prompt.write_text('original assignment', encoding='utf-8')
        self.cfg = {'lanes': {'terra': {'provider': 'codex', 'model': 'm', 'effort': 'high'}},
                    'executables': {'codex': sys.executable}, 'default_timeout': 10}
        self.args = argparse.Namespace(workspace=str(self.root), timeout=10, lane='terra',
                                       prompt_file=str(self.prompt), category='test',
                                       resume_job='prior', resume_message='boom failed')

    def prior(self, lane='terra', tid='T-1'):
        directory = self.root / 'prior'
        directory.mkdir(exist_ok=True)
        hub.save(directory / 'job.json', {'lane': lane})
        (directory / 'stdout.jsonl').write_text(
            json.dumps({'type': 'thread.started', 'thread_id': tid}) if tid else '', encoding='utf-8')

    def create(self):
        return hub.create_job(self.args, self.cfg, jobs_root=self.root)

    def test_resumed_job(self):
        self.prior()
        directory = self.create()
        record = json.loads((directory / 'job.json').read_text(encoding='utf-8'))
        self.assertEqual(record['resume_mode'], 'resumed')
        self.assertEqual(record['resume_thread_id'], 'T-1')
        self.assertIsNone(record['resume_reason'])
        for value in ('exec', 'resume', 'T-1'):
            self.assertIn(value, record['command'])
        prompt = (directory / 'prompt.txt').read_text(encoding='utf-8')
        self.assertTrue(prompt.startswith('boom failed'))
        self.assertNotIn(hub.WORKER_PREFIX, prompt)

    def test_fresh_reasons_and_prompt(self):
        for reason in ('different lane', 'provider cannot resume', 'no thread id', 'no prior job'):
            with self.subTest(reason=reason):
                self.args.resume_job = 'missing' if reason == 'no prior job' else 'prior'
                self.cfg['lanes']['terra']['provider'] = 'fake' if reason == 'provider cannot resume' else 'codex'
                if reason != 'no prior job':
                    self.prior(lane='other' if reason == 'different lane' else 'terra',
                               tid=None if reason == 'no thread id' else 'T-1')
                with patch.object(hub, 'command', return_value=['fake']):
                    directory = self.create()
                record = json.loads((directory / 'job.json').read_text(encoding='utf-8'))
                self.assertEqual(record['resume_mode'], 'fresh')
                self.assertEqual(record['resume_reason'], reason)
                prompt = (directory / 'prompt.txt').read_text(encoding='utf-8')
                self.assertTrue(prompt.startswith(hub.WORKER_PREFIX))
                for value in (hub.RESUME_FRESH_HEADER, 'boom failed', 'original assignment'):
                    self.assertIn(value, prompt)

    def test_execute_resumed_environment(self):
        self.prior()
        directory = self.create()
        env_file = self.root / 'env.txt'
        script = self.root / 'helper.py'
        script.write_text('import json, os, pathlib, sys\n'
                          'text = sys.stdin.read()\n'
                          'pathlib.Path(sys.argv[1]).write_text(os.environ.get("WORKER_HUB_JOB", ""))\n'
                          'print(json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": text + "\\nSTATUS: COMPLETE"}}))\n', encoding='utf-8')
        record = json.loads((directory / 'job.json').read_text(encoding='utf-8'))
        record['command'] = [sys.executable, str(script), str(env_file)]
        hub.save(directory / 'job.json', record)
        with patch.object(hub, 'config', return_value=self.cfg):
            result = hub.execute(directory)
        self.assertEqual(result['status'], 'completed')
        self.assertEqual(result['worker_status'], 'complete')
        self.assertTrue(hub.last_message(directory / 'stdout.jsonl').startswith('boom failed'))
        self.assertEqual(env_file.read_text(), directory.name)
        with self.assertRaises(engine.RecursionGuardError):
            engine.check_recursion_guard({'WORKER_HUB_JOB': directory.name})

    def test_continuation_uses_saved_thread(self):
        directory = self.root / 'job'
        directory.mkdir()
        (directory / 'stdout.jsonl').write_text(json.dumps({'type': 'item.completed', 'item': {'type': 'agent_message', 'text': 'partial'}}) + '\n', encoding='utf-8')
        (directory / 'stderr.txt').write_text('', encoding='utf-8')
        record = {'status': 'completed', 'lane': 'terra', 'rounds': 1, 'timeout': 600,
                  'workspace': str(self.root), 'resume_thread_id': 'saved-thread'}
        fake = [sys.executable, '-c', 'import json; print(json.dumps({"type":"item.completed","item":{"type":"agent_message","text":"STATUS: COMPLETE"}}))']
        with patch.object(hub, 'config', return_value=self.cfg), patch.object(hub, 'resume_command', return_value=fake) as resume:
            hub.continue_rounds(directory, record, directory / 'job.json', time.monotonic())
        self.assertEqual(resume.call_args.args[2], 'saved-thread')
        self.assertEqual(record['continuations'][0]['worker_status'], 'complete')

    def test_cli_requires_both_options(self):
        with patch.object(engine.os, 'environ', {}):
            self.assertEqual(cli.main(['resubmit', 'p', '--resume']), 2)
            self.assertEqual(cli.main(['resubmit', 'p', '--message-file', str(self.prompt)]), 2)

    def test_resubmit_validates_before_loading(self):
        with patch.object(engine.os, 'environ', {}), patch.object(engine, 'load_runtime_context') as load:
            with self.assertRaises(engine.DispatcherConfigError):
                engine.resubmit_packet('p', resume=True, message='  ', wait=True)
            with self.assertRaises(engine.DispatcherConfigError):
                engine.resubmit_packet('p', resume=True, message='x', wait=False)
            load.assert_not_called()


if __name__ == '__main__':
    unittest.main()
