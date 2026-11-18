# Contributing

1. Open an issue before large changes.
2. Run the checks in [AGENTS.md](AGENTS.md) steps 1-5 before a pull request; all must pass.
3. No credentials, personal names, host names, IP addresses or absolute paths in files or commit messages. Run `py -3.11 -B scripts\check-public-tree.py --tracked .` and make sure the only finding is `forth/forth.exe`.
4. Fake secrets in tests must be built at runtime (for example `"gh" + "p_" + "X" * 36`) so no source line looks like a real token.
5. `forth/forth.exe` is a committed binary built elsewhere; do not replace it in a pull request.
