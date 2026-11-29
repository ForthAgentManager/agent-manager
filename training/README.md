# Optional local LoRA training

This separate tool trains an adapter on a local causal language model using PyTorch, Transformers, and PEFT. It never fetches a model: supply a complete local model and tokenizer directory. Install `training/requirements.txt` in a separate environment only after reviewing the dependencies. Training data, prepared splits, model files, adapters and evaluation results should remain private and outside Git; `training/runs/` is ignored. Outputs inside this checkout are restricted to that directory.

From the repository root, with the optional dependencies already installed:

```powershell
py -3.11 -m training prepare --output training/runs/split.json --seed 42
py -3.11 -m training train --base ..\my-model --revision EXACT_REVISION --prepared training/runs/split.json --output training/runs/adapter --seed 42
py -3.11 -m training evaluate --base ..\my-model --adapter training/runs/adapter --prepared training/runs/split.json
```

`prepare` validates JSONL records with `id`, `family`, `prompt`, `solution`, and an array of independent assertion `cases`. It assigns whole families to a held-out split. The provided small MIT-licensed fixture is for demonstrating the workflow, not a general benchmark. The metadata records the base revision and a hash of its local files, the prepared-data hash, seed, hyperparameters and library versions. Evaluation checks both hashes, reloads the adapter, generates base and adapter answers deterministically, and reports pass rates over the same individual held-out cases with the included Forth64 validator.

**Run only models and datasets you trust.** Generated Forth is executed as a local process with your user permissions. A fresh process and a timeout catch ordinary failures; they are not an operating-system security sandbox.

One untested 7B recipe is [Qwen2.5-Coder-7B-Instruct](https://huggingface.co/Qwen/Qwen2.5-Coder-7B-Instruct/commit/c03e6d358207e414f1eca0bb1891e29f1db0e242) at repository revision `c03e6d358207e414f1eca0bb1891e29f1db0e242`: supply that locally acquired revision as `--base`, use `--revision c03e6d358207e414f1eca0bb1891e29f1db0e242 --target-modules q_proj,v_proj`, and otherwise use the commands above. The tool currently trains on CPU and uses full-precision base weights, so this run requires substantial memory and may be very slow. This 7B path and its hardware requirements have not been tested or measured; no quality or performance result is claimed. Downloading the model requires separate approval.

The synthetic CPU check was run offline on Windows with an Intel Core i9-12900H and 31.8 GiB RAM, Python 3.11.9, PyTorch 2.6.0+cu124 (CPU execution), Transformers 4.45.2, PEFT 0.18.1 and tokenizers 0.20.3. `py -3.11 -m pytest -q training/test_training.py` constructs random tiny GPT-2 weights locally, verifies adapter parameters change, reloads them for inference, and exercises the Forth64 acceptance cases. No pre-trained model was downloaded; this environment has not been established as sufficient for a 7B run.
