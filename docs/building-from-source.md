# Building from source

`forth/forth.exe` is assembled from MASM (`ml64`) sources and linked with the Microsoft linker. Those assembler sources are **not** part of this repository, so the binary cannot be rebuilt here and the build is not reproducible from these files. Each release records the SHA-256 of the shipped binary.

Everything else is plain text: the Forth libraries and agent (`*.f`), the sidecar scripts, and the Python Manager run as they are, so you can read, change and test them without a compiler.
