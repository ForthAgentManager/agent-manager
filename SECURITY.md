# Security

Report problems privately through the repository's security advisory page (Security tab, "Report a vulnerability"). Do not post exploit details in a public issue.

What the agent can and cannot do:

- Forth code the agent generates runs locally in a fresh `forth.exe` process. The process is crash isolation, not an adversarial security boundary. The prompt forbids top-level effects and file, process and FFI words, and candidates are rejected if they use them, but treat a model's output as untrusted code.
- No network access is used by default. External-provider lanes in the Manager are disabled in the shipped config and need your own CLI or key.
- Keys are stored by the Manager encrypted for your Windows user (DPAPI). No key, token or account name is part of this repository; CI and a local script (`scripts/check-public-tree.py`) scan for them.
- Run unfamiliar run files and generated code in a throwaway folder.
