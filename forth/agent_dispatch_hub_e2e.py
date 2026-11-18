"""Deterministic E2E bridge test verifying agent.f packet.v1 against worker-hub submit_packet."""

from __future__ import annotations

import argparse
import datetime as dt
import json
from pathlib import Path
import sys
import tempfile

HUB_ROOT = Path(__file__).resolve().parent.parent / "manager"
if str(HUB_ROOT) not in sys.path:
    sys.path.insert(0, str(HUB_ROOT))

from dispatch.engine import submit_packet


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--packet", required=True)
    args = parser.parse_args()

    pkt = json.loads(Path(args.packet).read_text(encoding="utf-8"))
    staged_rel = list(pkt.get("write_scope") or ("agent_candidate.f",))[0]

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        state_dir = root / "state"
        hub_jobs = root / "hub_jobs"
        checks_dir = root / "checks"
        hosts_dir = root / "hosts"
        for d in (state_dir, hub_jobs, checks_dir, hosts_dir):
            d.mkdir(parents=True)

        (checks_dir / f"{Path(pkt['workspace']).name.lower()}.json").write_text(
            json.dumps(
                {
                    "forth-agent-mock": {
                        "argv": [sys.executable, "-B", "-c", "import sys; print('ALL FORTH AGENT TESTS PASSED'); sys.exit(0)"],
                        "cwd": ".",
                        "timeout_s": 15,
                    }
                }
            ),
            encoding="utf-8",
        )
        (hosts_dir / "hosta.json").write_text(
            json.dumps(
                {
                    "schema": "dispatch.host.v1",
                    "name": "hosta",
                    "computer_names": ["HOSTA"],
                    "state_root": str(root),
                    "hub_root": str(HUB_ROOT),
                    "launchers": ["hub", "localscout"],
                    "localscout_root": str(root / "LocalScout"),
                    "peer_ledgers": [],
                }
            ),
            encoding="utf-8",
        )

        def ls_runner(_cmd, _pkt, _lane, _timeout):
            payload = {
                "ok": False,
                "errors": ["local acceptance failed"],
                "outcome": {"accepted": False, "attempts": [{"code": ": agt-double 1+ ;"}]},
            }
            return 0, json.dumps(payload), ""

        word_src = ": agt-double ( n -- 2n ) 2 * ;"
        msg = f"Staged candidate only.\n```forth\n{word_src}\n```\nSTATUS: COMPLETE"
        hub_script = (
            "import json, pathlib, sys; sys.stdin.read(); "
            f"p = pathlib.Path({staged_rel!r}); p.parent.mkdir(parents=True, exist_ok=True); "
            f"p.write_text({word_src!r} + '\\n', encoding='utf-8'); "
            "print(json.dumps({'type':'thread.started','thread_id':'th-e2e','model':'gpt-6.1-terra'})); "
            f"print(json.dumps({{'type':'item.completed','item':{{'type':'agent_message','text':{msg!r}}}}})); "
            "print(json.dumps({'type':'turn.completed','usage':{'input_tokens':50,'output_tokens':20}}))"
        )

        code, res = submit_packet(
            pkt,
            packet_path=Path(args.packet),
            host_override="hosta",
            hosts_dir=hosts_dir,
            state_dir_override=state_dir,
            ledger_override=state_dir / "ledger.jsonl",
            hub_jobs_dir=hub_jobs,
            checks_dir=checks_dir,
            localscout_runner=ls_runner,
            selector_fn=lambda _tc, _tok, _spec: {"action": "run", "state": "OK", "hints": []},
            hub_command_override=lambda _l, _s, _p: [sys.executable, "-B", "-c", hub_script],
            now_fn=lambda: dt.datetime(2026, 11, 14, 16, 20, tzinfo=dt.timezone.utc),
        )
        # submit_packet reports status/last_message; the agent expects the flat
        # sidecar shape (ok + word_source). Hub lanes do not fill word_source,
        # so lift the staged word out of the worker's fenced reply here.
        out = dict(res)
        out["ok"] = (code == 0 and res.get("status") == "completed")
        if not out.get("word_source"):
            fence = chr(96) * 3
            msg = res.get("last_message") or ""
            if fence + "forth" in msg:
                body = msg.split(fence + "forth", 1)[1].split(fence, 1)[0]
                out["word_source"] = body.strip()
        print(json.dumps(out))
        return code


if __name__ == "__main__":
    raise SystemExit(main())
