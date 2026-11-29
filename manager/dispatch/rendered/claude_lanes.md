<!-- BEGIN DISPATCH LANES -->
<!-- Generated from lanes.json (dispatch.lanes.v1); do not edit by hand. -->

## Worker Lanes

| Lane | Pool | State | Launcher | Hosts | Model | Modes | Max Conc | Timeout (s) |
|---|---|---|---|---|---|---|---|---|
| `local.compress` | local | paused (no_cli) | localscout | all | moe | compress, extract, analyze | 1 | 600 |
| `local.plan` | local | paused (no_cli) | localscout | all | moe | analyze, plan | 1 | 600 |
| `local.review` | local | paused (no_cli) | localscout | all | moe | review | 1 | 600 |
| `local.forth` | local | active | localscout | all | q14 | forth_define | 1 | 600 |
| `luna` | chatgpt | active | hub | all | gpt-6-luna, effort=high | compress, extract, analyze, review, patch, implement | 2 | 900 |
| `terra-medium` | chatgpt | active | hub | all | gpt-6.1-terra, effort=medium | analyze, review, patch, implement | 2 | 1200 |
| `terra` | chatgpt | active | hub | all | gpt-6.1-terra, effort=high | analyze, review, patch, implement, forth_define | 2 | 1800 |
| `terra-xhigh` | chatgpt | active | hub | all | gpt-6.1-terra, effort=xhigh | analyze, review, patch, implement | 2 | 2400 |
| `sonnet` | anthropic | active | hub | all | sonnet, effort=high | analyze, review, patch, implement, forth_define | 1 | 1800 |
| `hydrogen-high` | google | active | hub | all | gemini-4-hydrogen-high, locked | analyze, review, patch, implement | 1 | 1800 |
| `neon-high` | google | active | hub | all | gemini-4-neon-high, locked | plan, analyze, review | 1 | 1800 |
| `opus-high` | anthropic | active | hub | all | opus, effort=high | plan, analyze, review | 1 | 1800 |
| `opus-xhigh` | anthropic | active | hub | all | opus, effort=xhigh | plan, analyze, review | 1 | 2400 |
| `sol-high` | chatgpt | active | hub | all | gpt-6.1-sol, effort=high | plan, analyze, review | 1 | 1800 |
| `mistral.extract` | mistral | experimental (extract, analyze) | vibe | all | devstral-small | extract, analyze | 2 | 300 |
| `mistral.analyze` | mistral | experimental (analyze) | vibe | all | mistral-medium-3.5 | analyze | 2 | 300 |
| `mistral.review` | mistral | experimental (review) | vibe | all | mistral-medium-3.5 | review | 2 | 300 |
| `coordinator` | - | pseudo (handback) | - | all | - | - | - | - |
| `deterministic` | - | pseudo (reject) | - | all | - | - | - | - |

Route order in `lanes.json` is the only lane ordering (cheapest first). `hydrogen-high` is model-locked to `gemini-4-hydrogen-high` and `neon-high` to `gemini-4-neon-high`; no other Antigravity model is allowed for those lanes.
<!-- END DISPATCH LANES -->
