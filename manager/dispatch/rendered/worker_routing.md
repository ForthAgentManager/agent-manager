<!-- BEGIN DISPATCH ROUTING -->
<!-- Generated from lanes.json (dispatch.lanes.v1); do not edit by hand. -->

## Pools

| Pool | Kind | Policy |
|---|---|---|
| `anthropic` | window | low_pct=70, stop_pct=85, stale_after_min=90 |
| `chatgpt` | window | probe_lane=luna |
| `google` | credits | max_concurrency=1, probe_lane=hydrogen-high |
| `mistral` | dollars | daily_budget_usd=2.0 |
| `local` | hardware | - |

## Lanes

| Lane | Pool | State | Launcher | Hosts | Model | Modes | Max Conc | Timeout (s) |
|---|---|---|---|---|---|---|---|---|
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

## Skills Routing Table (Shapes 1-22)

| # | Task shape | Route (cheapest first) | Requires | Notes |
|---|---|---|---|---|
| 1 | exact search, listing, counting | `deterministic` | - | Use shell, rg, or dispatch index find and refs |
| 2 | reading a large source file | `deterministic` | - | Use dispatch index summary and read the relevant source |
| 3 | compress logs/diffs | `luna` | - | Compress logs or diffs with an enabled lane |
| 4 | narrow extraction or classification over named files | `luna` -> `mistral.extract` (gate: `bakeoff:M10`) -> `coordinator` | - | Cheap to verify; mistral.extract (devstral-small) gated on bakeoff:M10 |
| 5 | repository triage (where is X, which files matter) | `terra-medium` | - | Use the index for deterministic source navigation |
| 6 | bounded analysis across a few files | `terra-medium` -> `hydrogen-high` -> `mistral.analyze` (gate: `bakeoff:M10`) -> `coordinator` | - | mistral.analyze (mistral-medium-3.5) gated on bakeoff:M10 |
| 7 | first look at 1 to 8 files for defects | `terra-medium` | - | Treat review findings as leads to verify |
| 8 | review of a diff | `terra` -> `hydrogen-high` -> `mistral.review` (gate: `bakeoff:M10`) -> `coordinator` | - | Every diff over ~30 lines; prefer a second model family from implementer |
| 9 | security, privacy, concurrency, state ordering | `terra-xhigh` -> `coordinator` | - | Named hard questions only; no max lane so escalates to coordinator |
| 10 | patch proposal for named files | `terra` -> `hydrogen-high` | - | Read-only patch proposal |
| 11 | implementation with tests from a precise spec | `terra` -> `hydrogen-high` -> `sonnet` | - | Worktree per job; clean tree and declared check |
| 12 | implementation in dirty tree or needing ad-hoc runs/debugger/hardware | `sonnet` -> `coordinator` | - | For dirty trees or ad-hoc runs/debugger/hardware |
| 13 | tracing behavior across modules | `sonnet` -> `coordinator` | - | Evidence not known in advance; agy-pro removed so fallback is coordinator |
| 14 | tests for an intended behavior change | `terra` -> `hydrogen-high` | - | Never special-case tests in production code |
| 15 | comment and documentation rewrites | `terra-medium` -> `luna` | - | Use luna for small comment/doc rewrites |
| 16 | assembler and Forth edits | `terra` -> `sonnet` | - | Pattern T7: build script as the named check |
| 17 | VB.NET, C#, WinForms | `terra` -> `sonnet` | - | Use dotnet build as named check; sonnet for UI-heavy work; no VB test project for some modules |
| 18 | C++ and JUCE | `terra` -> `sonnet` | - | Use cmake and ctest as named checks |
| 19 | new Forth word | `coordinator` | `acceptance_cases` | Caller-supplied acceptance cases are required; use forth.exe agent or explicitly select an enabled lane |
| 20 | long report and corpus jobs | `coordinator` | - | Long report and corpus jobs remain with the coordinator |
| 21 | web research | `coordinator` | - | No worker lane has web access |
| 22 | goals, architecture, conflicting requirements, final verification | `coordinator` | - | Never delegated |

<!-- END DISPATCH ROUTING -->
