# Skill system

A skill is a Forth word that passed its own test in a fresh process and was kept.

- `forth/skills/manifest.f` is generated: one `include` per learned skill, in learning order (later definitions win). A fresh install has only the header comment line.
- `skills/registry.example.json` shows the registry format: an ordered list of skills with `name`, `contract` (stack effect), `source`, `selftest`, `dependencies`, `status`, `version` and the originating task. It is an example only.
- `agent_learn_test.f` (run through `agent_learn_mock.cmd`) shows the loop end to end without a model: name the skill, persist it, dedupe, and build on earlier skills.
- The Forth agent can persist validated definitions in the skills directory, append their include to the manifest, and load them in later sessions. This is separate from the illustrative JSON registry; it does not automatically update that JSON file. Review generated code and independent acceptance cases before relying on learned skills.
