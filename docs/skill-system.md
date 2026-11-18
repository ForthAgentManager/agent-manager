# Skill system

A skill is a Forth word that passed its own test in a fresh process and was kept.

- `forth/skills/manifest.f` is generated: one `include` per learned skill, in learning order (later definitions win). A fresh install has only the header comment line.
- `skills/registry.example.json` shows the registry format: an ordered list of skills with `name`, `contract` (stack effect), `source`, `selftest`, `dependencies`, `status`, `version` and the originating task. It is an example only.
- `agent_learn_test.f` (run through `agent_learn_mock.cmd`) shows the loop end to end without a model: name the skill, persist it, dedupe, and build on earlier skills.
- Promotion into a live registry is done by an external tool (LocalScout) that is not part of this repository; the manifest format is plain Forth, so you can write one yourself.
