"""After the part loop, offline on the swarm's fake agent: commit, merge in a scratch
clone, the full check set, one owner per integration failure and its repair, the judge
tests as their own commit on the published ref, refusing a publish whose checks touch
the source, keeping everything for a run that did not pass, the manifest's guarded
cleanup and the report.

Parts are built the way tests/test_team_loop.py builds them (fake agent via
agents.Launcher, team_fixtures.tiny_repo, cmd checks keyed to a file the coder
behaviour writes); the plan's checklist is what integrate runs, and the tests drive
finish.finish(run, result, finish.Manifest(root)) after run.build()."""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest

from lib.team import agents, cli, finish, gitops, judge, loop, plan
from swarm_fixtures import FAKE
from team_fixtures import fake_env, tiny_repo_with

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

# --team is refused on Windows unless --goal is given (lib/team/cli.py): every test
# here that builds a run (run.build, _build_and_finish) spawns agent children over
# POSIX-shaped clones and cannot pass there. The pure report/summary tests keep
# running.
nt_skip = pytest.mark.skipif(os.name == "nt",
                             reason="--team builds on Linux and macOS only")

PY = sys.executable.replace("\\", "/")
TEST_CMD = "%s -m pytest -q" % PY
DONE_CHECK = ('- [ ] {pid} done -- check: cmd python3 -c "import pathlib,sys; '
              'sys.exit(0 if pathlib.Path(\'src/{pid}/done.txt\').exists() else 1)"')


def plan_text(parts=("api", "ui"), checklist=None, checks=None, setup=""):
    lines = ["# Goal", "Make both halves true.", "",
             "# Test command", TEST_CMD, ""]
    if setup:
        lines += ["# Setup", setup, ""]
    lines += ["# Checklist"]
    lines += list(checklist or ["- [ ] the suite is green -- check: cmd %s" % TEST_CMD])
    lines.append("")
    for pid in parts:
        lines += ["# Part: %s" % pid, "Owns: src/%s/" % pid, "",
                  "Make %s true." % pid, "", "## Checks",
                  (checks or {}).get(pid, DONE_CHECK.format(pid=pid)), ""]
    return "\n".join(lines)


# --------------------------------------------------------------------- tool sources
def _traceback(paths):
    """A tool source that prints a traceback naming exactly these repo paths and fails."""
    lines = ["import sys", 'sys.stdout.write("Traceback (most recent call last):\\n")']
    for p in paths:
        lines.append('sys.stdout.write(\'  File "%s", line 3, in <module>\\n\')' % p)
        lines.append('sys.stdout.write("    boom()\\n")')
        lines.append('sys.stdout.write("NameError: name boom is not defined\\n")')
    lines.append("sys.exit(1)")
    return "\n".join(lines) + "\n"


ALLCHECK_SRC = (
    "import pathlib, sys\n"
    'if pathlib.Path("src/api/fixed.txt").exists():\n'
    "    sys.exit(0)\n"
) + _traceback(["src/api/a.py"])

BOTH_SRC = _traceback(["src/api/a.py", "src/ui/b.py"])

GEN_SRC = (
    "import pathlib\n"
    'p = pathlib.Path("src/api/gen.txt")\n'
    'p.write_bytes((p.read_bytes() if p.exists() else b"") + b"x")\n'
)

# ---------------------------------------------------------------------- behaviours
_HEAD = '''
import contextlib, os, pathlib, re, time

def _calls(d, name):
    f = d / name
    n = int(f.read_text()) if f.exists() else 0
    f.write_text(str(n + 1))
    return n + 1

def _jconc(d):
    others = [p.name for p in d.iterdir() if p.name.startswith("judge-live-")]
    with open(d / "judge_conc", "a", encoding="utf-8") as fh:
        fh.write(str(len(others)) + "\\n")
    me = d / ("judge-live-" + str(os.getpid()))
    me.write_text("x")
    return me

def _done(cwd, pid):
    with open(os.path.join(cwd, "src", pid, "done.txt"), "w") as fh:
        fh.write("done\\n")
'''

_CODER_DONE = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    _calls(d, "coder-calls-" + pid)
    _done(cwd, pid)
    return 0, "wrote " + pid
