"""Tests for run-step reviews and reports."""
import contextlib
import io
import json
from pathlib import Path
import subprocess
import tempfile
import unittest

from dispatch import am_run, cli
from dispatch.projects import add_project
from dispatch.run_control import note_run_step, run_report


class RunReportTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.repo = self.root / 'repo'
        self.repo.mkdir()
        self.state = self.root / 'state'
        for args in (('init',), ('config', 'user.name', 'Test'),
                     ('config', 'user.email', 'test' + '@' + 'example.invalid')):
            subprocess.run(['git', *args], cwd=self.repo, check=True, capture_output=True)
        (self.repo / 'initial').write_text('initial', encoding='utf-8')
        subprocess.run(['git', 'add', 'initial'], cwd=self.repo, check=True, capture_output=True)
        subprocess.run(['git', 'commit', '-m', 'initial'], cwd=self.repo, check=True, capture_output=True)
        add_project(self.state, self.repo)
        self.path = self.root / 'sample.run.py'
        steps = [{'id': sid, 'text': 'change', 'scope': ['allowed'], 'checks': [], 'evidence': []}
                 for sid in ('one', 'two', 'three')]
        self.path.write_text(f'PROJECT = {str(self.repo)!r}\nSTEPS = {steps!r}\n', encoding='utf-8')
        self.log = self.root / 'sample.run.jsonl'

    def note(self, step, outcome='pass', verification='reviewed'):
        return note_run_step(self.path, step, state_dir=self.state, outcome=outcome,
                             verification=verification)

    def test_report_and_notes(self):
        report = run_report(self.path, state_dir=self.state)
        self.assertEqual([row['status'] for row in report['steps']], ['not_run'] * 3)
        self.assertEqual(report['totals']['unverified'], 0)
        records = [
            {'step': 'one', 'status': 'finished', 'commits': ['a', 'b'], 'nudges': 1, 'minutes': 2},
            {'step': 'two', 'status': 'gave_up', 'problem': 'failure', 'commits': [], 'nudges': 2, 'minutes': 3},
        ]
        self.log.write_text('bad json\n' + ''.join(json.dumps(row) + '\n' for row in records), encoding='utf-8')
        report = run_report(self.path, state_dir=self.state)
        self.assertEqual([row['step'] for row in report['steps']], ['one', 'two', 'three'])
        self.assertEqual(report['steps'][0]['review_range'], 'a^..b')
        self.assertEqual(report['steps'][1]['problem'], 'failure')
        self.assertEqual(report['totals']['unverified'], 2)
        self.assertTrue(self.note('one')['ok'])
        self.assertTrue(self.note('one', 'reasoning_failure')['ok'])
        report = run_report(self.path, state_dir=self.state)
        self.assertTrue(report['steps'][0]['verified'])
        self.assertEqual(report['steps'][0]['outcome'], 'reasoning_failure')
        self.assertEqual(report['totals']['unverified'], 1)
        self.assertEqual(self.note('missing')['reasons'][0]['code'], 'unknown_step')
        self.assertEqual(self.note('two', verification='  ')['reasons'][0]['code'], 'no_verification')

    def test_cli_round_trip_and_forms(self):
        self.log.write_text(json.dumps({'step': 'one', 'status': 'finished', 'commits': ['a']}) + '\n', encoding='utf-8')
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.main(['note', '--run', str(self.path), '--step', 'one', '--outcome', 'pass',
                             '--verification', 'reviewed', '--state-dir', str(self.state), '--json'])
        self.assertEqual(code, 0)
        self.assertTrue(json.loads(output.getvalue())['ok'])
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            code = cli.main(['run', 'report', str(self.path), '--state-dir', str(self.state), '--json'])
        self.assertEqual(code, 0)
        row = json.loads(output.getvalue())['steps'][0]
        self.assertTrue(row['verified'])
        self.assertEqual(row['review_range'], 'a^..a')
        common = ['--outcome', 'pass', '--verification', 'reviewed', '--state-dir', str(self.state)]
        with contextlib.redirect_stderr(io.StringIO()):
            self.assertEqual(cli.main(['note', *common]), 2)
            self.assertEqual(cli.main(['note', 'packet', '--run', str(self.path), '--step', 'one', *common]), 2)
            self.assertEqual(cli.main(['note', '--run', str(self.path), *common]), 2)
            self.assertEqual(cli.main(['note', '--step', 'one', *common]), 2)
        args = cli._build_parser().parse_args(['note', 'packet', '--outcome', 'pass', '--verification', 'reviewed'])
        self.assertEqual(args.packet_id, 'packet')

    def test_report_refuses_unreadable_run_file(self):
        self.path.write_text('import os\n', encoding='utf-8')
        self.assertEqual(run_report(self.path, state_dir=self.state)['reasons'][0]['code'], 'invalid_run')
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(cli.main(['run', 'report', str(self.path), '--state-dir', str(self.state)]), 3)

    def test_orchestrator_prompt(self):
        prompt = Path(am_run.__file__).parent / 'prompts' / 'orchestrator.md'
        text = prompt.read_text(encoding='utf-8')
        for phrase in ('dispatch run report', 'dispatch note --run', 'yours to do', am_run.NORTON_RULE):
            self.assertIn(phrase, text)


if __name__ == '__main__':
    unittest.main()
