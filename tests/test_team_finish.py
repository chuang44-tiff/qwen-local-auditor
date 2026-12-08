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
from team_fixtures import fake_env, odd_names_supported, tiny_repo_with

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

_CODER_STALL = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    _calls(d, "coder-calls-" + pid)
    return 0, "stalled on " + pid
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


def _ref_sha(repo, ref):
    """What the repository's ref reads as, or "" when it does not exist."""
    p = subprocess.run(["git", "-C", str(repo), "rev-parse", "--verify", "-q", ref],
                       capture_output=True, encoding="utf-8", errors="replace")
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
    assert (root / "scratch").is_dir()      # the partial result merged into it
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
                    "## Hand-overs", "## Judge", "## Roles",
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


# ------------------------------------------------------------------ partial results
# a stop that published no verified ref keeps its work: the merged code, one empty
# marker commit naming the failing checks, under <run id>-partial -- while the
# outcome, the stop line and the exit code stay exactly the stop's own.
@nt_skip
def test_build_stop_publishes_partial_ref(tmp_path, monkeypatch):
    # one part's round cap stops the run: integrate never ran, so finish builds the
    # scratch merge itself -- the ready part's work AND the stopped part's work
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2), tag="p-cap")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "round cap api" and outcome == "round cap api" and ref == ""
    assert cli.exit_code(outcome) == 11                    # the stop's own exit
    run_id = os.path.basename(str(root))
    assert run.partial_ref == "refs/heads/qla-team/%s-partial" % run_id, \
        run.partial_note
    assert run.partial_failing == ["api.1"]                # the stopped part's check
    assert _ref_sha(repo, "refs/heads/qla-team/%s" % run_id) == ""   # no verified ref
    assert _git(repo, "rev-parse", run.partial_ref) == run.partial_sha
    # the merged tree carries both parts' work
    names = _git(repo, "ls-tree", "-r", "--name-only", run.partial_sha).splitlines()
    assert "src/api/log.txt" in names and "src/ui/done.txt" in names
    # the marker is an EMPTY commit naming the failing checks
    assert _git(repo, "rev-parse", "%s^{tree}" % run.partial_sha) == \
        _git(repo, "rev-parse", "%s^1^{tree}" % run.partial_sha)
    assert _git(repo, "log", "-1", "--format=%B", run.partial_sha) == \
        "team: partial result (unverified)\n\nfailing: api.1"


@nt_skip
def test_partial_under_spaced_paths(tmp_path, monkeypatch):
    # the run root and the repository moved onto paths with spaces before finish:
    # every partial step (scratch clone, merge fetches, marker commit, publish) must
    # cope. The run id itself stays space-free, as the CLI's UTC stamp guarantees
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2), tag="p-sp")
    spaced = tmp_path / "with space"
    spaced.mkdir()
    new_repo = spaced / "repo"
    os.rename(str(repo), str(new_repo))
    run.repo = str(new_repo)        # before build: the shared clones read objects from it
    assert run.build() == "round cap api"
    new_root = spaced / root.name
    os.rename(str(root), str(new_root))
    run.root = str(new_root)
    run.git.hooks_dir = str(new_root / ".no-hooks")
    for st in run.parts.values():
        st.clone = os.path.join(str(new_root), "clones", st.id)
    manifest = finish.Manifest(str(run.root))
    outcome, ref, report_path = finish.finish(run, "round cap api", manifest)
    assert outcome == "round cap api" and ref == "", run.partial_note
    run_id = root.name
    assert run.partial_ref == "refs/heads/qla-team/%s-partial" % run_id
    assert run.partial_failing == ["api.1"]
    assert _git(new_repo, "rev-parse", run.partial_ref) == run.partial_sha
    assert _git(new_repo, "log", "-1", "--format=%B", run.partial_sha) == \
        "team: partial result (unverified)\n\nfailing: api.1"


@nt_skip
def test_partial_bad_run_id_degrades_to_note(tmp_path, monkeypatch):
    # a run id git cannot name a ref with (a space, which the CLI's UTC stamp can
    # never produce): the GitError is caught as a report line, the outcome, the ref
    # and the exit code stay the stop's own, and no ref appears
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2), tag="p cap")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "round cap api" and outcome == "round cap api" and ref == ""
    assert cli.exit_code(outcome) == 11
    assert run.partial_ref == "" and run.partial_sha == ""
    assert "invalid refspec" in run.partial_note          # the caught GitError
    text = report.read_text(encoding="utf-8")
    assert "no result branch" in text
    assert "partial result: none (git fetch" in text and "invalid refspec" in text


@nt_skip
def test_no_partial_for_excluded_outcomes(tmp_path, monkeypatch):
    # interrupted, merge-conflict and setup-failed runs publish nothing at all:
    # neither ref kind, and the report stays as plain as it was
    def _nothing_published(root, repo, report):
        run_id = os.path.basename(str(root))
        assert _ref_sha(repo, "refs/heads/qla-team/%s" % run_id) == ""
        assert _ref_sha(repo, "refs/heads/qla-team/%s-partial" % run_id) == ""
        text = report.read_text(encoding="utf-8")
        assert "no result branch" in text
        assert "- partial ref:" not in text and "partial result: none" not in text

    run, root, repo, _fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET},
        plan_txt=plan_text(checklist=["- [ ] integration -- check: cmd python3 tools/api_only.py"]),
        repo_files={"tools/api_only.py": _traceback(["src/api/a.py"])}, tag="p-int")
    assert run.build() == "ready"
    run.stop_reason = "interrupted"
    manifest = finish.Manifest(str(run.root))
    outcome, ref, report_path = finish.finish(run, "ready", manifest)
    assert outcome == "interrupted" and ref == "" and run.partial_ref == ""
    _nothing_published(root, repo, pathlib.Path(report_path))

    def raiser(*args, **kwargs):
        raise gitops.MergeConflict("api: src/x")
    monkeypatch.setattr(gitops, "merge_generation", raiser)
    run, root, repo, _fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET}, tag="p-mc")
    result, outcome, ref, report = _build_and_finish(run)
    assert outcome.startswith("merge conflict") and ref == "" and run.partial_ref == ""
    _nothing_published(root, repo, report)

    run, root, repo, _fake = _make(
        tmp_path, monkeypatch, roles={},
        plan_txt=plan_text(setup='python3 -c "import sys; sys.exit(3)"'), tag="p-sf")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "setup failed api" and outcome == "setup failed api"
    assert ref == "" and run.partial_ref == ""
    _nothing_published(root, repo, report)