'''

_CODER_DONE_AT = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    with open(os.path.join(cwd, "src", pid, "log.txt"), "a") as fh:
        fh.write("attempt " + str(call) + "\\n")
    need = {"api": {{API_N}}, "ui": {{UI_N}}}.get(pid, 1)
    if call >= need:
        _done(cwd, pid)
    return 0, "worked on " + pid + " round " + str(call)
'''

_CODER_REPAIR = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    _done(cwd, pid)
    if pid == "api" and call >= 2:
        with open(os.path.join(cwd, "src", "api", "fixed.txt"), "w") as fh:
            fh.write("fixed\\n")
    return 0, "worked on " + pid + " round " + str(call)
'''

_CODER_CHANGES = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "api":
        with open(os.path.join(cwd, "src", "api", "log.txt"), "a") as fh:
            fh.write("attempt " + str(call) + "\\n")
    else:
        _done(cwd, pid)
    return 0, "changed " + pid + " round " + str(call)
'''

_JUDGE_QUIET = _HEAD + '''
def answer(prompt, resumed):
    return 0, "DIAGNOSIS: something upstream never landed\\nCANDIDATES: none"
'''

_JUDGE_CAND = _HEAD + '''
CANDIDATE = ("import pathlib\\n\\n\\ndef test_j():\\n"
             "    assert pathlib.Path('src/api/done.txt').exists()\\n")

def answer(prompt, resumed):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    me = _jconc(d)
    text = "DIAGNOSIS: still broken\\nCANDIDATES: none"
    m_part = re.search(r"part '(\\w+)'", prompt)
    m_cand = re.search(r"ONLY under (\\S+) --", prompt)
    if (m_part and m_part.group(1) == "api" and m_cand
            and not (d / "judge_written").exists()):
        (d / "judge_written").write_text("x")
        p = pathlib.Path(m_cand.group(1)) / "test_never.py"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(CANDIDATE)
        text = "DIAGNOSIS: done.txt never lands\\nCANDIDATES: test_never.py"
    with contextlib.suppress(OSError):
        me.unlink()
    return 0, text
'''

_JUDGE_THINK = _HEAD + '''
def answer(prompt, resumed):
    return 0, ("DIAGNOSIS: <thinking>secret</thinking> the done file never lands "
               "<thinking>dangling to the end\\nCANDIDATES: none")
'''

# a judge answer in the shape a real one comes back in: ## headings, a fenced block,
# and far more than one line and 2000 characters of diagnosis
_JUDGE_LONG = _HEAD + '''
CANDIDATE = ("import pathlib\\n\\n\\ndef test_j():\\n"
             "    assert pathlib.Path('src/api/done.txt').exists()\\n")

def _body():
    lines = ["## Diagnosis", ""]
    n = 0
    while len("\\n".join(lines)) < 2200:
        n += 1
        lines.append("### cause %d: done.txt never lands, the write is skipped" % n)
        lines.append("```")
        lines.append("assert pathlib.Path('src/api/done.txt').exists()  # line %d" % n)
        lines.append("```")
    lines.append("## End of the diagnosis")
    return "\\n".join(lines)

def answer(prompt, resumed):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    m_part = re.search(r"part '(\\w+)'", prompt)
    m_cand = re.search(r"ONLY under (\\S+) --", prompt)
    if (m_part and m_part.group(1) == "api" and m_cand
            and not (d / "judge_written").exists()):
        (d / "judge_written").write_text("x")
        p = pathlib.Path(m_cand.group(1)) / "test_never.py"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(CANDIDATE)
        return 0, _body() + "\\nCANDIDATES: test_never.py"
    return 0, _body() + "\\nCANDIDATES: none"
'''


def _coder_done_at(api_n=1, ui_n=1):
    return (_CODER_DONE_AT.replace("{{API_N}}", str(api_n))
            .replace("{{UI_N}}", str(ui_n)))


