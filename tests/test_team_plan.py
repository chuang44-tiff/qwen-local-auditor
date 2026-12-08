"""The build-team plan file parser: parsing, the part rules, and the repo-side checks."""
import shutil
import subprocess

import pytest

from lib.team import plan

_NEEDS_GIT = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

PLAN = """# Goal
Build the API and the pages.

# Setup
pip install -e .

# Test command
python3 -m pytest -q

# Checklist
- [ ] the suite is green -- check: test tests/test_app.py

# Part: api
Owns: src/api/
Provides: the routes.

Wire the routes.

## Checks
- [ ] routes answer -- check: test tests/test_api.py

# Part: ui
Owns: src/ui/
Consumes: the routes.

Render the pages.

## Checks
- [ ] pages render -- check: test tests/test_ui.py
- [ ] the click path -- check: cmd python3 -m pytest -q tests/test_ui_click.py
"""

_CHK1 = "- [ ] first check -- check: cmd true"
_CHK2 = "- [ ] second check -- check: test tests/two.py"

_OMIT = object()


def _part_block(pid, owns, checks=None):
    block = "# Part: %s\nOwns: %s\n\nThe %s half.\n" % (pid, owns, pid)
    if checks is not None:
        block += "\n## Checks\n" + checks
    return block


def _plan_text(part_blocks, setup=_OMIT, test_cmd="python3 -m pytest -q",
               checklist="- [ ] the suite is green -- check: test tests/test_app.py"):
    lines = ["# Goal", "Build the halves.", ""]
    if setup is not _OMIT:
        lines += ["# Setup", setup, ""]
    if test_cmd is not _OMIT:
        lines += ["# Test command", test_cmd, ""]
    lines += ["# Checklist", checklist, ""]
    for block in part_blocks:
        lines += [block, ""]
    return "\n".join(lines)


def test_parse_minimal_two_parts():
    p = plan.parse_plan(PLAN)
    assert [q.id for q in p.parts] == ["api", "ui"]
    ids = [c.id for c in p.checklist] + [c.id for q in p.parts for c in q.checks]
    assert ids == ["all.1", "api.1", "ui.1", "ui.2"]
    assert isinstance(p.parts[0].owns, tuple)
    assert p.parts[0].owns == ("src/api/",)
    assert p.parts[0].provides == "the routes."
    assert p.parts[1].consumes == "the routes."
    assert p.parts[0].description == "Wire the routes."
    assert p.goal == "Build the API and the pages."
    assert p.setup == "pip install -e ."
    assert p.test_cmd == "python3 -m pytest -q"
    assert p.text == PLAN
    assert (p.checklist[0].text, p.checklist[0].kind, p.checklist[0].arg) == \
        ("the suite is green", "test", "tests/test_app.py")
    assert p.parts[1].checks[1].kind == "cmd"


def test_crlf_parses_like_lf():
    assert plan.parse_plan(PLAN.replace("\n", "\r\n")).parts == plan.parse_plan(PLAN).parts


def test_check_none_refused():
    text = _plan_text([_part_block("api", "src/api/", checks="- [ ] skip me -- check: none")])
    with pytest.raises(plan.PlanError) as ei:
        plan.parse_plan(text)
    assert "skip me" in str(ei.value)
    text = _plan_text([_part_block("api", "src/api/", checks="- [ ] bare item")])
    with pytest.raises(plan.PlanError) as ei:
        plan.parse_plan(text)
    assert "bare item" in str(ei.value)


def test_bad_check_line_refused():
    # A line that LOOKS like a check but names no real kind must not slip through as
    # unverified: the taskfile error is re-raised as a PlanError with its message.
    text = _plan_text([_part_block("api", "src/api/", checks="- [ ] odd one -- check: maybe 1")])
    with pytest.raises(plan.PlanError, match="unknown check kind"):
        plan.parse_plan(text)


