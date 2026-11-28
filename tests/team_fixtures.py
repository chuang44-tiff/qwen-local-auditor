"""Shared fixtures for the build-team tests: a fake-agent directory, a tiny repository
and a two-part plan."""
from __future__ import annotations

import pathlib

from lib.team import plan
from swarm_fixtures import git_repo

PLAN_TEXT = """# Goal
Add the two halves.

# Test command
python3 -m pytest -q

# Checklist
- [ ] the suite is green -- check: cmd python3 -m pytest -q

# Part: api
Owns: src/api/
Provides: the api module.

Make the api answer.

## Checks
- [ ] the api check passes -- check: cmd python3 -m pytest -q tests/test_a.py

# Part: ui
Owns: src/ui/
Consumes: the api module.

Render from the api.

## Checks
- [ ] the ui check passes -- check: cmd python3 -m pytest -q tests/test_a.py
"""


def fake_env(tmp_path, roles: dict) -> dict:
    """A $FAKE_SWARM_DIR holding one behaviour file per role in `roles`
    ({"team-coder": "<python source>"}), plus the env the fake agent reads: the dir
    itself and no sleep between calls."""
    d = pathlib.Path(tmp_path) / "fake"
    d.mkdir(parents=True, exist_ok=True)
    for stem, source in roles.items():
        (d / ("%s.py" % stem)).write_text(source, encoding="utf-8")
    return {"FAKE_SWARM_DIR": str(d), "FAKE_SWARM_SLEEP": "0"}


def tiny_repo(path) -> pathlib.Path:
    """A committed git repo with the two parts' directories and one test file."""
    return git_repo(path, {"src/api/a.py": "ALPHA = 1\n",
                           "src/ui/b.py": "X = 1\n",
                           "tests/test_a.py": "def test_a():\n    assert True\n",
                           ".gitignore": "__pycache__/\n"})


def tiny_repo_with(path, extra=None) -> pathlib.Path:
    """tiny_repo plus any extra {relpath: text} files, all committed together."""
    files = {"src/api/a.py": "ALPHA = 1\n",
             "src/ui/b.py": "X = 1\n",
             "tests/test_a.py": "def test_a():\n    assert True\n",
             ".gitignore": "__pycache__/\n"}
    files.update(extra or {})
    return git_repo(path, files)


def two_part_plan_text() -> str:
    return PLAN_TEXT


def two_part_plan():
    return plan.parse_plan(PLAN_TEXT)