# ----------------------------------------------------------------------- harness
def _make(tmp_path, monkeypatch, *, roles=None, knobs=None, plan_txt=None,
          tag="run", repo_files=None, clock=None):
    root = tmp_path / ("team-" + tag)
    root.mkdir(parents=True, exist_ok=True)
    (root / ".no-hooks").mkdir(exist_ok=True)
    monkeypatch.setenv("QWEN_TEST_WORKTREES", str(tmp_path / ("wts-" + tag)))
    repo = tiny_repo_with(tmp_path / ("repo-" + tag), repo_files)
    fake = fake_env(tmp_path / tag, roles or {})
    for name, value in fake.items():
        monkeypatch.setenv(name, value)
    p = plan.parse_plan(plan_txt or plan_text())
    git = gitops.Git(str(root / ".no-hooks"))
    launcher = agents.Launcher([sys.executable, str(FAKE)], str(root), str(repo), 30, 30)
    sessions = agents.Sessions(True, 128000, context_of=lambda cwd, sid: None)
    kwargs = {"clock": clock} if clock is not None else {}
    run = loop.Run(p, str(root), str(repo), knobs or loop.Knobs(), launcher, git,
                   sessions=sessions, **kwargs)
    return run, root, pathlib.Path(repo), pathlib.Path(fake["FAKE_SWARM_DIR"])


def _git(cwd, *args):
    p = subprocess.run(["git", "-C", str(cwd)] + [str(a) for a in args],
                       capture_output=True, encoding="utf-8", errors="replace")
    assert p.returncode == 0, "git %s: %s" % (" ".join(str(a) for a in args), p.stderr)
    return p.stdout.strip()


def _build_and_finish(run):
    result = run.build()
    manifest = finish.Manifest(str(run.root))
    outcome, ref, report = finish.finish(run, result, manifest)
    return result, outcome, ref, pathlib.Path(report)


# ------------------------------------------------------------------------- the pass
@nt_skip
def test_pass_publishes_ref_and_cleans(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_done_at(api_n=2, ui_n=1), "team-judge": _JUDGE_QUIET})
    head_before = _git(repo, "rev-parse", "HEAD")
    status_before = _git(repo, "status", "--porcelain")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready" and outcome == "pass"
    run_id = os.path.basename(str(root))
    assert ref == "refs/heads/qla-team/%s" % run_id
    assert _git(repo, "rev-parse", ref) == run.result_sha
    # the user's repository kept its HEAD, index and working tree
    assert _git(repo, "rev-parse", "HEAD") == head_before
    assert _git(repo, "status", "--porcelain") == status_before
    assert _git(repo, "diff", "--cached", "--name-only") == ""
    # the run's working layout is gone, the report and the parts' records stay
    assert not (root / "clones").exists()
    assert not (root / "scratch").exists()
    assert not (root / "tmp").exists()
    assert not (root / "scratch.base").exists()
    assert report.exists()
    assert (root / "state.json").exists()
    for pid in ("api", "ui"):
        assert (root / "parts" / pid).is_dir()
    assert (root / "parts" / "api" / "judge").is_dir()          # the judge turn's dir


@nt_skip
def test_judge_tests_separate_commit(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_done_at(api_n=3, ui_n=1), "team-judge": _JUDGE_CAND})
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready" and outcome == "pass" and ref
    active = judge.JudgeStore(str(root / "parts" / "api"), "api").active()
    assert any(cid == "api.j1" for cid, _path in active)
    names = _git(repo, "diff-tree", "-r", "--no-commit-id", "--name-only",
                 run.result_sha).splitlines()
    assert names and all(n.startswith("tests/judge/") for n in names)
    assert _git(repo, "rev-parse", "%s^" % run.result_sha) == run.code_sha
    assert run.code_sha != run.result_sha


# ------------------------------------------------------------------ integrate: repairs
@nt_skip
def test_integration_failure_maps_to_one_owner_and_repairs(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_REPAIR, "team-judge": _JUDGE_QUIET},
        plan_txt=plan_text(checklist=["- [ ] integration -- check: cmd python3 tools/allcheck.py"]),
        repo_files={"tools/allcheck.py": ALLCHECK_SRC})
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready" and outcome == "pass" and ref
    assert len(run.repairs) == 1
    rep = run.repairs[0]
    assert rep["part"] == "api" and rep["failing"] == ["all.1"] and rep["commit"]


@nt_skip
def test_unmappable_failure_stops(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET},
        plan_txt=plan_text(checklist=["- [ ] integration -- check: cmd python3 tools/both.py"]),
        repo_files={"tools/both.py": BOTH_SRC})
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready"
    assert outcome.startswith("integration failure maps to several parts")
    assert "api, ui" in outcome
    assert ref == ""
    assert (root / "clones" / "api").is_dir() and (root / "clones" / "ui").is_dir()


