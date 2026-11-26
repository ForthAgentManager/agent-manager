# Changelog

## 0.1.0 (2026-11-26)

First public package (Windows 10/11 x64):

- **Forth64 (`forth/forth.exe`):** 64-bit Forth runtime with 14 core/boot libraries, the local-code agent (`agent*.f`), sidecar scripts, and deterministic mock-model agent and learning test suites (`agent_test.f`, `agent_learn_test.f`).
- **Manager (`manager/`):** Deterministic Python dispatcher (`dispatch/`), `worker_hub.py`, JSON Schemas (`schemas/`), starter templates (`templates/`), and full pytest suite.
- **Tooling & CI:** `scripts/check-public-tree.py` leak gate, prompt utilities, and GitHub Actions workflows (`agent-tests`, `manager`, `leak-gate`).
- **Binary SHA-256 (`forth/forth.exe`):** `f81b0951c9948f40881f9e1456441a2d5dc5634cba1d61a47af03578ee888265`

Not included in `v0.1.0`: bundled LLM weights, MASM assembler source, Windows installer, or model fine-tuning pipelines.