def test_check_cmd_shell_operator_refused():
    # The taskfile's shell scan guards a cmd check too, and its error must arrive as a
    # PlanError -- while the documented way to use a shell (quoted, inside sh -c) passes.
    ok = _plan_text([_part_block("api", "src/api/",
                                 checks="- [ ] tidy -- check: cmd sh -c 'cd x && ls'")])
    assert plan.parse_plan(ok).parts[0].checks[0].arg == "sh -c 'cd x && ls'"
    bad = _plan_text([_part_block("api", "src/api/", checks="- [ ] boom -- check: cmd a && b")])
    with pytest.raises(plan.PlanError) as ei:
        plan.parse_plan(bad)
    assert "&&" in str(ei.value)


def test_empty_top_level_checklist_refused():
    with pytest.raises(plan.PlanError, match="no checklist items"):
        plan.parse_plan(_plan_text([_part_block("api", "src/api/", checks=_CHK1)],
                                   checklist="prose where the checks should be"))


def test_many_parts_parse():
    # Scale probe: a large team still parses, and the quadratic overlap scan stays silent
    # for disjoint ownership.
    blocks = [_part_block("p%03d" % i, "src/p%03d/x.py" % i, checks=_CHK1) for i in range(300)]
    p = plan.parse_plan(_plan_text(blocks))
    assert len(p.parts) == 300
    assert plan.owner_of(p, "src/p299/x.py") == "p299"
    assert plan.owner_of(p, "src/p300/x.py") is None


def test_part_without_checks_refused():
    with pytest.raises(plan.PlanError, match="api"):
        plan.parse_plan(_plan_text([_part_block("api", "src/api/")]))        # no ## Checks at all
    with pytest.raises(plan.PlanError, match="no checklist items"):
        plan.parse_plan(_plan_text([_part_block("api", "src/api/", checks="")]))


def test_no_parts_refused():
    with pytest.raises(plan.PlanError, match="at least one"):
        plan.parse_plan(_plan_text([]))


def _without_section(text, key):
    """text with the given '# ' heading and its body cut out."""
    out, keep = [], True
    for line in text.split("\n"):
        if line.startswith("# "):
            keep = line.strip() != key
        if keep:
            out.append(line)
    return "\n".join(out)


def test_missing_sections_refused():
    text = _plan_text([_part_block("api", "src/api/", checks=_CHK1)])
    for key in ("# Goal", "# Checklist"):
        with pytest.raises(plan.PlanError, match="missing section"):
            plan.parse_plan(_without_section(text, key))
    with pytest.raises(plan.PlanError, match="missing section"):
        plan.parse_plan("")                              # not a plan at all


def test_duplicate_section_refused():
    text = _plan_text([_part_block("api", "src/api/", checks=_CHK1)])
    with pytest.raises(plan.PlanError, match="duplicate section"):
        plan.parse_plan(text + "\n# Goal\nAgain.\n")


def test_text_before_first_heading_refused():
    text = "loose words\n" + _plan_text([_part_block("api", "src/api/", checks=_CHK1)])
    with pytest.raises(plan.PlanError, match="outside any section"):
        plan.parse_plan(text)


def test_unknown_heading_refused():
    text = _plan_text([_part_block("api", "src/api/", checks=_CHK1)]) + "\n# Notes\nSomething.\n"
    with pytest.raises(plan.PlanError, match="unknown section heading"):
        plan.parse_plan(text)


def test_checks_heading_outside_part_refused():
    stray = "- [ ] the suite is green -- check: test tests/test_app.py\n\n## Checks\n" \
            "- [ ] misplaced -- check: cmd true"
    with pytest.raises(plan.PlanError, match="outside a"):
        plan.parse_plan(_plan_text([_part_block("api", "src/api/", checks=_CHK1)],
                                   checklist=stray))


def test_overlap_refused():
    text = _plan_text([_part_block("api", "src/", checks=_CHK1),
                       _part_block("ui", "src/api.py", checks=_CHK2)])
    with pytest.raises(plan.PlanError, match="overlap"):
        plan.parse_plan(text)