@nt_skip
def test_repair_cap_stop(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(repair_cap=1),
        plan_txt=plan_text(checklist=["- [ ] integration -- check: cmd python3 tools/api_only.py"]),
        repo_files={"tools/api_only.py": _traceback(["src/api/a.py"])})
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready" and outcome == "repair cap" and ref == ""
    assert len(run.repairs) == 1 and run.repairs[0]["part"] == "api"
    assert (root / "clones" / "api").is_dir()


@nt_skip
def test_merge_conflict_stops_loudly(tmp_path, monkeypatch):
    def raiser(*args, **kwargs):
        raise gitops.MergeConflict("api: src/x")
    monkeypatch.setattr(gitops, "merge_generation", raiser)
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET})
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready"
    assert outcome.startswith("merge conflict")
    assert "api: src/x" in outcome
    assert ref == ""
    assert (root / "clones" / "api").is_dir() and (root / "clones" / "ui").is_dir()


@nt_skip
def test_checks_modifying_source_fail_publish(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET},
        plan_txt=plan_text(checks={"api": "- [ ] gen -- check: cmd python3 tools/gen.py"}),
        repo_files={"tools/gen.py": GEN_SRC})
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready"
    assert outcome == "checks modified the source"
    assert ref == ""


@nt_skip
def test_failed_run_keeps_everything(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2))
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "round cap api" and outcome == "round cap api"
    assert ref == ""
    assert (root / "clones" / "api").is_dir() and (root / "clones" / "ui").is_dir()
    assert (root / "judge-cand" / "api-1").is_dir()            # the candidates stay too
    assert not (root / "scratch").exists()                     # integrate never ran
    text = report.read_text(encoding="utf-8")
    assert str(root / "clones" / "api") in text
    assert str(root / "clones" / "ui") in text


# -------------------------------------------------------------- owner mapping rules
@nt_skip
def test_map_owner_rules():
    p = plan.parse_plan(plan_text())
    assert finish.map_owner(p, "api.1", "anything") == {"api"}
    assert finish.map_owner(p, "ui.j2", "") == {"ui"}
    assert finish.map_owner(p, "all.1", 'File "src/api/a.py", line 3') == {"api"}
    scratch = "/tmp/some-run/scratch"
    out = 'File "%s/src/api/a.py", line 3, in <module>' % scratch
    assert finish.map_owner(p, "all.1", out, roots=(scratch, scratch)) == {"api"}
    assert finish.map_owner(p, "all.1", "no paths at all here") == set()
    assert finish.map_owner(p, "all.1", "/etc/passwd") == set()
    out = 'File "src/api/a.py", line 1\nFile "src/ui/b.py", line 2'
    assert finish.map_owner(p, "all.1", out) == {"api", "ui"}
    assert finish.map_owner(p, "zz.1", "src/api/a.py") == set()
    assert finish.map_owner(p, "all.x", "src/api/a.py") == set()
    assert finish.map_owner(p, "weird", "src/api/a.py") == set()
    # a directory token names its owner too; an absolute directory still maps nobody
    assert finish.map_owner(p, "all.1", "cannot open directory src/api/") == {"api"}
    assert finish.map_owner(p, "all.1", "missing /nope/src/api/ dir") == set()
    # https-like text: the part after the colon is absolute and ignored
    assert finish.map_owner(p, "all.1", "see https://x.example/src/api/a.py") == set()


