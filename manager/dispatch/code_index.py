"""Offline, workspace-scoped index of tracked Python and Forth sources."""

from __future__ import annotations

import ast
import hashlib
import os
from pathlib import Path
import re
import sqlite3
import subprocess


def current_workspace() -> Path:
    result = subprocess.run(['git', 'rev-parse', '--show-toplevel'], capture_output=True, text=True, check=False)
    if result.returncode:
        raise ValueError('Run from a Git workspace or pass --workspace')
    return Path(result.stdout.strip())


def database_path(workspace: Path, state_dir: Path) -> Path:
    identity = os.path.normcase(str(workspace.resolve()))
    return state_dir / "indexes" / (hashlib.sha256(identity.encode()).hexdigest() + ".sqlite3")


def forth_tokens(source: str):
    """Yield tokens and lines, skipping line/parenthesis comments and Forth strings."""
    i, line, n = 0, 1, len(source)
    while i < n:
        if source[i].isspace():
            line += source[i] == '\n'
            i += 1
            continue
        start, token_line = i, line
        while i < n and not source[i].isspace():
            i += 1
        token = source[start:i]
        low = token.lower()
        if token == '\\':
            end = source.find('\n', i)
            i = n if end < 0 else end
        elif token == '(' or low == '.(':
            end = source.find(')', i)
            end = n if end < 0 else end + 1
            line += source[i:end].count('\n')
            i = end
        elif low in {'s"', '."', 'c"', 'abort"'}:
            end = source.find('"', i)
            end = n if end < 0 else end + 1
            line += source[i:end].count('\n')
            i = end
        else:
            yield token, token_line


def scan_forth(source: str):
    tokens = list(forth_tokens(source))
    definitions, references, imports = [], [], []
    i = 0
    defining = {':', ':noname', 'variable', 'constant', '2constant', '2variable', 'create', 'value', 'defer'}
    while i < len(tokens):
        name, line = tokens[i]
        lower = name.lower()
        if lower in defining and lower != ':noname' and i + 1 < len(tokens):
            i += 1
            definitions.append((tokens[i][0].lower(), tokens[i][1], 'word'))
        elif lower in {'include', 'require', 'needs'} and i + 1 < len(tokens):
            i += 1
            imports.append((tokens[i][0], tokens[i][1]))
        elif lower in {'char', '[char]', "'", "[']", 'postpone', '[compile]'} and i + 1 < len(tokens):
            i += 1
            if lower not in {'char', '[char]'}:
                references.append((tokens[i][0].lower(), tokens[i][1]))
        elif not re.fullmatch(r'[-+]?(?:\d+|\$[\da-f]+|0x[\da-f]+)', lower):
            references.append((lower, line))
        i += 1
    return definitions, references, imports


def scan_python(source: str, filename: str):
    tree = ast.parse(source, filename=filename)
    definitions, references, imports = [], [], []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            definitions.append((node.name, node.lineno, type(node).__name__))
        elif isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
            references.append((node.id, node.lineno))
        elif isinstance(node, ast.Attribute) and isinstance(node.ctx, ast.Load):
            references.append((node.attr, node.lineno))
        elif isinstance(node, ast.Import):
            imports.extend((alias.name, node.lineno) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append(('.' * node.level + (node.module or ''), node.lineno))
    return definitions, references, imports


def refresh(workspace: Path, state_dir: Path) -> Path:
    workspace = workspace.resolve()
    proc = subprocess.run(['git', '-C', str(workspace), 'ls-files', '-z', '--', '*.py', '*.f', '*.fs', '*.forth'], capture_output=True, check=False)
    if proc.returncode:
        raise ValueError('Cannot list tracked files: ' + proc.stderr.decode(errors='replace').strip())
    paths = sorted(p.decode('utf-8', errors='surrogateescape') for p in proc.stdout.split(b'\0') if p)
    db = database_path(workspace, state_dir)
    db.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db) as conn:
        conn.executescript('''CREATE TABLE IF NOT EXISTS files(path TEXT PRIMARY KEY, error TEXT);
          CREATE TABLE IF NOT EXISTS definitions(path TEXT, name TEXT, line INTEGER, kind TEXT);
          CREATE TABLE IF NOT EXISTS refs(path TEXT, name TEXT, line INTEGER);
          CREATE TABLE IF NOT EXISTS dependencies(path TEXT, target TEXT, line INTEGER);''')
        with conn:
            for table in ('files', 'definitions', 'refs', 'dependencies'):
                conn.execute('DELETE FROM ' + table)
            for path in paths:
                file = workspace / path
                if not file.is_file() or not file.resolve().is_relative_to(workspace):
                    continue
                try:
                    source = file.read_text(encoding='utf-8-sig')
                    defs, refs, deps = scan_python(source, path) if file.suffix.lower() == '.py' else scan_forth(source)
                    error = None
                except (OSError, UnicodeError, SyntaxError) as exc:
                    defs, refs, deps, error = [], [], [], str(exc)
                conn.execute('INSERT INTO files VALUES (?, ?)', (path, error))
                conn.executemany('INSERT INTO definitions VALUES (?, ?, ?, ?)', ((path, *d) for d in defs))
                conn.executemany('INSERT INTO refs VALUES (?, ?, ?)', ((path, *r) for r in refs))
                conn.executemany('INSERT INTO dependencies VALUES (?, ?, ?)', ((path, *d) for d in deps))
    return db


def query(workspace: Path, state_dir: Path, action: str, term: str | None = None):
    db = refresh(workspace, state_dir)
    with sqlite3.connect(db) as conn:
        conn.row_factory = sqlite3.Row
        if action in {'find', 'refs'}:
            table = 'definitions' if action == 'find' else 'refs'
            rows = conn.execute(f'SELECT * FROM {table} WHERE lower(name) = lower(?) ORDER BY path, line', (term,)).fetchall()
            result = [dict(row) for row in rows]
            if action == 'refs':
                for row in result:
                    if Path(row['path']).suffix.lower() == '.py':
                        found = conn.execute("SELECT 1 FROM definitions WHERE path LIKE '%.py' AND name = ? LIMIT 1", (row['name'],)).fetchone()
                    else:
                        found = conn.execute("SELECT 1 FROM definitions WHERE path NOT LIKE '%.py' AND lower(name) = lower(?) LIMIT 1", (row['name'],)).fetchone()
                    row['resolved'] = found is not None
            return result
        if action == 'summary':
            rows = conn.execute('SELECT path, error FROM files WHERE (? IS NULL OR path = ?) ORDER BY path', (term, term)).fetchall()
            return [{**dict(row), 'definitions': [dict(r) for r in conn.execute('SELECT name, line, kind FROM definitions WHERE path = ? ORDER BY line', (row['path'],))], 'dependencies': [dict(r) for r in conn.execute('SELECT target, line FROM dependencies WHERE path = ? ORDER BY line', (row['path'],))]} for row in rows]
        return {'workspace': str(workspace.resolve()), 'database': str(db), 'files': conn.execute('SELECT count(*) FROM files').fetchone()[0], 'errors': [dict(row) for row in conn.execute('SELECT path, error FROM files WHERE error IS NOT NULL ORDER BY path')]}
