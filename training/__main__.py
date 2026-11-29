"""Offline supervised LoRA training and Forth64 held-out evaluation."""
from __future__ import annotations

import argparse
import hashlib
import json
import random
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def output_path(path: Path) -> Path:
    path = path.resolve()
    if path.is_relative_to(ROOT) and not path.is_relative_to(ROOT / 'training' / 'runs'):
        raise ValueError('Output inside the repository must be under training/runs (which is git-ignored).')
    return path


def read_records(path: Path):
    records = []
    for line_no, line in enumerate(path.read_text(encoding='utf-8').splitlines(), 1):
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError as exc:
            raise ValueError(f'{path}:{line_no}: invalid JSON: {exc}') from exc
        if not isinstance(row, dict) or any(not isinstance(row.get(k), str) or not row[k].strip() for k in ('id', 'family', 'prompt', 'solution')):
            raise ValueError(f'{path}:{line_no}: id, family, prompt and solution must be nonempty strings')
        if not isinstance(row.get('cases'), list) or not row['cases'] or any(not isinstance(c, str) or not c.strip() or 'assert' not in c.lower() for c in row['cases']):
            raise ValueError(f'{path}:{line_no}: cases must be nonempty assertion strings')
        records.append(row)
    if len({r['id'] for r in records}) != len(records):
        raise ValueError('Record IDs must be unique')
    if len({r['family'] for r in records}) < 2:
        raise ValueError('At least two distinct task families are required')
    return records


def prepare(args):
    records = read_records(args.data)
    families = sorted({r['family'] for r in records})
    random.Random(args.seed).shuffle(families)
    count = max(1, min(len(families) - 1, round(len(families) * args.heldout_fraction)))
    heldout = set(families[:count])
    result = {'schema': 1, 'seed': args.seed, 'source_sha256': hashlib.sha256(args.data.read_bytes()).hexdigest(),
              'heldout_families': sorted(heldout), 'train': [r for r in records if r['family'] not in heldout],
              'heldout': [r for r in records if r['family'] in heldout]}
    target = output_path(args.output)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(result, indent=2) + '\n', encoding='utf-8')
    print(f"Prepared {len(result['train'])} train and {len(result['heldout'])} held-out records: {target}")


def prompt_text(row):
    return f"Write only Forth definitions.\nTask: {row['prompt']}\nForth:\n"


def load_base(path):
    from transformers import AutoModelForCausalLM, AutoTokenizer
    tokenizer = AutoTokenizer.from_pretrained(str(path), local_files_only=True)
    if tokenizer.pad_token_id is None:
        tokenizer.pad_token = tokenizer.eos_token
    if tokenizer.eos_token_id is None or tokenizer.pad_token_id is None:
        raise ValueError('The local tokenizer must provide an EOS token')
    model = AutoModelForCausalLM.from_pretrained(str(path), local_files_only=True)
    return model, tokenizer


def directory_fingerprint(path):
    digest = hashlib.sha256()
    for file in sorted(p for p in path.rglob('*') if p.is_file()):
        digest.update(file.relative_to(path).as_posix().encode('utf-8') + b'\0')
        with file.open('rb') as stream:
            for block in iter(lambda: stream.read(1024 * 1024), b''):
                digest.update(block)
    return digest.hexdigest()


def train(args):
    import torch
    import transformers
    import peft
    from peft import LoraConfig, get_peft_model
    data = json.loads(args.prepared.read_text(encoding='utf-8'))
    if not data.get('train') or not data.get('heldout'):
        raise ValueError('Prepared data must contain train and heldout records')
    base = args.base.resolve()
    if not base.is_dir():
        raise ValueError('Base must be an existing local model directory')
    out = output_path(args.output)
    if out.is_relative_to(base) or base.is_relative_to(out):
        raise ValueError('Base model and adapter output directories must not overlap')
    if out.exists() and any(out.iterdir()):
        raise ValueError('Training output directory must be empty')
    random.seed(args.seed)
    torch.manual_seed(args.seed)
    model, tokenizer = load_base(base)
    targets = args.target_modules.split(',') if args.target_modules else None
    config = LoraConfig(task_type='CAUSAL_LM', r=args.rank, lora_alpha=args.alpha, lora_dropout=0.0, target_modules=targets)
    model = get_peft_model(model, config)
    model.train()
    initial = {name: value.detach().clone() for name, value in model.named_parameters() if value.requires_grad}
    optimizer = torch.optim.AdamW((p for p in model.parameters() if p.requires_grad), lr=args.learning_rate)
    for epoch in range(args.epochs):
        order = list(data['train'])
        random.Random(args.seed + epoch).shuffle(order)
        for row in order:
            prefix = tokenizer.encode(prompt_text(row), add_special_tokens=False)
            answer = tokenizer.encode(row['solution'], add_special_tokens=False) + [tokenizer.eos_token_id]
            if len(prefix) + len(answer) > args.max_length:
                raise ValueError(f"Record {row['id']} exceeds max length; increase --max-length")
            ids = torch.tensor([prefix + answer], dtype=torch.long)
            labels = torch.tensor([[-100] * len(prefix) + answer], dtype=torch.long)
            loss = model(input_ids=ids, attention_mask=torch.ones_like(ids), labels=labels).loss
            if not torch.isfinite(loss):
                raise ValueError('Training produced a non-finite loss')
            loss.backward()
            optimizer.step()
            optimizer.zero_grad(set_to_none=True)
    changed = any(not torch.equal(initial[name], value.detach()) for name, value in model.named_parameters() if value.requires_grad)
    if not changed:
        raise ValueError('Adapter weights did not change')
    out.mkdir(parents=True, exist_ok=True)
    model.save_pretrained(out, safe_serialization=True)
    tokenizer.save_pretrained(out)
    metadata = {'base_path': str(base), 'base_revision': args.revision, 'base_sha256': directory_fingerprint(base),
                'prepared_sha256': hashlib.sha256(args.prepared.read_bytes()).hexdigest(), 'seed': args.seed,
                'epochs': args.epochs, 'rank': args.rank, 'alpha': args.alpha, 'target_modules': targets,
                'learning_rate': args.learning_rate, 'max_length': args.max_length, 'adapter_changed': changed,
                'versions': {'torch': torch.__version__, 'transformers': transformers.__version__, 'peft': peft.__version__}}
    (out / 'training.json').write_text(json.dumps(metadata, indent=2) + '\n', encoding='utf-8')
    print(f'Saved trained adapter to {out}')