# ---------------------------------------------------------------------- the manifest
@pytest.mark.skipif(os.name == "nt", reason="file symlinks are the point")
def test_manifest_refuses_outside_root(tmp_path):
    root = tmp_path / "team-manifest"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    victim = outside / "victim.txt"
    victim.write_text("keep me\n", encoding="utf-8")
    via_dotdot = tmp_path / "outside2"
    via_dotdot.mkdir()
    dot_file = via_dotdot / "x.txt"
    dot_file.write_text("keep me too\n", encoding="utf-8")
    link = root / "link"
    os.symlink(str(victim), str(link))

    manifest = finish.Manifest(str(root))
    manifest.add(str(victim), "file")
    manifest.add(str(root / ".." / "outside2" / "x.txt"), "file")
    manifest.add(str(link), "symlink")
    assert manifest.entries() == [(str(victim), "file"),
                                  (str(root / ".." / "outside2" / "x.txt"), "file"),
                                  (str(link), "symlink")]
    lines = (root / "manifest.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert json.loads(lines[0]) == {"path": str(victim), "kind": "file"}

    kept = root / "kept.txt"
    kept.write_text("stay\n", encoding="utf-8")
    manifest.add(str(kept), "file")
    assert manifest.entries()[-1] == (str(kept), "file")
    reloaded = finish.Manifest(str(root))                        # a resumed run reads back
    assert reloaded.entries() == manifest.entries()

    errors = manifest.cleanup(keep=(str(kept),))
    assert kept.exists() and kept.read_text(encoding="utf-8") == "stay\n"
    assert any(str(victim) in e for e in errors)
    assert any("outside2" in e for e in errors)
    assert victim.exists() and dot_file.exists()               # refused, left in place
    assert not link.exists()                                   # the link itself is gone
    assert victim.read_text(encoding="utf-8") == "keep me\n"   # its target survived
    again = manifest.cleanup()                                 # idempotent, no raise
    assert len(again) == len(errors)


# ------------------------------------------------------------------------ the report
@nt_skip
def test_report_has_stop_line_and_no_thinking(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_done_at(api_n=2, ui_n=1), "team-judge": _JUDGE_THINK})
    result = run.build()
    assert result == "ready"
    # every model-written text that enters the report is scrubbed: dropped outputs,
    # escalation diagnoses and request fields carry planted spans
    run.dropped.append({"part": "api", "check_id": "api.j9", "round": 9,
                        "output": "EVIDENCE <thinking>buried</thinking> tail"})
    run.escalations.append({"part": "ui", "check_id": "ui.1",
                            "diagnoses": ["<thinking>hidden</thinking> stalled"]})
    run.requests_log.append({"from_part": "api", "to_part": "ui",
                             "path": "src/ui/b.py", "change": "<thinking>asked</thinking>",
                             "why": "w", "disposition": "delivered to an open owner"})
    manifest = finish.Manifest(str(run.root))
    outcome, ref, report_path = finish.finish(run, result, manifest)
    assert outcome == "pass" and ref
    text = pathlib.Path(report_path).read_text(encoding="utf-8")
    head = text.splitlines()[:20]
    assert any(line.startswith("stop:") for line in head)
    assert any("stop: pass" in line for line in head)
    assert run.judge_runs and "<thinking>" in run.judge_runs[0]["diagnosis"]
    for word in ("secret", "dangling", "buried", "hidden", "asked"):
        assert word not in text
    assert "<thinking>" not in text
    assert "buried" in run.dropped[0]["output"]                 # the record itself is not rewritten


# the headings the report itself writes; nothing else in it may start with `#`
_REPORT_HEADINGS = ("# Team run", "## Result", "## Parts", "## Gap list",
                    "## Hand-overs", "## Judge",
                    "## Questions to Claude", "## Repairs", "## Tokens",
                    "## Fresh sessions", "## Cleanup errors")

_JUDGE_LINE = re.compile(r"^- api judge (\d+): ?(.*?) \(reply: parts/api/judge/"
                         r"(\d+)/reply\.md\)$")


@nt_skip
def test_report_judge_line_is_one_line(tmp_path, monkeypatch):
    # defect 2: the judge's whole reply (its own ## headings, its fenced blocks) must
    # never be pasted into the report -- one line per judge run, and its admission
    # lines below it
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_done_at(api_n=3, ui_n=1), "team-judge": _JUDGE_LONG})
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready" and outcome == "pass" and ref
    # the fixture is the hard case it means to be: over 2000 characters, ## headings,
    # a fenced code block
    diagnoses = [jr["diagnosis"] for jr in run.judge_runs if jr["part"] == "api"]
    assert diagnoses and all(len(d) > 2000 for d in diagnoses)
    assert "## Diagnosis" in diagnoses[0] and "```" in diagnoses[0]
    lines = report.read_text(encoding="utf-8").splitlines()
    judge_lines = [line for line in lines if line.startswith("- api judge ")]
    assert len(judge_lines) == len(diagnoses)            # ONE line per judge run
    for line in judge_lines:
        m = _JUDGE_LINE.match(line)
        assert m, line
        assert m.group(1) == m.group(3)                  # the pointer names this turn
        summary = m.group(2)
        assert len(summary) <= 300 and summary.endswith("...")
        # the heading markers and the fences are gone; the words they carried are not
        assert not summary.startswith("#")
        assert "##" not in summary and "```" not in summary
        assert "Diagnosis" in summary and "done.txt never lands" in summary
        pointed = root / "parts" / "api" / "judge" / m.group(1) / "reply.md"
        assert pointed.is_file() and "CANDIDATES:" in pointed.read_text(encoding="utf-8")
    # the admission lines of the turn that admitted one stay as they were
    assert any(line.startswith("  - admission api.j1:") for line in lines)
    # no line of the report but its own section headings starts with `#`
    for line in lines:
        if line.startswith("#"):
            assert any(line == h or line.startswith(h + " ") for h in _REPORT_HEADINGS),\
                line


