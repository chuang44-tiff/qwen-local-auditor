"""The judge prompt: the section telling it what became of its earlier tests, and the
rule that keeps it testing the part instead of its own tests or the harness."""
from __future__ import annotations

from lib.team import prompts
from team_fixtures import two_part_plan


def _jp(**kw):
    plan = two_part_plan()
    return prompts.judge_prompt(plan, plan.parts[0], "FAILED tests/test_a.py\n", [],
                                "tests/judge/api/", **kw)


def test_judge_prompt_lists_earlier_tests():
    jp = _jp(judge_tests=[
        {"check_id": "api.j1", "state": "active", "why": ""},
        {"check_id": "api.j2", "state": "dropped",
         "why": "failed two rounds running after the fix"},
    ])
    assert "Your earlier tests:" in jp
    assert "- api.j1: active" in jp
    assert "- api.j2: dropped as disputed -- failed two rounds running after the fix" in jp
    # no tests yet: no section
    assert "Your earlier tests" not in _jp()
    assert "Your earlier tests" not in _jp(judge_tests=[])
    # a long why is cut to at most 200 chars, and the item stays one line
    jp2 = _jp(judge_tests=[{"check_id": "api.j3", "state": "dropped",
                            "why": ("the judge asserted against its own last run, "
                                    * 40)[:1000]}])
    line = next(ln for ln in jp2.splitlines() if ln.startswith("- api.j3: "))
    assert line.startswith("- api.j3: dropped as disputed -- ")
    assert len(line.split(" -- ", 1)[1]) <= 200


def _cp(**kw):
    plan = two_part_plan()
    return prompts.coder_prompt(plan, plan.parts[1], **kw)


def test_coder_prompt_handed_section():
    """The hand-over block names the owner, lists at most 30 paths and caps the
    rest, and tells the coder the files are read-only for it."""
    paths = ["src/api/f%02d.py" % i for i in range(35)]
    text = _cp(first=True, handed=[("api", paths)])
    assert "The harness copied the current files of part 'api' into your clone:" in text
    body = text[text.index("The harness copied the current files"):].splitlines()
    assert body[1:31] == ["- " + p for p in paths[:30]]
    assert body[31] == "- ... and 5 more"
    assert body[32] == "They belong to part 'api': read and use them, never edit them."
    # at most 30 paths: no trailer line
    short = _cp(first=True, handed=[("api", ["src/api/a.py"])])
    assert "- src/api/a.py" in short and "... and" not in short
    # nothing handed over: no section at all
    assert "The harness copied" not in _cp(first=True)


def test_judge_prompt_forbids_meta_tests():
    jp = _jp()
    assert "Never read, parse, import, glob or inspect other test files" in jp
    # the whole rule, exactly as the spec words it, contiguous in the assembled prompt
    assert ("Test the part's code through its interface only. Never read, parse, "
            "import, glob or inspect other test files (including your earlier "
            "tests), the harness or anything outside the repository, and never "
            "write an absolute path. Such a candidate is refused.") in jp
    assert ("An earlier test of yours that was dropped was disputed: do not write "
            "it again, and do not write tests about it." in jp)