@nt_skip
def test_partial_merge_conflict_reports_none(tmp_path, monkeypatch):
    # the build stop's OWN merge (integrate never ran) conflicts: no partial, and the
    # report names the conflict while the outcome stays the build stop's
    def raiser(*args, **kwargs):
        raise gitops.MergeConflict("part 'api' does not merge cleanly: src/x.py")
    monkeypatch.setattr(gitops, "merge_generation", raiser)
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2), tag="p-pmc")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "round cap api" and outcome == "round cap api" and ref == ""
    assert run.partial_ref == "" and run.partial_sha == ""
    run_id = os.path.basename(str(root))
    assert _ref_sha(repo, "refs/heads/qla-team/%s-partial" % run_id) == ""
    text = report.read_text(encoding="utf-8")
    assert "no result branch" in text
    # the note carries integrate()'s outcome wording: the "merge conflict: " prefix
    # and the exception's text, so the report reads like the stop it mirrors
    assert run.partial_note == \
        "merge conflict: part 'api' does not merge cleanly: src/x.py"
    assert ("partial result: none (merge conflict: part 'api' does not merge "
            "cleanly: src/x.py)") in text


@nt_skip
def test_partial_build_stop_runs_setup(tmp_path, monkeypatch):
    # a build stop's scratch merge is set up the way integrate() would have set it
    # up: the plan's setup runs IN the scratch clone, after the merge and before the
    # partial's one full check set (the setup records its cwd into a file the check
    # set must already see; its quoted argument carries a space, so the command is
    # tokenized the way testrun.split_command does it), and a setup that succeeds
    # leaves the partial published as usual -- the record stays untracked, the
    # marker EMPTY on the merged code
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2), tag="p-setup",
        plan_txt=plan_text(setup='python3 -c "import os, pathlib; '
                                 "pathlib.Path('setup ran.txt').write_text("
                                 "os.getcwd())\""))
    seen = []
    real = finish.full_checks

    def spy(run, wt):
        marker = os.path.join(str(wt), "setup ran.txt")
        seen.append((str(wt), os.path.exists(marker),
                     open(marker, encoding="utf-8").read()
                     if os.path.exists(marker) else ""))
        return real(run, wt)

    monkeypatch.setattr(finish, "full_checks", spy)
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "round cap api" and outcome == "round cap api" and ref == ""
    at = [s for s in seen if os.path.basename(s[0]) == "scratch"]
    assert at, seen                                       # the checks ran in scratch
    _wt, ran, cwd_text = at[0]
    assert ran, "the plan setup did not run before the checks"
    assert os.path.basename(cwd_text) == "scratch"        # ... inside the scratch clone
    assert os.path.realpath(cwd_text) == os.path.realpath(str(root / "scratch"))
    assert run.partial_ref and run.partial_note == "", run.partial_note
    assert run.partial_failing == ["api.1"]
    names = _git(repo, "ls-tree", "-r", "--name-only", run.partial_sha).splitlines()
    assert "setup ran.txt" not in names                   # the marker stayed empty


@nt_skip
def test_partial_setup_failure_reports_none(tmp_path, monkeypatch):
    # the build stop's own scratch setup fails (the same command succeeds in the part
    # clones during build, keyed on the cwd's name): no partial ref at all, the note
    # and the report say "setup failed scratch", and the outcome, the ref and the
    # exit code stay the stop's own
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2), tag="p-setupfail",
        plan_txt=plan_text(setup='python3 -c "import os,sys; '
                                 "sys.exit(0 if os.path.basename(os.getcwd()) "
                                 "!= 'scratch' else 3)\""))
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "round cap api" and outcome == "round cap api" and ref == ""
    assert cli.exit_code(outcome) == 11
    assert run.partial_ref == "" and run.partial_sha == ""
    assert run.partial_failing == []
    assert run.partial_note == "setup failed scratch"
    run_id = os.path.basename(str(root))
    assert _ref_sha(repo, "refs/heads/qla-team/%s-partial" % run_id) == ""
    assert (root / "scratch").is_dir()          # the clone was built, then abandoned
    text = report.read_text(encoding="utf-8")
    assert "no result branch" in text
    assert "partial result: none (setup failed scratch)" in text


@nt_skip
def test_roles_partial_with_failing_scratch_setup_publishes_setup(tmp_path, monkeypatch):
    # roles mode: the scratch Setup fails (it works in the part clones): the stacked
    # code is still published as the -partial, failing ["setup"], checks not run
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(roles=True, max_rounds=2, audit_cap=0), tag="p-rsetupfail",
        plan_txt=plan_text(setup='python3 -c "import os,sys; '
                                 "sys.exit(0 if os.path.basename(os.getcwd()) "
                                 "!= 'scratch' else 3)\""))
    ran = []
    real = finish.full_checks
    monkeypatch.setattr(finish, "full_checks",
                        lambda r, s: (ran.append(1), real(r, s))[1])
    result, outcome, ref, report = _build_and_finish(run)
    assert outcome.startswith(("round cap", "no progress", "parts stopped")) and ref == ""
    assert run.partial_note == "", run.partial_note
    assert run.partial_ref and run.partial_failing == ["setup"]
    assert ran == []
    run_id = os.path.basename(str(root))
    assert _ref_sha(repo, "refs/heads/qla-team/%s-partial" % run_id)