def test_overlap_case_insensitive():
    text = _plan_text([_part_block("api", "Src/A.py", checks=_CHK1),
                       _part_block("ui", "src/a.py", checks=_CHK2)])
    with pytest.raises(plan.PlanError, match="overlap"):
        plan.parse_plan(text)


def test_shared_prefix_is_not_an_overlap():
    # src/api and src/apix.py share letters, not a path boundary: no overlap.
    text = _plan_text([_part_block("api", "src/api", checks=_CHK1),
                       _part_block("ui", "src/apix.py", checks=_CHK2)])
    p = plan.parse_plan(text)
    assert plan.owner_of(p, "src/api/r.py") == "api"
    assert plan.owner_of(p, "src/apix.py") == "ui"


@pytest.mark.parametrize("bad", ["../x", "/abs", "a*b", "a?b", "a[b]", "a(b)",
                                 "tests/judge/x.py", ""])
def test_bad_owned_path_refused(bad):
    owns = "src/a.py, ,src/b.py" if bad == "" else bad
    with pytest.raises(plan.PlanError) as ei:
        plan.parse_plan(_plan_text([_part_block("api", owns, checks=_CHK1)]))
    if bad:
        assert bad in str(ei.value)
    else:
        assert "empty owned path" in str(ei.value)     # the empty entry in Owns


def test_owns_splits_on_comma():
    p = plan.parse_plan(_plan_text([_part_block("api", "a, b/", checks=_CHK1)]))
    assert p.parts[0].owns == ("a", "b/")


def test_reserved_dir_refused():
    # The judge's own dir is off-limits at any depth, whatever its case.
    for owns in ("tests/judge", "tests/judge/x.py", "TESTS/Judge/x.py"):
        with pytest.raises(plan.PlanError, match="reserved"):
            plan.parse_plan(_plan_text([_part_block("api", owns, checks=_CHK1)]))


def test_part_without_owns_refused():
    with pytest.raises(plan.PlanError, match="owns no path"):
        plan.parse_plan(_plan_text([_part_block("api", "", checks=_CHK1)]))


