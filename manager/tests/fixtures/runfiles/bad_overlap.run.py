PROJECT = "__PROJECT__"
STEPS = [
    {"id": "one", "text": "First", "scope": ["dispatch/a"], "checks": ["unit"], "evidence": [], "parallel": True},
    {"id": "two", "text": "Second", "scope": ["dispatch/a/sub"], "checks": ["unit"], "evidence": [], "parallel": True},
]
raise SystemExit(am_run.main(__file__))