@nt_skip
def test_roles_part_error_ends_run_as_error_with_partial(tmp_path, monkeypatch):
    # R1: one part dies on an error, the other finishes green: the run's outcome is
    # "error api" (exit 8) -- and the finished part's work is still kept as -partial
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_done_at(api_n=1, ui_n=1), "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(roles=True, audit_cap=0), tag="p-roleserr")
    real = run.coder_turn

    def turn(pid, *a, **k):
        if pid == "api":
            raise RuntimeError("boom")
        return real(pid, *a, **k)
    run.coder_turn = turn
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "error api" and outcome == "error api" and ref == ""
    assert cli.exit_code(outcome) == 8
    assert run.parts["ui"].ready and run.parts["api"].stopped == "error api"
    assert run.partial_ref, run.partial_note
    run_id = os.path.basename(str(root))
    assert _ref_sha(repo, "refs/heads/qla-team/%s-partial" % run_id)


@nt_skip
def test_partial_setup_cannot_dirty_the_marker(tmp_path, monkeypatch):
    # the scratch setup is the one step that runs with no reset between it and the
    # checks: one that clobbers a tracked file, stages everything and even commits
    # on top of the merged head must still leave the published partial the merged
    # code with an EMPTY marker -- the saved `merged` sha and the reset around the
    # marker commit are the whole defense. Keyed on the cwd's name so the part
    # clones' build-time run (loop.Run.build) stays a no-op: what dirties a clone
    # rides its part commit into the merge legitimately, and is not this probe
    setup = ('python3 -c "import os, pathlib, subprocess; '
             "me = os.path.basename(os.getcwd()) == 'scratch'; "
             "me and (pathlib.Path('src/api/a.py').write_text('clobbered'), "
             "pathlib.Path('setup_dirty.txt').write_text('x'), "
             "subprocess.run(['git','add','-A'],check=False), "
             "subprocess.run(['git','-c','user.email=t@example.com','-c',"
             "'user.name=t','commit','-q','--no-verify','-m','setup-dirty'],"
             'check=False))\"')
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2), tag="p-setdirty",
        plan_txt=plan_text(setup=setup))
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "round cap api" and outcome == "round cap api" and ref == ""
    assert run.partial_ref and run.partial_note == "", run.partial_note
    assert run.partial_failing == ["api.1"]
    # the marker sits on the saved merged head, not on setup's commit
    assert _git(repo, "rev-parse", "%s^{tree}" % run.partial_sha) == \
        _git(repo, "rev-parse", "%s^1^{tree}" % run.partial_sha)
    names = _git(repo, "ls-tree", "-r", "--name-only", run.partial_sha).splitlines()
    assert "setup_dirty.txt" not in names
    assert _git(repo, "show", "%s:src/api/a.py" % run.partial_sha) == "ALPHA = 1"


# a setup that counts its executions in the fake-agent dir (outside every clone,
# scratch and verified tree, so no git step can touch the record)
_COUNTER_SETUP = ('python3 -c "import os, pathlib; '
                  "d = pathlib.Path(os.environ['FAKE_SWARM_DIR']); "
                  "f = d / 'setup-count'; "
                  "f.write_text(str((int(f.read_text()) if f.exists() else 0) + 1))\"")


@nt_skip
def test_partial_integrate_kind_runs_no_setup(tmp_path, monkeypatch):
    # the plan setup already ran where it belongs -- per part clone in build() and
    # once in scratch in integrate() -- so an integrate-kind partial must not fire it
    # a fourth time: the kind guard is what keeps the already-set-up tree alone
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(repair_cap=1), tag="p-setupcount",
        plan_txt=plan_text(setup=_COUNTER_SETUP,
                           checklist=["- [ ] integration -- check: "
                                      "cmd python3 tools/api_only.py"]),
        repo_files={"tools/api_only.py": _traceback(["src/api/a.py"])})
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready" and outcome == "repair cap" and ref == ""
    assert len(run.repairs) == 1
    assert int((fake / "setup-count").read_text()) == 3   # api, ui, scratch: no fourth
    assert run.partial_ref.endswith("-partial") and run.partial_note == ""
    assert run.partial_failing == ["all.1"]


@nt_skip
def test_unmapped_integration_failure_publishes_partial(tmp_path, monkeypatch):
    nobody = ('import sys\n'
              'sys.stdout.write(\'cannot read tools/nobody.py: File "tools/nobody.py"'
              ', line 1\\n\')\n'
              'sys.exit(1)\n')
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET},
        plan_txt=plan_text(checklist=["- [ ] integration -- check: cmd python3 tools/nobody.py"]),
        repo_files={"tools/nobody.py": nobody}, tag="p-map")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready"
    assert outcome == "integration failure maps to no part: all.1"
    assert ref == ""
    # the scratch merged HEAD plus the empty marker, under <run id>-partial; the
    # verified ref never appears
    run_id = os.path.basename(str(root))
    assert run.partial_ref == "refs/heads/qla-team/%s-partial" % run_id
    assert run.partial_failing == ["all.1"]
    assert _ref_sha(repo, "refs/heads/qla-team/%s" % run_id) == ""
    assert _git(repo, "rev-parse", run.partial_ref) == run.partial_sha
    assert _git(repo, "rev-parse", "%s^{tree}" % run.partial_sha) == \
        _git(repo, "rev-parse", "%s^1^{tree}" % run.partial_sha)   # the marker is empty
    assert _git(repo, "log", "-1", "--format=%B", run.partial_sha) == \
        "team: partial result (unverified)\n\nfailing: all.1"
    names = _git(repo, "ls-tree", "-r", "--name-only", run.partial_sha).splitlines()
    assert "src/api/done.txt" in names and "src/ui/done.txt" in names


@nt_skip
def test_several_owner_failure_publishes_partial(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET},
        plan_txt=plan_text(checklist=["- [ ] integration -- check: cmd python3 tools/both.py"]),
        repo_files={"tools/both.py": BOTH_SRC}, tag="p-sev")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready"
    assert outcome.startswith("integration failure maps to several parts")
    assert "api, ui" in outcome
    assert ref == ""
    # the merged code is kept on the -partial ref even though no owner was named
    run_id = os.path.basename(str(root))
    assert run.partial_ref == "refs/heads/qla-team/%s-partial" % run_id
    assert run.partial_failing == ["all.1"]
    assert _ref_sha(repo, "refs/heads/qla-team/%s" % run_id) == ""
    assert _git(repo, "rev-parse", run.partial_ref) == run.partial_sha
    assert cli.exit_code(outcome) == 15