def forth_case(forth_dir, candidate, cases, timeout):
    with tempfile.TemporaryDirectory(prefix='forth-eval-') as temp:
        work = Path(temp)
        shutil.copy2(forth_dir / 'forth.exe', work / 'forth.exe')
        for source in forth_dir.glob('*.f'):
            shutil.copy2(source, work / source.name)
        (work / 'candidate.f').write_text(candidate + '\n', encoding='utf-8')
        (work / 'acceptance.f').write_text(': agent-selftest\n' + '\n'.join(cases) + '\n;\n', encoding='utf-8')
        try:
            result = subprocess.run([str(work / 'forth.exe'), 'candidate', 'agent_assert', 'acceptance', 'agent_sentinel'], cwd=work,
                                    input='', capture_output=True, text=True, errors='replace', timeout=timeout)
        except subprocess.TimeoutExpired:
            return False
        return result.returncode == 0 and 'AGENT-CANDIDATE-OK' in result.stdout


def evaluate(args):
    import torch
    from peft import PeftModel
    metadata = json.loads((args.adapter / 'training.json').read_text(encoding='utf-8'))
    base = args.base.resolve()
    if directory_fingerprint(base) != metadata['base_sha256']:
        raise ValueError('Base model files differ from the training run')
    if hashlib.sha256(args.prepared.read_bytes()).hexdigest() != metadata['prepared_sha256']:
        raise ValueError('Prepared data differs from the training run')
    data = json.loads(args.prepared.read_text(encoding='utf-8'))
    model, tokenizer = load_base(base)
    model.eval()
    rows = []
    for adapter_on in (False, True):
        current = PeftModel.from_pretrained(model, str(args.adapter), is_trainable=False) if adapter_on else model
        current.eval()
        results = []
        for row in data['heldout']:
            inputs = tokenizer(prompt_text(row), return_tensors='pt')
            with torch.no_grad():
                output = current.generate(**inputs, max_new_tokens=args.max_new_tokens, do_sample=False, pad_token_id=tokenizer.pad_token_id)
            candidate = tokenizer.decode(output[0, inputs['input_ids'].shape[1]:], skip_special_tokens=True)
            for number, case in enumerate(row['cases'], 1):
                results.append({'id': row['id'], 'case': number, 'pass': forth_case(args.forth_dir, candidate, [case], args.timeout)})
        rows.append({'model': 'adapter' if adapter_on else 'base', 'passed': sum(r['pass'] for r in results), 'total': len(results), 'pass_rate': sum(r['pass'] for r in results) / len(results), 'cases': results})
    print(json.dumps({'results': rows}, indent=2))


def main():
    parser = argparse.ArgumentParser(prog='python -m training')
    sub = parser.add_subparsers(dest='command', required=True)
    p = sub.add_parser('prepare')
    p.add_argument('--data', type=Path, default=ROOT / 'training/data/forth.jsonl')
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--seed', type=int, default=42)
    p.add_argument('--heldout-fraction', type=float, default=0.25)
    p.set_defaults(run=prepare)
    p = sub.add_parser('train')
    p.add_argument('--base', type=Path, required=True)
    p.add_argument('--revision', required=True, help='Exact base revision identifier')
    p.add_argument('--prepared', type=Path, required=True)
    p.add_argument('--output', type=Path, required=True)
    p.add_argument('--seed', type=int, default=42)
    p.add_argument('--epochs', type=int, default=1)
    p.add_argument('--rank', type=int, default=4)
    p.add_argument('--alpha', type=int, default=8)
    p.add_argument('--learning-rate', type=float, default=0.0002)
    p.add_argument('--max-length', type=int, default=512)
    p.add_argument('--target-modules', default=None, help='Comma-separated model projection names; default uses PEFT mapping')
    p.set_defaults(run=train)
    p = sub.add_parser('evaluate')
    p.add_argument('--base', type=Path, required=True)
    p.add_argument('--adapter', type=Path, required=True)
    p.add_argument('--prepared', type=Path, required=True)
    p.add_argument('--forth-dir', type=Path, default=ROOT / 'forth')
    p.add_argument('--timeout', type=float, default=5)
    p.add_argument('--max-new-tokens', type=int, default=128)
    p.set_defaults(run=evaluate)
    args = parser.parse_args()
    if hasattr(args, 'heldout_fraction') and not 0 < args.heldout_fraction < 1:
        parser.error('--heldout-fraction must be between 0 and 1')
    if hasattr(args, 'epochs') and (not args.revision.strip() or args.epochs < 1 or args.rank < 1 or args.alpha < 1 or args.learning_rate <= 0 or args.max_length < 2):
        parser.error('Revision must be nonempty and training hyperparameters must be positive')
    try:
        args.run(args)
    except (ValueError, OSError) as exc:
        parser.exit(2, f'error: {exc}\n')


if __name__ == '__main__':
    main()