@_NEEDS_GIT
def test_submodule_path_refused(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo),
                        "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", *args],
                       check=True, capture_output=True)

    git("init", "-q")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("x\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "init")
    # a gitlink's sha is a commit id in the OTHER repo; git only refuses the all-zero one
    git("update-index", "--add", "--cacheinfo", "160000,%s,vendor/lib" % ("1" * 40))
    git("commit", "-qm", "gitlink")

    bad = plan.parse_plan(_plan_text([_part_block("vend", "vendor/lib/x", checks=_CHK1),
                                      _part_block("api", "src/a.py", checks=_CHK2)]))
    with pytest.raises(plan.PlanError, match="gitlink"):
        plan.validate(bad, str(repo), "HEAD")
    # The part must own the gitlink itself as well, and a neighbour is still fine:
    at = plan.parse_plan(_plan_text([_part_block("vend", "vendor/lib", checks=_CHK1),
                                     _part_block("api", "src/a.py", checks=_CHK2)]))
    with pytest.raises(plan.PlanError, match="gitlink"):
        plan.validate(at, str(repo), "HEAD")
    upper = plan.parse_plan(_plan_text([_part_block("vend", "Vendor/Lib/x", checks=_CHK1),
                                        _part_block("api", "src/a.py", checks=_CHK2)]))
    with pytest.raises(plan.PlanError, match="gitlink"):
        plan.validate(upper, str(repo), "HEAD")
    slashed = plan.parse_plan(_plan_text([_part_block("vend", "vendor/lib/", checks=_CHK1),
                                          _part_block("api", "src/a.py", checks=_CHK2)]))
    with pytest.raises(plan.PlanError, match="gitlink"):
        plan.validate(slashed, str(repo), "HEAD")
    ok = plan.parse_plan(_plan_text([_part_block("vend", "vendor/other.py", checks=_CHK1),
                                     _part_block("api", "src/a.py", checks=_CHK2)]))
    plan.validate(ok, str(repo), "HEAD")


@_NEEDS_GIT
def test_validate_bad_base_refused(tmp_path):
    repo = tmp_path / "r"
    repo.mkdir()
    subprocess.run(["git", "init", "-q", str(repo)], check=True, capture_output=True)
    p = plan.parse_plan(_plan_text([_part_block("api", "src/a.py", checks=_CHK1)]))
    with pytest.raises(plan.PlanError, match="ls-tree"):
        plan.validate(p, str(repo), "no-such-rev")


@_NEEDS_GIT
def test_gitlinks_ignores_git_env(tmp_path, monkeypatch):
    # An inherited GIT_DIR must not steer the gitlink query at another repository:
    # with one pointing at nothing, validate still finds the gitlink in THIS repo.
    repo = tmp_path / "repo"
    repo.mkdir()

    def git(*args):
        subprocess.run(["git", "-C", str(repo),
                        "-c", "user.name=t", "-c", "user.email=t@example.com",
                        "-c", "commit.gpgsign=false", *args],
                       check=True, capture_output=True)

    git("init", "-q")
    (repo / "src").mkdir()
    (repo / "src" / "a.py").write_text("x\n", encoding="utf-8")
    git("add", "-A")
    git("commit", "-qm", "init")
    git("update-index", "--add", "--cacheinfo", "160000,%s,vendor/lib" % ("1" * 40))
    git("commit", "-qm", "gitlink")
    monkeypatch.setenv("GIT_DIR", "/nonexistent")
    bad = plan.parse_plan(_plan_text([_part_block("vend", "vendor/lib/x", checks=_CHK1),
                                      _part_block("api", "src/a.py", checks=_CHK2)]))
    with pytest.raises(plan.PlanError, match="gitlink"):
        plan.validate(bad, str(repo), "HEAD")
    ok = plan.parse_plan(_plan_text([_part_block("vend", "vendor/other.py", checks=_CHK1),
                                     _part_block("api", "src/a.py", checks=_CHK2)]))
    plan.validate(ok, str(repo), "HEAD")


@pytest.mark.parametrize("path,tracked,want", [
    ("tests/test_a.py", True, True),
    ("src/a_test.go", True, True),
    ("pkg/x.spec.ts", True, True),
    ("conftest.py", True, True),
    ("src/a.py", True, False),
    ("tests/test_new.py", False, False),
    ("test/helper.py", True, True),        # a bare "test" segment protects the dir
    ("pytest.ini", True, True),
    ("src/helper.py", False, False),
])
def test_protected_rule(path, tracked, want):
    assert plan.is_protected(path, tracked) is want


def test_owner_of():
    p = plan.parse_plan(PLAN)
    assert plan.owner_of(p, "src/api/x.py") == "api"
    assert plan.owner_of(p, "README.md") is None
    assert plan.owner_of(p, "src/apix.py") is None          # boundary: not under src/api/
    assert plan.owner_of(p, "src/api") == "api"              # the owned directory itself
    assert plan.owner_of(p, "SRC/UI/x.py") == "ui"           # case-insensitive
    spaced = plan.parse_plan(_plan_text([_part_block("api", "src/my dir/", checks=_CHK1)]))
    assert plan.owner_of(spaced, "src/my dir/x.py") == "api"  # spaces ride inside a path


def test_missing_test_command_refused():
    blocks = [_part_block("api", "src/api/", checks=_CHK1)]
    with pytest.raises(plan.PlanError, match="Test command"):
        plan.parse_plan(_plan_text(blocks, test_cmd=_OMIT))     # section absent
    with pytest.raises(plan.PlanError, match="Test command"):
        plan.parse_plan(_plan_text(blocks, test_cmd=""))        # section empty


def test_setup_with_shell_operator_refused():
    blocks = [_part_block("api", "src/api/", checks=_CHK1)]
    assert plan.parse_plan(_plan_text(blocks)).setup == ""       # optional section
    assert plan.parse_plan(_plan_text(blocks, setup="make build")).setup == "make build"
    with pytest.raises(plan.PlanError) as ei:
        plan.parse_plan(_plan_text(blocks, setup="pip install . && make"))
    assert "&&" in str(ei.value)
    with pytest.raises(plan.PlanError, match="Test command"):
        plan.parse_plan(_plan_text(blocks, test_cmd="make && pytest"))
    with pytest.raises(plan.PlanError, match="cannot split"):
        plan.parse_plan(_plan_text(blocks, setup='pip install "unclosed'))


def test_duplicate_part_id_refused():
    text = _plan_text([_part_block("api", "src/api/", checks=_CHK1),
                       _part_block("api", "src/ui/", checks=_CHK2)])
    with pytest.raises(plan.PlanError, match="duplicate part id"):
        plan.parse_plan(text)


def test_bad_part_id_refused():
    with pytest.raises(plan.PlanError, match="part id"):
        plan.parse_plan(_plan_text([_part_block("API", "src/api/", checks=_CHK1)]))
    with pytest.raises(plan.PlanError, match="part id"):
        plan.parse_plan(_plan_text([_part_block("a_b", "src/api/", checks=_CHK1)]))
    with pytest.raises(plan.PlanError, match="part id"):
        plan.parse_plan(_plan_text([_part_block("x" * 25, "src/api/", checks=_CHK1)]))
    long_id = "a" + "b" * 23                                  # 24 chars: the longest legal id
    assert plan.parse_plan(_plan_text([_part_block(long_id, "src/api/", checks=_CHK1)])).parts[0].id == long_id
    # headings are exact: the space after the colon belongs to '# Part: <id>'
    with pytest.raises(plan.PlanError, match="unknown section heading"):
        plan.parse_plan(_plan_text(["# Part:api\nOwns: src/api/\n\nThe api half.\n\n## Checks\n" + _CHK1]))


# ------------------------------------------------- dependency manifests (roles)
def test_owned_pyproject_editable_in_roles():
    assert plan.is_protected("pyproject.toml", True) is True
    assert plan.is_protected("pyproject.toml", True,
                             explicit_owns=("pyproject.toml",)) is False
    assert plan.is_protected("web/requirements-dev.txt", True,
                             explicit_owns=("web/requirements-dev.txt",)) is False
    assert "pom.xml" in plan.DEP_MANIFESTS and "uv.lock" in plan.LOCKFILES


def test_conftest_still_protected_even_if_owned():
    for name in ("conftest.py", "pytest.ini", "tox.ini", "setup.cfg"):
        assert plan.is_protected(name, True, explicit_owns=(name,)) is True


def test_dir_owner_does_not_unprotect_pyproject():
    assert plan.is_protected("pkg/pyproject.toml", True,
                             explicit_owns=("pkg/",)) is True
    assert plan.is_protected("pkg/pyproject.toml", True,
                             explicit_owns=("pkg/other.toml",)) is True


def test_old_signature_unchanged():
    assert plan.is_protected("tests/test_a.py", True) is True
    assert plan.is_protected("tests/test_a.py", False) is False
    assert plan.is_protected("src/a.py", True) is False
    assert plan.is_protected("pytest.ini", True) is True


def test_headings_inside_code_fences_are_body_text():
    fenced = ("# Part: api\nOwns: src/api/\n\nRaise on bad input:\n\n```python\n"
              "# Graph is malformed\nraise ValueError('bad')\n## Checks\nOwns: other/\n```\n\n"
              "~~~\n# Part: fake\n~~~\n\n## Checks\n- [ ] api tests -- check: test tests/test_api.py\n")
    p = plan.parse_plan(_plan_text([fenced], checklist="- [ ] ok -- check: test tests/t.py\n"
                                   "\n```\n# not a heading\n## Checks\n```"))
    assert [q.id for q in p.parts] == ["api"]
    assert p.parts[0].owns == ("src/api/",)
    assert "# Graph is malformed" in p.parts[0].description
    assert [c.id for c in p.parts[0].checks] == ["api.1"]