def test_partial_kind_table():
    # the eligibility rule without a run in front of it, including the two stop
    # texts ("budget", "wall time") that build and integrate can each produce
    k = finish._partial_kind
    assert k("round cap api", "round cap api") == "build"
    assert k("no progress ui", "no progress ui") == "build"
    assert k("budget", "budget") == "build"
    assert k("wall time", "wall time") == "build"
    assert k("ready", "budget") == "integrate"
    assert k("ready", "wall time") == "integrate"
    assert k("ready", "repair cap") == "integrate"
    assert k("ready", "integration failure maps to no part: all.1") == "integrate"
    assert k("ready", "integration failure maps to several parts: api, ui") == "integrate"
    assert k("ready", "final verify failed: api.1") == "integrate"
    assert k("ready", "pass") is None
    for out in ("interrupted", "error api", "error: the coder job raised",
                "merge conflict: part 'api' does not merge cleanly: src/x",
                "setup failed api", "setup failed scratch",
                "checks modified the source"):
        assert k(out, out) is None, out          # excluded from either phase
        assert k("ready", out) is None, out


def test_partial_message_lines():
    # one line per failing id (sorted by the caller), or the none form
    assert finish._partial_message(["api.1", "all.2"]) == (
        "team: partial result (unverified)\n\nfailing: api.1\nfailing: all.2")
    assert finish._partial_message([]) == \
        "team: partial result (unverified)\n\nfailing: none"


@nt_skip
def test_no_partial_without_commits(tmp_path, monkeypatch):
    # every part committed nothing: there is no merged code to keep, and the report
    # says no more than "no result branch" (a run with no commits is an exclusion).
    # api stalls with the same failing check and an unchanged tree (the no-progress
    # stop); ui passes on an always-green check without ever writing, so neither
    # part has a commit to merge
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_STALL, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2),
        plan_txt=plan_text(checks={"ui": ALWAYS_CHECK}), tag="p-empty")
    result, outcome, ref, report = _build_and_finish(run)
    assert outcome == "no progress api" and ref == ""
    assert run.partial_ref == "" and run.partial_failing == []
    run_id = os.path.basename(str(root))
    assert _ref_sha(repo, "refs/heads/qla-team/%s-partial" % run_id) == ""
    text = report.read_text(encoding="utf-8")
    assert "no result branch" in text and "partial result: none" not in text
    assert not (root / "scratch").exists()      # the partial never built a merge


@nt_skip
def test_partial_marker_ignores_check_staging(tmp_path, monkeypatch):
    # a cmd check that dirties scratch's working tree AND stages files into its
    # index during the partial's one full_checks must not leak its tree into the
    # published commit: git commit --allow-empty commits the INDEX, so without the
    # reset around the marker the published partial would not be the merged code
    stager = ('import pathlib, subprocess\n'
              'pathlib.Path("untracked_by_check.txt").write_text("leak\\n")\n'
              'pathlib.Path("src/api/a.py").write_text("clobbered\\n")\n'
              "subprocess.run(['git', 'add', '-A'], check=False)\n")
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2),
        plan_txt=plan_text(checklist=[
            "- [ ] stager -- check: cmd python3 tools/stager.py"]),
        repo_files={"tools/stager.py": stager}, tag="p-stage")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "round cap api" and outcome == "round cap api" and ref == ""
    run_id = os.path.basename(str(root))
    assert run.partial_ref == "refs/heads/qla-team/%s-partial" % run_id
    assert run.partial_failing == ["api.1"]        # the stager itself passed
    assert _git(repo, "rev-parse", "%s^{tree}" % run.partial_sha) == \
        _git(repo, "rev-parse", "%s^1^{tree}" % run.partial_sha)   # still EMPTY
    names = _git(repo, "ls-tree", "-r", "--name-only",
                 run.partial_sha).splitlines()
    assert "untracked_by_check.txt" not in names
    assert _git(repo, "show", "%s:src/api/a.py" % run.partial_sha) == "ALPHA = 1"


# a checklist item that alternates on every full_checks call (the counter lives in
# the fake-agent dir, OUTSIDE the verified tree, so no check modifies the tree):
# odd calls fail naming src/api/a.py, even calls pass
_PARITY_SRC = (
    "import os, pathlib, sys\n"
    'd = pathlib.Path(os.environ["FAKE_SWARM_DIR"])\n'
    'f = d / "parity"\n'
    "n = (int(f.read_text()) if f.exists() else 0) + 1\n"
    "f.write_text(str(n))\n"
    'sys.stdout.write(\'  File "src/api/a.py", line 3, in <module>\\nNameError\\n\')\n'
    "sys.exit(0 if n % 2 == 0 else 1)\n")


@nt_skip
def test_final_verify_failure_publishes_partial(tmp_path, monkeypatch):
    # integrate is green on its even-numbered check run; publish_result's one final
    # run hits the odd one and refuses the publish; the partial is then the merged
    # code -- NOT the judge-tests commit publish_result put on top -- plus the marker
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_done_at(api_n=3, ui_n=1), "team-judge": _JUDGE_CAND},
        plan_txt=plan_text(checklist=["- [ ] parity -- check: cmd python3 tools/parity.py"]),
        repo_files={"tools/parity.py": _PARITY_SRC}, tag="p-fv")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready"
    assert outcome.startswith("final verify failed") and ref == ""
    assert cli.exit_code(outcome) == 15
    active = judge.JudgeStore(str(root / "parts" / "api"), "api").active()
    assert any(cid == "api.j1" for cid, _path in active)     # a judge test was admitted
    run_id = os.path.basename(str(root))
    assert run.partial_ref == "refs/heads/qla-team/%s-partial" % run_id
    assert _ref_sha(repo, "refs/heads/qla-team/%s" % run_id) == ""
    assert _git(repo, "rev-parse", run.partial_ref) == run.partial_sha
    # the marker sits on the merged head, not on publish_result's judge-tests commit
    assert run.final_sha
    assert _git(repo, "rev-parse", "%s^1" % run.partial_sha) == run.final_sha
    names = _git(repo, "ls-tree", "-r", "--name-only", run.partial_sha).splitlines()
    assert not [n for n in names if n.startswith("tests/judge/")]
    assert "src/api/done.txt" in names and "src/ui/done.txt" in names
    assert _git(repo, "log", "-1", "--format=%B", run.partial_sha) == \
        "team: partial result (unverified)\n\nfailing: none"


