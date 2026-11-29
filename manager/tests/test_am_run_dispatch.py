import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from dispatch import am_run
from dispatch.am_runner import DispatchRunner
from dispatch.projects import add_project, add_project_check, is_project_registered
from dispatch.run_control import approve_run, start_run
from dispatch.state import ensure_worktree


class DispatchRunTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.state = self.root / 'state'
        self.checks = self.root / 'checks'
        self.git(self.repo, 'init')
        self.git(self.repo, 'config', 'user.name', 'Test')
        self.git(self.repo, 'config', 'user.email', 'test' + '@' + 'example.invalid')
        self.git(self.repo, 'config', 'core.autocrlf', 'false')
        (self.repo / 'initial').write_text('initial', encoding='utf-8')
        self.git(self.repo, 'add', '.')
        self.git(self.repo, 'commit', '-m', 'initial')
        add_project(self.state, self.repo)
        self.path = self.root / 'sample.run.py'
        self.log = self.root / 'checks.log'
        helper = self.root / 'helper.py'
        helper.write_text("import sys\nfrom pathlib import Path\np = Path(sys.argv[1])\nwith p.open('a', encoding='utf-8') as f: f.write(sys.argv[2] + '\\n')\n", encoding='utf-8')
        saved = {key: os.environ.pop(key) for key in ('WORKER_HUB_JOB', 'DISPATCH_PACKET') if key in os.environ}
        try:
            for name in ('build', 'launch'):
                add_project_check(self.state, self.repo, name, argv=[sys.executable, str(helper), str(self.log), name], checks_dir=self.checks)
        finally:
            os.environ.update(saved)

    def git(self, cwd, *args):
        return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout

    def write_run(self, steps, **extra):
        data = {'PROJECT': str(self.repo), 'STEPS': steps, **extra}
        self.path.write_text(''.join(f'{key} = {value!r}\n' for key, value in data.items()) + 'raise SystemExit(am_run.main(__file__))\n', encoding='utf-8')

    def clean_env(self):
        return patch.dict(os.environ, {k: v for k, v in os.environ.items() if k not in ('WORKER_HUB_JOB', 'DISPATCH_PACKET')}, clear=True)

    def records(self):
        return [json.loads(line) for line in (self.root / 'sample.run.jsonl').read_text(encoding='utf-8').splitlines()]

    def test_runner_packet_and_resume(self):
        calls = []
        def submit(*args, **kwargs):
            calls.append((args, kwargs))
            return 0, {'status': 'completed', 'lane': 'terra-high', 'resolved_models': ['gpt-x']}
        runner = DispatchRunner(run_name='sample', workspace=self.repo, state_dir=self.state, checks_dir=self.checks, submit_fn=submit, resubmit_fn=submit)
        session, _ = runner.start('the prompt', step={'id': 's1', 'scope': ['a']})
        packet = json.loads((self.state / 'am_packets' / 'sample' / session / 'packet.json').read_text(encoding='utf-8'))
        self.assertEqual(packet['budget']['usd'], 0)
        self.assertEqual((packet['origin']['kind'], packet['isolation'], packet['write_scope'], packet['mode']), ('am_run', 'none', ['a'], 'implement'))
        self.assertEqual(Path(packet['brief_file']).read_text(encoding='utf-8'), 'the prompt')
        self.assertEqual((runner.lane, runner.model), ('terra-high', 'gpt-x'))
        runner.resume(session, 'msg')
        self.assertEqual(calls[1][0], (session,))
        self.assertEqual({key: calls[1][1][key] for key in ('wait', 'resume', 'message')}, {'wait': True, 'resume': True, 'message': 'msg'})

    def test_quota(self):
        self.write_run([{'id': 'one', 'text': 'change', 'scope': ['src'], 'checks': ['launch'], 'evidence': []}])
        calls = []
        def submit(packet, **kwargs):
            calls.append(packet)
            return 4, {'status': 'queued', 'reasons': ['pool paused']}
        runner = DispatchRunner(run_name='sample', workspace=self.repo, state_dir=self.state, submit_fn=submit)
        with self.clean_env():
            self.assertEqual(am_run.main(self.path, runner=runner, state_dir=self.state, checks_dir=self.checks), 2)
        self.assertEqual(self.records()[0]['status'], 'quota')
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0]['budget']['usd'], 0)

    def test_warmup_order_and_project_checks(self):
        steps = [{'id': 'one', 'text': 'change', 'scope': ['bin', 'src'], 'checks': ['launch'], 'evidence': []},
                 {'id': 'two', 'text': 'change', 'scope': ['src'], 'checks': ['launch'], 'evidence': []}]
        self.write_run(steps, BUILD_CHECK='build')
        outer = self
        class Runner:
            wants_step = True
            lane = 'test'
            model = 'mock'
            def start(self, prompt, step):
                (outer.repo / 'src').mkdir(exist_ok=True)
                (outer.repo / 'src' / 'file').write_text(step['id'], encoding='utf-8')
                if step['id'] == 'one':
                    (outer.repo / 'bin').mkdir()
                    (outer.repo / 'bin' / 'app.exe').write_bytes(b'exe')
                outer.git(outer.repo, 'add', '-A')
                outer.git(outer.repo, 'commit', '-m', step['id'])
                return 'session', ''
            def resume(self, session, message):
                raise AssertionError(message)
        def warmup(exe, timeout):
            with self.log.open('a', encoding='utf-8') as stream:
                stream.write('warmup:' + Path(exe).relative_to(self.repo).as_posix() + '\n')
            return 0, 'ok'
        with self.clean_env():
            self.assertEqual(am_run.main(self.path, runner=Runner(), state_dir=self.state, checks_dir=self.checks, warmup=warmup), 0)
        self.assertEqual(self.log.read_text(encoding='utf-8').splitlines(), ['build', 'warmup:bin/app.exe', 'launch', 'build', 'launch'])
        self.assertIn('warmup bin/app.exe', (self.root / 'sample.run.log').read_text(encoding='utf-8'))
        self.assertEqual([r['warmed'] for r in self.records()], [['bin/app.exe'], []])

    def test_refusals(self):
        self.write_run([])
        class Runner:
            def start(self, *args, **kwargs):
                raise AssertionError('runner called')
        with self.clean_env():
            self.assertEqual(am_run.main(self.path, runner=Runner(), state_dir=None), 5)
            self.assertEqual(am_run.main(self.path, runner=Runner(), state_dir=self.root / 'empty', checks_dir=self.checks), 5)
            with patch.dict(os.environ, {'WORKER_HUB_JOB': 'job'}):
                self.assertEqual(am_run.main(self.path, runner=Runner(), state_dir=self.state, checks_dir=self.checks), 5)

    def test_registered_worktree(self):
        worktree, _ = ensure_worktree(self.state, self.repo, 'am-x')
        self.addCleanup(lambda: subprocess.run(['git', 'worktree', 'remove', '--force', str(worktree)], cwd=self.repo, capture_output=True))
        self.assertTrue(is_project_registered(self.state, worktree)[1])
        other = self.state / 'worktrees' / 'other'
        other.mkdir()
        self.git(other, 'init')
        self.assertFalse(is_project_registered(self.state, other)[1])

    def test_launcher_receives_state_dir(self):
        self.write_run([{'id': 'one', 'text': 'change', 'scope': ['src'], 'checks': ['launch'], 'evidence': []}])
        self.assertTrue(approve_run(self.path, state_dir=self.state, checks_dir=self.checks)['ok'])
        launches = []
        worktree = self.root / 'fake-worktree'
        worktree.mkdir()
        def launch(cmd, cwd, log_path):
            launches.append(cmd)
            return 12345
        result = start_run(self.path, state_dir=self.state, checks_dir=self.checks, launcher=launch,
                           worktree_fn=lambda state, project, name: (worktree, 'branch'))
        self.assertTrue(result['ok'], result)
        cmd = launches[0]
        # start_run resolves both paths (the runner starts in manager/); on Windows the temp
        # folder may be an 8.3 short name, which resolve() expands, so compare resolved paths.
        self.assertEqual(cmd[cmd.index('--state-dir') + 1], str(self.state.resolve()))
        self.assertEqual(cmd[cmd.index('--checks-dir') + 1], str(self.checks.resolve()))


if __name__ == '__main__':
    unittest.main()
