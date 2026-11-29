import subprocess
from pathlib import Path

from dispatch.code_index import current_workspace, database_path, query, scan_forth


def repo(path: Path):
    path.mkdir()
    subprocess.run(['git', 'init', '-q', str(path)], check=True)
    return path


def track(path: Path):
    subprocess.run(['git', '-C', str(path), 'add', '.'], check=True)


def test_forth_comments_strings_and_definitions():
    defs, refs, deps = scan_forth('''\\ : ignored fake
: first ( n -- n ) s" phantom : hidden" 2 * ;
( : missing )
: second first ." first hidden" ;
include lib.f
''')
    assert [d[0] for d in defs] == ['first', 'second']
    assert [r for r in refs if r[0] == 'first'] == [('first', 4)]
    assert not {'phantom', 'hidden', 'missing', 'fake'} & {r[0] for r in refs}
    assert deps == [('lib.f', 5)]


def test_refresh_duplicates_and_workspace_isolation(tmp_path):
    first, second = repo(tmp_path / 'one'), repo(tmp_path / 'two')
    state = tmp_path / 'state'
    (first / 'a.py').write_text('def same():\n    return same()\n', encoding='utf8')
    (first / 'b.py').write_text('def same():\n    pass\n', encoding='utf8')
    (second / 'only.f').write_text(': other missing ;\n', encoding='utf8')
    (second / 'python.py').write_text('def missing(): pass\n', encoding='utf8')
    track(first)
    track(second)
    assert [(r['path'], r['line']) for r in query(first, state, 'find', 'same')] == [('a.py', 1), ('b.py', 1)]
    assert query(first, state, 'refs', 'same')[0]['line'] == 2
    assert query(second, state, 'refs', 'missing')[0]['resolved'] is False
    assert database_path(first, state) != database_path(second, state)
    (first / 'a.py').write_text('def changed():\n    pass\n', encoding='utf8')
    (first / 'b.py').unlink()
    assert query(first, state, 'find', 'same') == []
    assert query(first, state, 'find', 'changed')[0]['path'] == 'a.py'
    assert query(second, state, 'find', 'other')[0]['path'] == 'only.f'
    subprocess.run(['git', '-C', str(first), 'mv', 'a.py', 'renamed.py'], check=True)
    assert query(first, state, 'find', 'changed')[0]['path'] == 'renamed.py'


def test_summary_reports_dependencies(tmp_path):
    workspace = repo(tmp_path / 'work')
    (workspace / 'app.py').write_text('from package import module\nclass App: pass\n', encoding='utf8')
    (workspace / 'app.f').write_text('include lib.f\n: run word ;\n', encoding='utf8')
    track(workspace)
    summaries = query(workspace, tmp_path / 'state', 'summary')
    assert [(s['path'], s['dependencies'][0]['target']) for s in summaries] == [('app.f', 'lib.f'), ('app.py', 'package')]


def test_default_workspace_is_git_root(tmp_path, monkeypatch):
    workspace = repo(tmp_path / 'work')
    child = workspace / 'subdir'
    child.mkdir()
    monkeypatch.chdir(child)
    assert current_workspace().resolve() == workspace.resolve()