@nt_skip
def test_partial_publish_error_is_report_only(tmp_path, monkeypatch):
    # a GitError at the partial publish never changes the outcome or the exit code:
    # the report says so. The tag carries a space: every partial path (scratch clone,
    # marker commit, publish) must survive it
    def boom(*args, **kwargs):
        raise gitops.GitError("ref already exists")
    monkeypatch.setattr(gitops, "publish", boom)
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2), tag="p cap")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "round cap api" and outcome == "round cap api" and ref == ""
    assert cli.exit_code(outcome) == 11
    assert run.partial_ref == "" and run.partial_sha == ""
    text = report.read_text(encoding="utf-8")
    assert "no result branch" in text
    assert "partial result: none (ref already exists)" in text


@nt_skip
def test_partial_unexpected_error_keeps_outcome(tmp_path, monkeypatch):
    # an exception inside the partial attempt that is NOT a GitError, MergeConflict
    # or OSError (here a RuntimeError from the check set) used to escape and let
    # cli rewrite the outcome to "error: ..." with exit 8; now it is caught like any
    # other failure: the exception text is the note, and the outcome, the ref and
    # the exit code stay exactly the stop's own
    def boom(run, wt):
        raise RuntimeError("kaboom 42")
    monkeypatch.setattr(finish, "full_checks", boom)
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2), tag="p-exc")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "round cap api" and outcome == "round cap api" and ref == ""
    assert cli.exit_code(outcome) == 11
    assert not outcome.startswith("error")
    assert run.partial_ref == "" and run.partial_sha == ""
    assert run.partial_note == "kaboom 42"          # the exception text, verbatim
    run_id = os.path.basename(str(root))
    assert _ref_sha(repo, "refs/heads/qla-team/%s-partial" % run_id) == ""
    text = report.read_text(encoding="utf-8")
    assert "no result branch" in text
    assert "partial result: none (kaboom 42)" in text


@nt_skip
def test_partial_edge_errors_never_reach_the_cli(tmp_path, monkeypatch):
    # the widened catch, probed at its edges. An exception with NO text becomes an
    # empty note (the exception text, whatever it is) and the report keeps the plain
    # "no result branch"; a message carrying a lone surrogate (the bytes git names an
    # odd file with) costs a replacement glyph in the report, not the report. The
    # catch stops at Exception: an interrupt or an exit signal raised inside the
    # attempt -- BaseException subclasses that are not Exceptions -- is not filed
    # away as a note either; it propagates out of finish(), and the attempt leaves
    # no trace when it does
    def make(tag):
        run, root, repo, fake = _make(
            tmp_path, monkeypatch,
            roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
            knobs=loop.Knobs(max_rounds=2), tag=tag)
        assert run.build() == "round cap api"
        return run, root, repo

    def raiser(exc):
        def f(run, wt):
            raise exc
        return f

    real = finish.full_checks

    run, root, repo = make("p-notext")
    monkeypatch.setattr(finish, "full_checks", raiser(RuntimeError()))
    manifest = finish.Manifest(str(run.root))
    outcome, ref, report_path = finish.finish(run, "round cap api", manifest)
    assert outcome == "round cap api" and ref == ""
    assert run.partial_ref == "" and run.partial_note == ""
    text = pathlib.Path(report_path).read_text(encoding="utf-8")
    assert "no result branch" in text and "partial result: none" not in text

    def bad_publish(*a, **k):
        raise RuntimeError("odd \udcff path")

    run, root, repo = make("p-badbyte")
    monkeypatch.setattr(finish, "full_checks", real)      # checks run for real again
    monkeypatch.setattr(gitops, "publish", bad_publish)
    manifest = finish.Manifest(str(run.root))
    outcome, ref, report_path = finish.finish(run, "round cap api", manifest)
    assert outcome == "round cap api" and ref == ""
    assert run.partial_ref == "" and run.partial_note == "odd \udcff path"
    text = pathlib.Path(report_path).read_text(encoding="utf-8")
    text.encode("utf-8")                            # strict UTF-8 survived
    line = [l for l in text.splitlines()
            if l.startswith("partial result: none (odd")]
    assert line and "\udcff" not in line[0]         # the surrogate became glyphs
    assert "path" in line[0] and "stop: round cap api" in text

    run, root, repo = make("p-ctrlc")
    monkeypatch.setattr(finish, "full_checks", raiser(KeyboardInterrupt("ctrl-c")))
    manifest = finish.Manifest(str(run.root))
    # the signal is not swallowed: it propagates, so a Ctrl-C still ends the run as
    # interrupted -- and the attempt leaves no partial trace behind it
    with pytest.raises(KeyboardInterrupt):
        finish.finish(run, "round cap api", manifest)
    assert run.partial_ref == "" and run.partial_note == ""
    assert not (root / "report.md").exists()       # finish() never reached the report

    run, root, repo = make("p-exit")
    monkeypatch.setattr(finish, "full_checks", raiser(SystemExit("exiting")))
    manifest = finish.Manifest(str(run.root))
    with pytest.raises(SystemExit):                # the exit signal, too
        finish.finish(run, "round cap api", manifest)
    assert run.partial_ref == "" and run.partial_note == ""