def test_edge_judge_summary_and_one_line():
    # the shapes the one-line rule has to hold for, without a run in front of them
    assert finish.one_line("") == "" and finish.judge_summary("") == ""
    assert finish.one_line(None) == "" and finish.judge_summary(None) == ""
    assert finish.one_line("a\r\nb\tc   d") == "a b c d"
    assert finish.one_line("#Title\n    ## Sub head\n\ntext") == "Title Sub head text"
    assert finish.one_line("```python\ncode\n```") == "code"        # fence lines go
    # CRLF input: the fence lines go with their \r, and the code between them stays
    assert finish.one_line("```py\r\ncode here\r\n```\r\n") == "code here"
    # one unbroken 100 KB token: collapsed, then cut, with no backtracking to mind
    assert finish.judge_summary("#" + "u" * 100000) == "u" * 297 + "..."
    assert finish.one_line("keep <thinking>secret</thinking> text") == "keep text"
    assert finish.one_line("<thinking>all of it\nto the end") == ""  # a dangling span
    assert finish.judge_summary("x" * 300) == "x" * 300     # exactly the cap: not cut
    assert finish.judge_summary("y" * 301) == "y" * 297 + "..."    # cut, 300 in all
    long_headed = "## Diagnosis\n```py\n" + "z" * 500 + "\n```\n<thinking>secret</thinking>"
    summary = finish.judge_summary(long_headed)
    assert len(summary) == 300 and summary.endswith("...")
    assert not summary.startswith("#")
    assert "secret" not in summary and "```" not in summary


def _fake_run(root, judge_runs):
    """A run stand-in carrying exactly what _report_lines reads."""
    return SimpleNamespace(
        root=str(root),
        plan=SimpleNamespace(parts=[SimpleNamespace(id="api")], checklist=[]),
        parts={"api": SimpleNamespace(round=1, ready=True, stopped="",
                                      failing=frozenset(),
                                      clone=str(root / "clones" / "api"), commit="")},
        requests_log=[], dropped=[], escalations=[], judge_runs=judge_runs,
        handovers=[], relay=None, repairs=[], tokens=0, cache_read=0,
        knobs=loop.Knobs(), fresh_starts=[], result_sha="", code_sha="")


def test_edge_report_judge_section_shape(tmp_path):
    # the whole ## Judge section rendered without a subprocess in front of it: one line
    # per judge turn, the admission line VERBATIM as the gate wrote it (scrubbed, never
    # collapsed), and a plain pointer for a turn whose diagnosis was only markdown
    root = tmp_path / "team-edge"
    (root / "parts" / "api").mkdir(parents=True)
    why = "1 failing testcase(s): it fails before the work"
    runs = [{"part": "api", "n": 1,
             "diagnosis": "## Diagnosis\n```\nassert done.txt\n```\n",
             "admissions": [judge.Admission("api.j1", "tests/judge/api/test_a.py",
                                            True, why, False)]},
            {"part": "api", "n": 2, "diagnosis": "", "admissions": []}]
    lines = finish._report_lines(_fake_run(root, runs), "pass",
                                 "refs/heads/qla-team/team-edge", [])
    at = lines.index("## Judge")
    assert lines[at + 1] == ""                            # a blank after each heading
    assert lines[at + 2] == ("- api judge 1: Diagnosis assert done.txt "
                             "(reply: parts/api/judge/1/reply.md)")
    assert lines[at + 3] == "  - admission api.j1: " + why     # as it was, word for word
    assert lines[at + 4] == "- api judge 2: (reply: parts/api/judge/2/reply.md)"
    assert lines[at + 5] == ""                            # the next heading follows
    # a pass stays readable: cli._report_says_pass matches the line exactly
    assert "stop: pass" in lines
    assert cli._report_says_pass(str(root)) is False      # nothing written yet
    path = finish.write_report(_fake_run(root, runs), outcome="pass",
                               ref="refs/heads/x", errors=[])
    assert os.path.basename(path) == "report.md"
    assert cli._report_says_pass(str(root)) is True
    for line in lines:                                    # the report-wide rule
        if line.startswith("#"):
            assert any(line == h or line.startswith(h + " ")
                       for h in _REPORT_HEADINGS), line


