"""The build team's documentation: the reference page exists and reads short, the
local-coder skill carries the team without losing its rules, the configuration page
holds a row for every team knob, the two frozen SKILL.md pages sit untouched, every
team module opens with the future import, and the reference page carries none of the
words this was built out of."""
from __future__ import annotations

import pathlib
import shutil
import subprocess

import pytest

from lib.team import cli

ROOT = pathlib.Path(__file__).resolve().parents[1]
TEAM_DOC = ROOT / "skill" / "local-auditor" / "reference" / "team.md"
CODER_SKILL = ROOT / "skill" / "local-coder" / "SKILL.md"
CONFIG_DOC = ROOT / "skill" / "local-auditor" / "reference" / "configuration.md"
AUDITOR_SKILL = ROOT / "skill" / "local-auditor" / "SKILL.md"
SWARM_SKILL = ROOT / "skill" / "local-swarm" / "SKILL.md"
TEAM_LIB = ROOT / "skill" / "local-auditor" / "lib" / "team"


def test_team_reference_exists_and_short():
    assert TEAM_DOC.is_file(), "skill/local-auditor/reference/team.md is missing"
    text = TEAM_DOC.read_text(encoding="utf-8")
    assert len(text.splitlines()) < 200, "team.md is over its 200-line budget"
    for needle in ("--team", "--team-clean", "tests/judge/", "fail"):
        assert needle in text, needle


def test_coder_skill_mentions_team_and_keeps_rules():
    text = CODER_SKILL.read_text(encoding="utf-8")
    for needle in ("--team", "--until-done", "DEVIATION", "sh -c",
                   "11", "12", "13", "14", "15"):
        assert needle in text, needle
    assert len(text.splitlines()) < 200, "local-coder SKILL.md is over 200 lines"


def test_configuration_has_team_table():
    text = CONFIG_DOC.read_text(encoding="utf-8")
    for attr, var, _kind, _low, _high in cli._KNOBS:
        flag = "--" + attr.replace("_", "-")
        assert flag in text, "configuration.md has no row for %s" % flag
        assert var in text, "configuration.md never names %s" % var


@pytest.mark.skipif(shutil.which("git") is None, reason="needs git")
def test_frozen_skill_files_untouched():
    for path in (AUDITOR_SKILL, SWARM_SKILL):
        text = path.read_text(encoding="utf-8")
        assert len(text.splitlines()) == 199, "%s is not at its 199-line cap" % path
        p = subprocess.run(["git", "diff", "--quiet", "HEAD", "--", str(path)],
                           cwd=str(ROOT))
        assert p.returncode == 0, "%s changed against HEAD" % path


def test_new_modules_have_future_import():
    for path in sorted(TEAM_LIB.glob("*.py")):
        if path.name == "__init__.py":
            continue
        text = path.read_text(encoding="utf-8")
        assert "from __future__ import annotations" in text, path


def test_team_docs_have_no_process_words():
    text = TEAM_DOC.read_text(encoding="utf-8")
    # the repair-loop phrase is assembled from adjacent literals so that this
    # very list does not trip the repo-wide process-narration scan
    # (test_public_hygiene forbids it as prose)
    for word in ("Task ", "R7", "design doc", "fix" " round", "/home/"):
        assert word not in text, "team.md carries the process word %r" % word


def test_docs_mention_roles():
    text = TEAM_DOC.read_text(encoding="utf-8")
    for needle in ("## Role team (`--roles`)", "auditor", "debugger", "rescue",
                   "accepted over audit", "audit-skipped", "parts stopped",
                   "--audit-cap", "--stuck-after", "--debug-episodes",
                   "--budget-seconds", "## Roles", "state.json"):
        assert needle in text, needle
    assert "--roles" in CODER_SKILL.read_text(encoding="utf-8")