@nt_skip
def test_partial_keyboard_interrupt_propagates(tmp_path, monkeypatch):
    # the catch-all in _publish_partial is `except Exception`, not BaseException: a
    # KeyboardInterrupt raised during the partial attempt is not caught as a note,
    # it propagates out of finish() -- the way a Ctrl-C must, so the run ends
    # interrupted (the CLI's handler set run.stop_reason and its own catch is
    # `except Exception`, which a KeyboardInterrupt passes straight through)
    def raiser(run, wt):
        raise KeyboardInterrupt("ctrl-c")
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2), tag="p-ctrlc-prop")
    assert run.build() == "round cap api"
    monkeypatch.setattr(finish, "full_checks", raiser)
    manifest = finish.Manifest(str(run.root))
    with pytest.raises(KeyboardInterrupt):
        finish.finish(run, "round cap api", manifest)
    assert run.partial_ref == "" and run.partial_sha == ""
    assert run.partial_failing == [] and run.partial_note == ""
    assert not (root / "report.md").exists()       # nothing was written around it


@nt_skip
def test_partial_system_exit_propagates(tmp_path, monkeypatch):
    # the same boundary from the exit side: SystemExit is a BaseException too and
    # the widened catch must not swallow it -- the attempt propagates it and stops
    # leaving any partial behind
    def raiser(run, wt):
        raise SystemExit("exiting")
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2), tag="p-exit-prop")
    assert run.build() == "round cap api"
    monkeypatch.setattr(finish, "full_checks", raiser)
    manifest = finish.Manifest(str(run.root))
    with pytest.raises(SystemExit):
        finish.finish(run, "round cap api", manifest)
    assert run.partial_ref == "" and run.partial_note == ""


@nt_skip
def test_partial_failing_none_marker(tmp_path, monkeypatch):
    # a stop whose merged tree passes every check still gets its work kept, and the
    # marker says "failing: none" instead of listing ids
    monkeypatch.setattr(finish, "full_checks", lambda run, wt: (frozenset(), {}))
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2), tag="p-none")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "round cap api" and outcome == "round cap api" and ref == ""
    assert run.partial_ref and run.partial_failing == []
    assert _git(repo, "rev-parse", run.partial_ref) == run.partial_sha
    assert _git(repo, "log", "-1", "--format=%B", run.partial_sha) == \
        "team: partial result (unverified)\n\nfailing: none"
    assert "- failing checks: none" in report.read_text(encoding="utf-8")


@nt_skip
def test_pass_publishes_no_partial(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_done_at(api_n=2, ui_n=1), "team-judge": _JUDGE_QUIET},
        tag="p-pass")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready" and outcome == "pass" and ref
    run_id = os.path.basename(str(root))
    assert run.partial_ref == "" and run.partial_sha == ""
    assert _ref_sha(repo, "refs/heads/qla-team/%s-partial" % run_id) == ""
    refs = _git(repo, "for-each-ref", "--format=%(refname)",
                "refs/heads/qla-team").splitlines()
    assert refs == [ref]                                     # the verified ref, alone
    assert "partial" not in report.read_text(encoding="utf-8")


@nt_skip
def test_report_shows_partial_result(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2), tag="p-rep")
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "round cap api" and outcome == "round cap api" and ref == ""
    lines = report.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("# Team run ")
    assert lines[2] == "stop: round cap api"        # the stop line keeps its place
    at = lines.index("## Result")
    assert lines[at + 1] == ""
    assert lines[at + 2] == ("- partial ref: refs/heads/qla-team/%s-partial"
                             " (unverified)" % os.path.basename(str(root)))
    assert lines[at + 3] == "- partial commit: %s" % run.partial_sha
    assert lines[at + 4] == "- failing checks: api.1"
    assert "no result branch" not in "\n".join(lines)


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


def test_partial_kind_knows_roles_stops():
    for prefix in ("re-cut needed", "reopen cap", "debug episodes",
                   "budget seconds", "parts stopped"):
        assert finish._partial_kind(prefix + " x", prefix + " x"), prefix


# ------------------------------------------------------------------ roles: stack finish
from lib.team import stack                                   # noqa: E402

ROLES = dict(roles=True, audit_cap=0, stuck_after=9)

_CODER_DELETES = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    pid = os.path.basename(cwd.rstrip("/"))
    if pid == "api":
        with contextlib.suppress(OSError):
            os.remove(os.path.join(cwd, "src", "api", "a.py"))
    _done(cwd, pid)
    return 0, "wrote " + pid
'''


def _roles_run(tmp_path, monkeypatch, coder=None, **kw):
    knobs = kw.pop("knobs", None) or loop.Knobs(**ROLES)
    return _make(tmp_path, monkeypatch, knobs=knobs,
                 roles={"team-coder": coder or _CODER_DONE, "team-judge": _JUDGE_QUIET},
                 **kw)


def _tip_of(run, root):
    scratch = finish._make_scratch(run, finish.Manifest(str(root)))
    return scratch, stack.build(run, scratch)


@nt_skip
def test_stack_one_commit_per_part_in_plan_order(tmp_path, monkeypatch):
    run, root, repo, fake = _roles_run(tmp_path, monkeypatch)
    assert run.build() == "ready"
    scratch, tip = _tip_of(run, root)
    base = _git(repo, "rev-parse", "HEAD")
    assert _git(scratch, "log", "--format=%s", "%s..%s" % (base, tip)).splitlines() == [
        "team: ui", "team: api"]
    first = _git(scratch, "rev-list", "--reverse", "%s..%s" % (base, tip)).splitlines()[0]
    assert _git(scratch, "cat-file", "-e", "%s:src/api/done.txt" % first) == ""
    assert _git(scratch, "ls-tree", "-r", "--name-only", first).count("src/ui/done.txt") == 0
    assert "src/ui/done.txt" in _git(scratch, "ls-tree", "-r", "--name-only", tip)


@nt_skip
def test_stack_deleted_file_stays_deleted(tmp_path, monkeypatch):
    run, root, repo, fake = _roles_run(tmp_path, monkeypatch, coder=_CODER_DELETES)
    assert run.build() == "ready"
    scratch, tip = _tip_of(run, root)
    names = _git(scratch, "ls-tree", "-r", "--name-only", tip).splitlines()
    assert "src/api/a.py" not in names and "src/api/done.txt" in names
    assert "src/ui/b.py" in names


_ODD = ["sp ace.py", "a[1].py", "t\tab.py", "\u00e9.py"]

_CODER_ODD = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    pid = os.path.basename(cwd.rstrip("/"))
    if pid == "api":
        for name in %r:
            try:
                with open(os.path.join(cwd, "src", "api", name), "w") as fh:
                    fh.write("odd\\n")
            except OSError:
                pass
    _done(cwd, pid)
    return 0, "wrote " + pid
''' % (_ODD,)


