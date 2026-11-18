# FAQ

**Does it need a GPU?** No. A small model runs on CPU; larger ones need memory (see [local-models.md](local-models.md)).

**Which OS?** Windows 10/11 x64. `forth.exe` is a Windows executable.

**Can I rebuild `forth.exe`?** Not from this repository; see [building-from-source.md](building-from-source.md).

**Do the tests call a model or the network?** No. The mock sidecars are deterministic.

**Is the 32-bit Forth included?** No, only the 64-bit `forth.exe` and the files the agent needs.
