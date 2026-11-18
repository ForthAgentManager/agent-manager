"""Tests for run approval and process control."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

from dispatch import am_run
from dispatch.projects import add_project, add_project_check
from dispatch.run_control import approve_run, start_run, run_status, stop_run

ROOT = Path(__file__).resolve().parents[1]


class RunCommandTests(unittest.TestCase):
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
        saved = {key: os.environ.pop(key) for key in ('WORKER_HUB_JOB', 'DISPATCH_PACKET') if key in os.environ}
        try:
            add_project_check(self.state, self.repo, 'unit', argv=[sys.executable, '-V'], checks_dir=self.checks)
        finally:
            os.environ.update(saved)
        self.path = self.root / 'sample.run.py'
        self.path.write_text(f"PROJECT = {str(self.repo)!r}\nSTEPS = " + repr([
            {'id': 'one', 'text': 'change', 'scope': ['allowed'], 'checks': ['unit'], 'evidence': []},
            {'id': 'two', 'text': 'change', 'scope': ['allowed'], 'checks': ['unit'], 'evidence': []},
        ]) + '\nraise SystemExit(am_run.main(__file__))\n', encoding='utf-8')
        self.live = set()
        self.launches = []
        self.killed = []
        self.addCleanup(self.remove_worktrees)

    def git(self, cwd, *args):
        return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def remove_worktrees(self):
        root = self.state / 'worktrees'
        if root.exists():
            for path in root.iterdir():
                subprocess.run(['git', 'worktree', 'remove', '--force', str(path)], cwd=self.repo, capture_output=True)

    def launcher(self, cmd, cwd, log_path):
        self.launches.append((cmd, cwd, log_path))
        self.live.add(12345)
        return 12345

    def alive(self, pid):
        return pid in self.live

    def approve(self):
        return approve_run(self.path, state_dir=self.state, checks_dir=self.checks)

    def start(self, **kwargs):
        return start_run(self.path, state_dir=self.state, checks_dir=self.checks,
                         launcher=self.launcher, alive_fn=self.alive, **kwargs)

    def status(self):
        return run_status(self.path, state_dir=self.state, alive_fn=self.alive)

    def records(self, records):
        (self.root / 'sample.run.jsonl').write_text(''.join(json.dumps(r) + '\n' for r in records), encoding='utf-8')

    def test_approval_and_changed_file(self):
        self.assertEqual(self.start()['reasons'][0]['code'], 'not_approved')
        self.assertTrue(self.approve()['ok'])
        self.path.write_text(self.path.read_text(encoding='utf-8') + '\n', encoding='utf-8')
        self.assertEqual(self.start()['reasons'][0]['code'], 'changed_since_approval')
        self.path.write_text('invalid syntax !', encoding='utf-8')
        result = self.approve()
        self.assertFalse(result['ok'])
        self.assertEqual(result['reasons'][0]['code'], 'syntax')

    def test_start_worktree_and_from(self):
        self.assertTrue(self.approve()['ok'])
        self.assertEqual(self.start(from_step='missing')['reasons'][0]['code'], 'unknown_step')
        result = self.start(from_step='two')
        self.assertTrue(result['ok'], result)
        worktree = Path(result['worktree'])
        self.assertNotEqual(worktree, self.repo.resolve())
        self.assertEqual(worktree.parent, (self.state / 'worktrees').resolve())
        cmd, cwd, _ = self.launches[0]
        self.assertEqual(Path(cwd), ROOT)
        self.assertIn(str(self.path.resolve()), cmd)
        self.assertEqual(cmd[cmd.index('--workspace') + 1], str(worktree))
        self.assertEqual(cmd[cmd.index('--from') + 1], 'two')
        self.assertEqual(self.start()['reasons'][0]['code'], 'already_running')

    def test_reject_main_checkout(self):
        self.approve()
        result = self.start(worktree_fn=lambda state, project, name: (self.repo, 'bad'))
        self.assertEqual(result['reasons'][0]['code'], 'no_worktree')
        self.assertFalse(self.launches)

    def test_status_and_stop(self):
        self.assertEqual(self.status()['state'], 'not_started')
        self.approve()
        self.start()
        self.assertEqual(self.status()['state'], 'running')
        self.assertEqual(self.status()['current_step'], 'one')
        self.records([{'step': 'one', 'status': 'finished', 'nudges': 2, 'minutes': 1}])
        self.assertEqual(self.status()['current_step'], 'two')
        self.live.clear()
        self.assertEqual(self.status()['state'], 'finished')
        self.assertEqual(self.status()['nudges_total'], 2)
        for status in ('halted', 'quota'):
            self.records([{'step': 'one', 'status': status, 'problem': 'broken'}])
            self.assertEqual((self.status()['state'], self.status()['why']), (status, 'broken'))
        self.live.add(12345)
        result = stop_run(self.path, state_dir=self.state, killer=self.killed.append, alive_fn=self.alive)
        self.assertTrue(result['ok'])
        self.assertEqual(self.killed, [12345])
        self.assertEqual(self.status()['state'], 'stopped_by_user')
        self.live.clear()
        self.assertEqual(stop_run(self.path, state_dir=self.state, killer=self.killed.append, alive_fn=self.alive)['reasons'][0]['code'], 'not_running')

    def test_workspace_override(self):
        self.approve()
        worktree = Path(self.start()['worktree'])
        original = self.git(self.repo, 'rev-parse', 'HEAD')
        class Runner:
            def start(inner, prompt):
                self.assertIn('Project: ' + str(worktree), prompt)
                (worktree / 'allowed').write_text(self.git(worktree, 'rev-parse', 'HEAD'), encoding='utf-8')
                self.git(worktree, 'add', 'allowed')
                self.git(worktree, 'commit', '-m', 'change')
                return 'session', ''
            def resume(inner, session, message):
                self.fail(message)
        result = am_run.run(self.path, Runner(), first_step='one', workspace=worktree,
                            checks={'unit': {'argv': [sys.executable, '-V']}})
        self.assertEqual(result, 0)
        self.assertEqual(self.git(self.repo, 'rev-parse', 'HEAD'), original)
        self.assertEqual([step['status'] for step in self.status()['steps']], ['finished', 'finished'])

    def test_cli_status(self):
        env = os.environ.copy()
        env['PYTHONIOENCODING'] = 'utf-8'
        proc = subprocess.run([sys.executable, '-B', '-m', 'dispatch', 'run', 'status', str(self.path),
                               '--json', '--state-dir', str(self.state)], cwd=ROOT, env=env,
                              capture_output=True, text=True)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)['state'], 'not_started')


if __name__ == '__main__':
    unittest.main()