@nt_skip
def test_stack_keeps_odd_file_names(tmp_path, monkeypatch):
    (tmp_path / "probe").mkdir()
    names = [n for n in _ODD if odd_names_supported(tmp_path / "probe", n.encode())]
    if not names:
        pytest.skip("filesystem refuses odd names")
    run, root, repo, fake = _roles_run(tmp_path, monkeypatch, coder=_CODER_ODD)
    assert run.build() == "ready"
    scratch, tip = _tip_of(run, root)
    got = _git(scratch, "-c", "core.quotePath=false", "ls-tree", "-r", "--name-only",
               "-z", tip).split("\0")
    for n in names:
        assert "src/api/" + n in got, n


@nt_skip
def test_setup_runs_after_reset_to_stack(tmp_path, monkeypatch):
    setup = ("python3 -c \"import pathlib; pathlib.Path('saw.txt').write_text("
             "str(pathlib.Path('src/api/done.txt').exists()))\"")
    run, root, repo, fake = _roles_run(tmp_path, monkeypatch,
                                       plan_txt=plan_text(setup=setup))
    assert run.build() == "ready"
    assert finish.integrate(run, finish.Manifest(str(root))) == "pass"
    scratch = str(root / "scratch")
    assert (pathlib.Path(scratch) / "saw.txt").read_text() == "True"
    assert _git(scratch, "rev-parse", "HEAD") == run.final_sha


@nt_skip
def test_full_checks_on_stack_tip(tmp_path, monkeypatch):
    both = ('- [ ] both halves -- check: cmd python3 -c "import pathlib,sys; '
            'sys.exit(0 if pathlib.Path(\'src/api/done.txt\').exists() and '
            'pathlib.Path(\'src/ui/done.txt\').exists() else 1)"')
    run, root, repo, fake = _roles_run(tmp_path, monkeypatch,
                                       plan_txt=plan_text(checklist=[both]))
    assert run.build() == "ready"
    seen = []
    real = finish.full_checks

    def spy(r, wt):
        seen.append(_git(wt, "rev-parse", "HEAD"))
        return real(r, wt)
    monkeypatch.setattr(finish, "full_checks", spy)
    assert finish.integrate(run, finish.Manifest(str(root))) == "pass"
    assert seen and set(seen) == {run.final_sha}


@nt_skip
def test_partial_stack_skips_part_without_round(tmp_path, monkeypatch):
    run, root, repo, fake = _roles_run(tmp_path, monkeypatch)
    assert run.build() == "ready"
    ui = run.parts["ui"]
    ui.round, ui.green_commit, ui.green_owned_tree, ui.last_tree = 0, "", "", ""
    ui.ready, ui.state = False, "open"
    scratch, tip = _tip_of(run, root)
    base = _git(repo, "rev-parse", "HEAD")
    assert _git(scratch, "log", "--format=%s", "%s..%s" % (base, tip)).splitlines() == [
        "team: api"]
    names = _git(scratch, "ls-tree", "-r", "--name-only", tip)
    assert "src/api/done.txt" in names and "src/ui/done.txt" not in names


@nt_skip
def test_partial_publishes_dash_partial_exit_11(tmp_path, monkeypatch):
    run, root, repo, fake = _roles_run(
        tmp_path, monkeypatch, coder=_coder_done_at(api_n=99, ui_n=1),
        knobs=loop.Knobs(max_rounds=2, **ROLES))
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "parts stopped" and outcome == "parts stopped"
    assert ref == "" and cli.exit_code(outcome) == 11
    assert run.partial_ref == "refs/heads/qla-team/%s-partial" % os.path.basename(str(root))
    assert _git(repo, "rev-parse", run.partial_ref) == run.partial_sha
    # ui went green; the stopped api contributes its last owned tree (its attempt log)
    files = _git(repo, "ls-tree", "-r", "--name-only", run.partial_ref)
    assert "src/ui/done.txt" in files and "src/api/log.txt" in files
    assert "src/api/done.txt" not in files
    assert run.parts["api"].commit == ""            # the live tree was never committed


@nt_skip
def test_repair_restacks(tmp_path, monkeypatch):
    run, root, repo, fake = _roles_run(
        tmp_path, monkeypatch, coder=_CODER_REPAIR,
        plan_txt=plan_text(checklist=["- [ ] integration -- check: cmd python3 tools/allcheck.py"]),
        repo_files={"tools/allcheck.py": ALLCHECK_SRC})
    assert run.build() == "ready"
    first_green = run.parts["api"].green_commit
    for st in run.parts.values():
        st.pending_syncs = [("ui", "deadbeef")]
        st.pending_from = {"ui"}
    cleared = []
    real_turn = run.coder_turn

    def turn(pid, merged_stat=""):
        cleared.append((run.parts[pid].pending_syncs, run.parts[pid].pending_from))
        return real_turn(pid, merged_stat=merged_stat)
    monkeypatch.setattr(run, "coder_turn", turn)
    assert finish.integrate(run, finish.Manifest(str(root))) == "pass"
    assert len(run.repairs) == 1 and run.repairs[0]["part"] == "api"
    assert cleared == [([], set())]
    assert run.parts["api"].green_commit not in ("", first_green)
    scratch = str(root / "scratch")
    base = _git(repo, "rev-parse", "HEAD")
    assert _git(scratch, "log", "--format=%s", "%s..%s" % (base, run.final_sha)
                ).splitlines() == ["team: ui", "team: api"]       # restacked, not appended
    assert "src/api/fixed.txt" in _git(scratch, "ls-tree", "-r", "--name-only",
                                       run.final_sha)


