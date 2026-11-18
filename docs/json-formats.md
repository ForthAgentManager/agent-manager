# JSON formats

Schemas are in `schemas/` (copies of `manager/dispatch/schemas/`).

| File | Schema | Required fields |
|---|---|---|
| work packet | `packet.v1.json` | `id`, `mode`, `title`, `brief_file`, `workspace`, `budget`, `origin` (optional: `shape`, `write_scope`, `read_scope`, `checks`, `acceptance_cases`, `forth_name`, `forth_effect`, `route_override`, `max_rung`, `isolation`, `auto_review`) |
| lanes registry (`manager/lanes.json`) | `lanes.v1.json` | `schema`, `pools`, `lanes`, `routes` |
| host profile (`manager/hosts/*.json`) | `host.v1.json` | `schema`, `name`, `state_root`, `hub_root`, `launchers`, `peer_ledgers` (optional `computer_names`) |
| plan | `plan.v1.json` | `packets` |
| routing decision | `decision.v1.json` | `action`, `chosen`, `overridden`, `considered`, `pools`, `reasons`, `host` |
| ledger line | `ledger.v1.json` | `time`, `host`, `attempt_id`, `packet_id`, `event` |

`manager/config.json` is the hub config (default workspace, executable names, hub lane definitions); `templates/` holds copies of the defaults.

Validate: `py -3.11 -B -m dispatch registry check`.
