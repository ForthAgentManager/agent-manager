# Changelog

## Unreleased

- Added an offline, workspace-specific Python and Forth code index to the dispatcher.
- Added optional local LoRA training, a small MIT-licensed Forth fixture, family-based held-out splits, and Forth64 base-versus-adapter evaluation. A synthetic tiny CPU run has been exercised offline; a 7B model and other hardware paths have not been measured.
- Removed LocalScout from public defaults and setup detection. Legacy routes hand back with migration guidance; historical ledger import remains available. The Forth agent remains available through `forth.exe agent`.
- Verification on Windows: Forth smoke and both mock suites passed; dispatcher self-test, registry check, rendered-table check, and Manager pytest (241 tests, 230 subtests) passed. The tracked-tree leak check reported only the shipped Forth binary. The optional synthetic training tests passed offline (2 tests).

## 0.1.0 (2026-11-26)

First public package (Windows 10/11 x64):

- **Forth64 (`forth/forth.exe`):** 64-bit Forth runtime with 14 core/boot libraries, the local-code agent (`agent*.f`), sidecar scripts, and deterministic mock-model agent and learning test suites (`agent_test.f`, `agent_learn_test.f`).
- **Manager (`manager/`):** Deterministic Python dispatcher (`dispatch/`), `worker_hub.py`, JSON Schemas (`schemas/`), starter templates (`templates/`), and full pytest suite.
- **Tooling & CI:** `scripts/check-public-tree.py` leak gate, prompt utilities, and GitHub Actions workflows (`agent-tests`, `manager`, `leak-gate`).
- **Binary SHA-256 (`forth/forth.exe`):** `f81b0951c9948f40881f9e1456441a2d5dc5634cba1d61a47af03578ee888265`

Not included in `v0.1.0`: bundled LLM weights, MASM assembler source, Windows installer, or model fine-tuning pipelines.