@nt_skip
def test_non_roles_integrate_still_merges(tmp_path, monkeypatch):
    run, root, repo, fake = _make(
        tmp_path, monkeypatch,
        roles={"team-coder": _CODER_DONE, "team-judge": _JUDGE_QUIET})
    assert run.build() == "ready"
    calls = []
    real = gitops.merge_generation
    monkeypatch.setattr(gitops, "merge_generation",
                        lambda *a, **k: calls.append(1) or real(*a, **k))
    monkeypatch.setattr(stack, "build", lambda *a, **k: pytest.fail("stack used"))
    assert finish.integrate(run, finish.Manifest(str(root))) == "pass"
    assert calls == [1]


# ---------------------------------------------- roles: a failing Setup is a check
_CODER_MANIFEST = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    _done(cwd, pid)
    if pid == "api":
        with open(os.path.join(cwd, "src", "api", "requirements.txt"), "w") as fh:
            fh.write("v%d\\n" % min(call, 2))
        if call >= 2:
            open(os.path.join(cwd, "src", "api", "fixed.txt"), "w").write("x\\n")
        if call >= 3:
            open(os.path.join(cwd, "src", "api", "fixed2.txt"), "w").write("x\\n")
    return 0, "worked on " + pid + " round " + str(call)
'''

# Setup that only ever fails in the scratch clone, never in a part clone
_SCRATCH_SETUP_FAILS = (
    'python3 -c "import os,sys; sys.exit(1 if os.path.basename(os.getcwd()) == '
    '\'scratch\' and '
    '{cond} else 0)"')


@nt_skip
def test_scratch_setup_failure_repairs_manifest_owner(tmp_path, monkeypatch):
    setup = _SCRATCH_SETUP_FAILS.format(
        cond="os.path.exists(\'src/api/requirements.txt\') and "
             "not os.path.exists(\'src/api/fixed.txt\')")
    run, root, repo, fake = _roles_run(
        tmp_path, monkeypatch, coder=_CODER_MANIFEST,
        plan_txt=plan_text(setup=setup))
    assert run.build() == "ready"
    assert finish.integrate(run, finish.Manifest(str(root))) == "pass"
    assert [(r["part"], r["failing"]) for r in run.repairs] == [("api", ["setup"])]


@nt_skip
def test_post_repair_setup_failure_goes_to_repaired_part(tmp_path, monkeypatch):
    setup = _SCRATCH_SETUP_FAILS.format(
        cond="open(\'src/api/requirements.txt\').read() == \'v2\\\\n\' and "
             "not os.path.exists(\'src/api/fixed2.txt\')")
    run, root, repo, fake = _roles_run(
        tmp_path, monkeypatch, coder=_CODER_MANIFEST,
        plan_txt=plan_text(
            setup=setup,
            checklist=["- [ ] integration -- check: cmd python3 tools/allcheck.py"]),
        repo_files={"tools/allcheck.py": ALLCHECK_SRC})
    assert run.build() == "ready"
    assert finish.integrate(run, finish.Manifest(str(root))) == "pass"
    assert [(r["part"], r["failing"]) for r in run.repairs] == [
        ("api", ["all.1"]), ("api", ["setup"])]


@nt_skip
def test_scratch_setup_failure_without_owner_publishes_partial(tmp_path, monkeypatch):
    setup = _SCRATCH_SETUP_FAILS.format(cond="True")
    run, root, repo, fake = _roles_run(
        tmp_path, monkeypatch, plan_txt=plan_text(setup=setup),
        repo_files={"requirements.txt": "x\n"})
    result, outcome, ref, report = _build_and_finish(run)
    assert result == "ready"
    assert outcome == "integration failure maps to no part: setup"
    assert ref == "" and run.partial_ref.endswith("-partial")
    assert _git(repo, "rev-parse", run.partial_ref) == run.partial_sha


# -------------------------------------------------- non-roles output stays byte-identical
GOLDEN = pathlib.Path(__file__).resolve().parent / "data" / "team_nonroles_golden"
_SHA = re.compile(r"\b[0-9a-f]{40}\b")


def _normalised(text, tmp_path):
    """The one thing that varies between runs: the temp dir and the commit ids."""
    return _SHA.sub("<SHA>", text.replace(str(tmp_path), "<TMP>"))


def _golden_check(name, state_path, report_path, tmp_path):
    got = {"state.json": _normalised(pathlib.Path(state_path).read_text(encoding="utf-8"),
                                     tmp_path),
           "report.md": _normalised(pathlib.Path(report_path).read_text(encoding="utf-8"),
                                    tmp_path)}
    for fname, text in got.items():
        path = GOLDEN / ("%s.%s" % (name, fname))
        if os.environ.get("QLA_WRITE_GOLDEN"):      # regenerate on purpose, never in CI
            GOLDEN.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")
        assert text == path.read_text(encoding="utf-8"), fname


@nt_skip
def test_non_roles_state_and_report_unchanged(tmp_path, monkeypatch):
    # a pass and a round-cap stop, byte for byte against what the build team wrote
    # before the role team existed (captured on the commit before it was documented)
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, tag="pass",
        roles={"team-coder": _coder_done_at(api_n=2, ui_n=1), "team-judge": _JUDGE_QUIET})
    _r, _o, _ref, report = _build_and_finish(run)
    _golden_check("pass", root / "state.json", report, tmp_path)
    run, root, repo, fake = _make(
        tmp_path, monkeypatch, tag="cap",
        roles={"team-coder": _CODER_CHANGES, "team-judge": _JUDGE_QUIET},
        knobs=loop.Knobs(max_rounds=2))
    _r, _o, _ref, report = _build_and_finish(run)
    _golden_check("cap", root / "state.json", report, tmp_path)
