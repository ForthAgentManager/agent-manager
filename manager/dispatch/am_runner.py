"""Dispatch-backed runner for Agent Manager steps."""
from __future__ import annotations

import json
import re
from pathlib import Path
from uuid import uuid4

from .am_run import QuotaExceeded


# Shape 11 in lanes.json: implementation with tests from a precise spec.
IMPLEMENT_SHAPE = 11


class DispatchRunner:
    """Run each step as an implement packet through submit_packet; nudge through resume.

    ``route`` pins the step packets to the run file's RUNNER lane(s) via route_override;
    without it the packets carry the implementation shape and normal routing applies.
    """

    wants_step = True

    def __init__(self, *, run_name, workspace, state_dir, checks_dir=None,
                 packets_dir=None, minutes=60.0, submit_fn=None, resubmit_fn=None,
                 engine_kwargs=None, route=None):
        self.run_name = run_name
        self.workspace = workspace
        self.state_dir = Path(state_dir)
        self.checks_dir = Path(checks_dir) if checks_dir else None
        self.packets_dir = Path(packets_dir) if packets_dir is not None else self.state_dir / 'am_packets' / run_name
        self.minutes = minutes
        self.submit_fn = submit_fn
        self.resubmit_fn = resubmit_fn
        self.engine_kwargs = dict(engine_kwargs or {})
        if isinstance(route, str):
            route = [route]
        self.route = [str(item) for item in route] if route else None
        self.lane = None
        self.model = None
        self.last_result = None

    def _kwargs(self):
        kwargs = {'state_dir_override': self.state_dir}
        if self.checks_dir is not None:
            kwargs['checks_dir'] = self.checks_dir
        kwargs.update(self.engine_kwargs)
        return kwargs

    def _result(self, session, response):
        _, result = response
        self.last_result = result
        self.lane = result.get('lane') or self.lane
        models = result.get('resolved_models') or []
        self.model = (models[-1] if models else None) or result.get('model') or self.model
        if result.get('status') in ('queued', 'quota') or result.get('error_code') == 'quota':
            reason = '; '.join(str(r) for r in result.get('reasons') or []) or str(result.get('status'))
            raise QuotaExceeded(reason)
        return session, result

    def start(self, prompt, step=None):
        step_id = step['id'] if step is not None else 'step'
        session = re.sub(r'[^A-Za-z0-9._-]', '-', f'am-{self.run_name}-{step_id}-{uuid4().hex[:8]}')
        directory = self.packets_dir / session
        directory.mkdir(parents=True, exist_ok=True)
        brief = (directory / 'brief.md').resolve()
        brief.write_text(prompt, encoding='utf-8')
        packet = {'schema': 'packet.v1', 'id': session, 'mode': 'implement',
                  'title': f'AM {step_id}', 'brief_file': str(brief),
                  'workspace': str(self.workspace),
                  'write_scope': list(step['scope']) if step is not None else [],
                  'isolation': 'none', 'auto_review': False,
                  'budget': {'usd': 0, 'minutes': self.minutes},
                  'origin': {'kind': 'am_run'}}
        if self.route:
            packet['route_override'] = list(self.route)
        else:
            packet['shape'] = IMPLEMENT_SHAPE
        packet_path = directory / 'packet.json'
        packet_path.write_text(json.dumps(packet, indent=2) + '\n', encoding='utf-8')
        submit = self.submit_fn
        if submit is None:
            from .engine import submit_packet
            submit = submit_packet
        return self._result(session, submit(packet, packet_path=packet_path, **self._kwargs()))

    def resume(self, session, message):
        resubmit = self.resubmit_fn
        if resubmit is None:
            from .engine import resubmit_packet
            resubmit = resubmit_packet
        return self._result(session, resubmit(session, wait=True, resume=True, message=message, **self._kwargs()))
