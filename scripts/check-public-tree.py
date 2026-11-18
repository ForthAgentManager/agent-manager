#!/usr/bin/env python3
"""Leak gate for the public Agent Manager repo (plan section 5).

Usage: check-public-tree.py ROOT [--tracked] [--report out.md] [--denylist FILE]
  --tracked  scan only `git ls-files` of ROOT (what a copy would include)
Exit 0 = clean, 1 = findings. Personal deny list lives OUTSIDE the repo:
%LOCALAPPDATA%\\ForthAgent\\publish-denylist.txt (one term per line, case-insensitive).
"""
import argparse, os, re, subprocess, sys
from collections import Counter, defaultdict
from pathlib import Path

SKIP_DIRS = {".git", "__pycache__", "node_modules", ".venv", "venv", "bin", "obj"}
BIN_EXT = {".exe", ".dll", ".obj", ".pdb", ".zip", ".png", ".jpg", ".jpeg", ".gif",
           ".ico", ".bin", ".gguf", ".wav", ".mp4", ".pyc", ".lib", ".7z", ".gz"}
MAX_BYTES = 1_000_000

_C = "C"
_COLON = ":"
_BSLASH = chr(92) + chr(92)
_USERS_WORD = "Us" + "ers"
_USER_PATH_SRC = "(/" + _USERS_WORD + "/|" + _C + _COLON + _BSLASH + _USERS_WORD + _BSLASH + ")"

RULES = {
    "abs-path":   re.compile(r"(?<![A-Za-z0-9])[A-Za-z]:[\\/](?!/)[^\s\"'<>|]*"),
    "unc-path":   re.compile(r"\\\\[A-Za-z0-9_.-]+\\[A-Za-z0-9$_.-]+"),
    "user-path":  re.compile(_USER_PATH_SRC, re.I),
    "email":      re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+\.[A-Za-z]{2,}"),
    "private-ip": re.compile(r"\b(10\.\d{1,3}\.\d{1,3}\.\d{1,3}|192\.168\.\d{1,3}\.\d{1,3}|"
                             r"172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3}|"
                             r"100\.(6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.\d{1,3}\.\d{1,3})\b"),
    "drive-link": re.compile(r"(drive|docs)\.google\.com/[^\s\"')]+", re.I),
    "token":      re.compile(r"(\bsk-[A-Za-z0-9_-]{16,}|\bghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|"
                             r"\bAIza[0-9A-Za-z_-]{20,}|\bxox[abprs]-[A-Za-z0-9-]{10,}|"
                             r"Bearer\s+[A-Za-z0-9._-]{16,}|-----BEGIN [A-Z ]*PRIVATE KEY-----)"),
}


def load_deny(path):
    p = Path(path or os.path.expandvars(r"%LOCALAPPDATA%\ForthAgent\publish-denylist.txt"))
    if not p.exists():
        return [], f"(no deny list at {p})"
    terms = [t.strip() for t in p.read_text(encoding="utf-8").splitlines()
             if t.strip() and not t.startswith("#")]
    return terms, str(p)


def files_of(root, tracked):
    if tracked and (root / ".git").exists():
        out = subprocess.run(["git", "-C", str(root), "ls-files", "-z"], capture_output=True).stdout
        for rel in out.decode("utf-8", "replace").split("\0"):
            if rel:
                yield root / rel
        return
    for dp, dns, fns in os.walk(root):
        dns[:] = [d for d in dns if d not in SKIP_DIRS]
        for fn in fns:
            yield Path(dp) / fn


def scan(root, tracked, deny):
    hits = []  # (rel, line, rule, snippet)
    deny_res = [(t, re.compile(re.escape(t), re.I)) for t in deny]
    for f in files_of(root, tracked):
        try:
            rel = f.relative_to(root).as_posix()
        except ValueError:
            rel = str(f)
        for t, rx in deny_res:  # file names
            if rx.search(rel):
                hits.append((rel, 0, "deny-name", t))
        try:
            size = f.stat().st_size
        except OSError:
            continue
        if f.suffix.lower() in BIN_EXT:
            hits.append((rel, 0, "binary", f"{size} bytes"))
            continue
        if size > MAX_BYTES:
            hits.append((rel, 0, "big-file", f"{size} bytes"))
            continue
        try:
            text = f.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for n, line in enumerate(text.splitlines(), 1):
            for rule, rx in RULES.items():
                m = rx.search(line)
                if m:
                    hits.append((rel, n, rule, m.group(0)[:80]))
            for t, rx in deny_res:
                if rx.search(line):
                    hits.append((rel, n, "deny", t))
    return hits


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("root")
    ap.add_argument("--tracked", action="store_true")
    ap.add_argument("--report")
    ap.add_argument("--denylist")
    ap.add_argument("--allow-binary", action="append", default=[],
                    help="repo-relative path whose 'binary' finding is accepted (repeatable)")
    a = ap.parse_args()
    root = Path(a.root).resolve()
    deny, src = load_deny(a.denylist)
    hits = [h for h in scan(root, a.tracked, deny)
            if not (h[2] == "binary" and h[0] in a.allow_binary)]
    by_rule = Counter(h[2] for h in hits)
    by_file = defaultdict(list)
    for h in hits:
        by_file[h[0]].append(h)
    lines = [f"# Leak scan: {root}", f"deny list: {src} ({len(deny)} terms); tracked-only={a.tracked}",
             f"findings: {len(hits)} in {len(by_file)} files", "",
             "## By rule", *[f"- {r}: {c}" for r, c in by_rule.most_common()], "", "## By file (most hits first)"]
    for rel, hs in sorted(by_file.items(), key=lambda kv: -len(kv[1])):
        rc = Counter(h[2] for h in hs)
        lines.append(f"- {rel}: {len(hs)} ({', '.join(f'{k} {v}' for k, v in rc.most_common())})")
        for h in hs[:3]:
            lines.append(f"    L{h[1]} [{h[2]}] {h[3]}")
    out = "\n".join(lines)
    if a.report:
        Path(a.report).write_text(out, encoding="utf-8")
        print(f"{len(hits)} findings in {len(by_file)} files -> {a.report}")
    else:
        print(out)
    return 1 if hits else 0


if __name__ == "__main__":
    sys.exit(main())
