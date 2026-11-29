import argparse
import json
from pathlib import Path

import pytest

from training.__main__ import ROOT, evaluate, forth_case, prepare, read_records, train


def test_data_family_split_and_runtime(tmp_path):
    prepared = tmp_path / 'prepared.json'
    prepare(argparse.Namespace(data=ROOT / 'training/data/forth.jsonl', output=prepared, seed=42, heldout_fraction=.25))
    data = json.loads(prepared.read_text())
    assert not {r['family'] for r in data['train']} & {r['family'] for r in data['heldout']}
    for row in read_records(ROOT / 'training/data/forth.jsonl'):
        assert forth_case(ROOT / 'forth', row['solution'], row['cases'], 5), row['id']
    assert not forth_case(ROOT / 'forth', ': square drop 0 ;', ['3 square 9 assert='], 5)


def test_tiny_cpu_run_and_reload(tmp_path, capsys):
    torch = pytest.importorskip('torch')
    transformers = pytest.importorskip('transformers')
    pytest.importorskip('peft')
    tokenizers = pytest.importorskip('tokenizers')
    base = tmp_path / 'base'
    base.mkdir()
    tokenizer = tokenizers.Tokenizer(tokenizers.models.WordLevel({'[UNK]': 0, '[PAD]': 1, '[EOS]': 2, ':': 3, ';': 4, '1': 5, '+': 6, 'dup': 7, '*': 8}, unk_token='[UNK]'))
    tokenizer.pre_tokenizer = tokenizers.pre_tokenizers.Whitespace()
    hf_tokenizer = transformers.PreTrainedTokenizerFast(tokenizer_object=tokenizer, unk_token='[UNK]', pad_token='[PAD]', eos_token='[EOS]')
    hf_tokenizer.save_pretrained(base)
    torch.manual_seed(1)
    transformers.GPT2LMHeadModel(transformers.GPT2Config(vocab_size=len(hf_tokenizer), n_positions=256, n_ctx=256, n_embd=16, n_layer=1, n_head=2, eos_token_id=2, pad_token_id=1)).save_pretrained(base)
    prepared = tmp_path / 'prepared.json'
    prepare(argparse.Namespace(data=ROOT / 'training/data/forth.jsonl', output=prepared, seed=42, heldout_fraction=.25))
    adapter = tmp_path / 'adapter'
    train(argparse.Namespace(base=base, revision='synthetic-seed-1', prepared=prepared, output=adapter, seed=42, epochs=1, rank=2, alpha=4, learning_rate=.01, max_length=256, target_modules='c_attn'))
    assert json.loads((adapter / 'training.json').read_text())['adapter_changed']
    assert (adapter / 'adapter_model.safetensors').is_file()
    evaluate(argparse.Namespace(base=base, prepared=prepared, adapter=adapter, forth_dir=ROOT / 'forth', timeout=5, max_new_tokens=2))
    output = capsys.readouterr().out
    result = json.loads(output[output.index('{'):])
    assert [row['model'] for row in result['results']] == ['base', 'adapter']
    assert all(row['total'] == 4 for row in result['results'])