def test_report_handover_section(tmp_path):
    # one line per hand-over entry under its own heading, right after the gap list;
    # the section reads `none` when the run never handed a file over
    root = tmp_path / "team-ho"
    (root / "parts" / "api").mkdir(parents=True)
    fr = _fake_run(root, [])
    fr.handovers = [{"owner": "a", "to": "b", "round": 2, "paths": ["src/a/a.py"]}]
    lines = finish._report_lines(fr, "pass", "refs/heads/x", [])
    ho = lines.index("## Hand-overs")
    assert lines.index("## Gap list") < ho                      # right after the gaps
    assert ho < lines.index("## Judge")                         # before the judge
    assert lines[ho + 1] == ""                                  # blank after heading
    assert lines[ho + 2] == "- a -> b (owner round 2): 1 files"
    lines = finish._report_lines(_fake_run(root, []), "pass", "refs/heads/x", [])
    ho = lines.index("## Hand-overs")
    assert lines[ho + 1] == "" and lines[ho + 2] == "none"


def test_edge_report_survives_an_unencodable_diagnosis(tmp_path):
    # the same bytes that make git name a file oddly reach the report through a judge's
    # --json record: report.md is written as strict UTF-8, and it is the run's only
    # account of itself -- an unencodable character must cost a replacement glyph, not
    # the whole report (a raise here loses the file and exits 8)
    root = tmp_path / "team-sur"
    (root / "parts" / "api").mkdir(parents=True)
    runs = [{"part": "api", "n": 1,
             "diagnosis": "## cause: a bad name \udcff here\n" + "d" * 400,
             "admissions": []}]
    path = finish.write_report(_fake_run(root, runs), outcome="pass",
                               ref="refs/heads/x", errors=[])
    text = pathlib.Path(path).read_text(encoding="utf-8")
    text.encode("utf-8")                                 # nothing unencodable left
    assert "\udcff" not in text
    assert "a bad name" in text and "stop: pass" in text
    assert cli._report_says_pass(str(root)) is True


@nt_skip
def test_pass_removes_judge_cand(tmp_path, monkeypatch):
    # the candidate dir is spent work: the pass takes it away with the clones
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_done_at(api_n=2, ui_n=1), "team-judge": _JUDGE_QUIET})
    result = run.build()
    assert result == "ready"
    cand = root / "judge-cand"
    assert (cand / "api-1").is_dir()                     # written outside parts/
    assert not (root / "parts" / "api" / "judge" / "1" / "cand").exists()
    manifest = finish.Manifest(str(run.root))
    outcome, ref, report = finish.finish(run, result, manifest)
    assert outcome == "pass" and ref
    assert not cand.exists()
    assert (root / "parts" / "api").is_dir()             # the records stay, as before


@nt_skip
def test_cleanup_error_after_publish_keeps_pass(tmp_path, monkeypatch):
    real_rmtree = shutil.rmtree

    def fake_rmtree(path, *args, **kwargs):
        if str(path).rstrip("/").endswith("scratch"):
            raise OSError("no")
        return real_rmtree(path, *args, **kwargs)

    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_done_at(api_n=2, ui_n=1), "team-judge": _JUDGE_QUIET})
    result = run.build()
    monkeypatch.setattr(shutil, "rmtree", fake_rmtree)         # only for the cleanup
    manifest = finish.Manifest(str(run.root))
    outcome, ref, report_path = finish.finish(run, result, manifest)
    assert result == "ready" and outcome == "pass" and ref      # the pass stands
    assert (root / "scratch").exists()                          # the removal did fail
    text = pathlib.Path(report_path).read_text(encoding="utf-8")
    section = text.split("## Cleanup errors", 1)[1]
    assert "scratch" in section and "no" in section
    assert not (root / "clones").exists()                       # the rest was removed


# ------------------------------------------------------------------ edge paths
ALWAYS_CHECK = '- [ ] always ok -- check: cmd python3 -c "pass"'


@nt_skip
def test_all_parts_empty_commits_still_passes(tmp_path, monkeypatch):
    # no coder writes anything: both commits are empty and the merge is the base
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={},
        plan_txt=plan_text(checks={"api": ALWAYS_CHECK, "ui": ALWAYS_CHECK}),
        tag="e")
    base = _git(repo, "rev-parse", "HEAD")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready" and outcome == "pass" and ref
    assert run.code_sha == run.result_sha == base
    assert _git(repo, "rev-parse", ref) == base
    assert not (root / "clones").exists() and not (root / "scratch").exists()
    assert not (root / "tmp").exists() and report.exists()


@nt_skip
def test_interrupted_integration_marks_kept_clones(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET},
        plan_txt=plan_text(checklist=["- [ ] integration -- check: cmd python3 tools/api_only.py"]),
        repo_files={"tools/api_only.py": _traceback(["src/api/a.py"])})
    result = run.build()
    assert result == "ready"
    run.stop_reason = "interrupted"                              # as by run.interrupt
    manifest = finish.Manifest(str(run.root))
    outcome, ref, report_path = finish.finish(run, result, manifest)
    assert outcome == "interrupted" and ref == ""
    assert (root / "clones" / "api").is_dir()                    # kept for the human
    text = pathlib.Path(report_path).read_text(encoding="utf-8")
    assert "stop: interrupted" in text
    assert "unverified" in text and str(root / "clones" / "api") in text


@nt_skip
def test_setup_failed_in_scratch_stops(tmp_path, monkeypatch):
    # a setup that succeeds in the part clones but fails in the scratch clone:
    # integrate's own setup step must say so and keep everything
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET},
        plan_txt=plan_text(setup='python3 -c "import os,sys; '
                                 "sys.exit(0 if os.path.basename(os.getcwd()) "
                                 "!= 'scratch' else 3)\""))
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready"
    assert outcome == "setup failed scratch" and ref == ""
    assert (root / "clones" / "api").is_dir()


@nt_skip
def test_budget_stop_in_integrate(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(budget_tokens=1),
        plan_txt=plan_text(checklist=["- [ ] integration -- check: cmd python3 tools/api_only.py"]),
        repo_files={"tools/api_only.py": _traceback(["src/api/a.py"])})
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready"                       # the loop never dispatched again
    assert outcome == "budget" and ref == ""       # integrate stops on the budget
    assert not getattr(run, "repairs", [])         # before any repair was tried


@nt_skip
def test_no_owner_failure_stops(tmp_path, monkeypatch):
    nobody = ('import sys\n'
              'sys.stdout.write(\'cannot read tools/nobody.py: File "tools/nobody.py"'
              ', line 1\\n\')\n'
              'sys.exit(1)\n')
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET},
        plan_txt=plan_text(checklist=["- [ ] integration -- check: cmd python3 tools/nobody.py"]),
        repo_files={"tools/nobody.py": nobody})
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready"
    assert outcome == "integration failure maps to no part: all.1"
    assert ref == ""
    assert (root / "clones" / "api").is_dir()


class _Clock:
    """Advances a big step per reading: the run is past its wall time on the second
    generation, where the failing set has not shrunk against the first."""

    def __init__(self):
        self.t = 0.0

    def __call__(self):
        value = self.t
        self.t += 1000.0
        return value


@nt_skip
def test_wall_time_stop_after_first_repair(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(wall_time=1),
        plan_txt=plan_text(checklist=["- [ ] integration -- check: cmd python3 tools/api_only.py"]),
        repo_files={"tools/api_only.py": _traceback(["src/api/a.py"])},
        clock=_Clock())
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready"
    assert outcome == "wall time" and ref == ""
    assert len(run.repairs) == 1                   # the first repair ran; the stop is k=2


@nt_skip
def test_setup_failed_run_keeps_and_reports(tmp_path, monkeypatch):
    # the root path carries a space: every kept-path (clone, report, manifest)
    # must survive it -- this outcome publishes nothing, so no ref name is built
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, roles={},
        plan_txt=plan_text(setup='python3 -c "import sys; sys.exit(3)"'),
        tag="a run")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "setup failed api" and outcome == "setup failed api"
    assert ref == ""
    assert (root / "clones" / "api").is_dir()                    # never deleted
    text = report.read_text(encoding="utf-8")
    assert "api: not built" not in text                          # api was cloned
    assert "ui: not built" in text                               # ui never was
