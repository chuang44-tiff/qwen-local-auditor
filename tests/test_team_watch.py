"""The team run on the watch page: the kind in the registry, the agent addresses,
the asks queue and the page's own kind tables.

The watch dir is pinned into tmp_path the way tests/test_watch.py pins it, and no
viewer server is ever reached: start_server=False where the API allows it, the
QWEN_WATCH_NOSERVE switch for the in-process command run. The child fake is the
team's own (QA_TEAM_AGENT_CMD), so the last test sees exactly the env a real
coder child gets.
"""
from __future__ import annotations

import json
import os
import pathlib
import re
import shutil
import time

import pytest

from lib import asks, notes, watch
from lib.team import cli, relay
from test_team_cli import (_JUDGE_QUIET, _coder_done_at, _setup, _team_argv,
                           _team_dir)

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

SKILL_DIR = pathlib.Path(__file__).resolve().parents[1] / "skill" / "local-auditor"
PAGE = SKILL_DIR / "lib" / "watch_page.html"


@pytest.fixture(autouse=True)
def _watch_pinned(tmp_path, monkeypatch):
    """The registry in tmp_path, no server, no inherited child names: register()
    stamps QWEN_WATCH_* into os.environ, and a leftover QWEN_WATCH_PARENT would
    make every later register believe it runs inside someone else's run."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setenv("QWEN_CONFIG", str(tmp_path / "no-such-config"))
    monkeypatch.setenv("QWEN_WATCH_NOSERVE", "1")
    monkeypatch.delenv("QWEN_WATCH", raising=False)
    for name in ("QWEN_WATCH_CHILD", "QWEN_WATCH_PARENT", "QWEN_WATCH_ID"):
        monkeypatch.delenv(name, raising=False)
    yield
    for name in ("QWEN_WATCH_CHILD", "QWEN_WATCH_PARENT", "QWEN_WATCH_ID"):
        os.environ.pop(name, None)


def _register(tmp_path):
    """A live team pointer over an existing run root, registered the way the
    command registers one (run_path, this pid, no server)."""
    run_path = tmp_path / "team-run"
    run_path.mkdir(parents=True, exist_ok=True)
    wid = watch.register("team", "Make both halves true.", run_path=str(run_path),
                         pid=os.getpid(), start_server=False)
    assert wid is not None
    return wid, run_path


def test_register_team_kind(tmp_path):
    wid, run_path = _register(tmp_path)
    pointer = json.loads((tmp_path / "qwen-agent" / "watch" / ("%s.json" % wid))
                         .read_text(encoding="utf-8"))
    assert pointer["kind"] == "team"
    assert pointer["id"] == wid
    assert pointer["run_path"] == str(run_path)


def test_send_resolves_team_agent_address(tmp_path):
    wid, run_path = _register(tmp_path)
    r = relay.TeamRelay(str(run_path), wid)
    env = r.add_agent("api-coder")
    assert env["QWEN_MSG_SELF"] == "%s/api-coder" % wid
    inbox = str(run_path / "agents" / "api-coder" / "inbox")
    assert notes.resolve_address("%s/api-coder" % wid)[0] == inbox
    with pytest.raises(notes.NotesError) as exc:
        notes.resolve_address(wid)
    assert exc.value.code == 2
    assert "api-coder" in str(exc.value)      # the refusal names the agents at home
    with pytest.raises(notes.NotesError) as exc:
        notes.resolve_address("%s/nope" % wid)
    assert exc.value.code == 3


def test_next_ask_accepts_team_run(tmp_path):
    wid, run_path = _register(tmp_path)
    relay.TeamRelay(str(run_path), wid)        # the run holds asks from here on
    resolved, pointer = asks.resolve_asks_run(wid)
    assert resolved == str(run_path)
    assert pointer["kind"] == "team"


def test_page_knows_team_kind(tmp_path):
    text = PAGE.read_text(encoding="utf-8")
    fam = re.search(r"var KIND_FAM=\{([^}]*)\}", text).group(1)
    name = re.search(r"var KIND_NAME=\{([^}]*)\}", text).group(1)
    assert re.search(r"(^|[{,])team\s*:", fam), fam      # team rides the swarm family
    assert re.search(r"(^|[{,])team\s*:", name), fam
    assert '"Team"' in name
    wid, run_path = _register(tmp_path)
    lines = [json.dumps({"kind": "unit_start", "t": round(time.time(), 3),
                         "unit": u, "role": u.rsplit("-", 1)[1]})
             for u in ("api-coder", "api-judge")]
    (run_path / "events.jsonl").write_text("\n".join(lines) + "\n",
                                           encoding="utf-8")
    st = watch.run_detail(wid, time.time())
    assert {"api-coder", "api-judge"} <= set(st["units"])


def test_send_team_edge_shapes(tmp_path):
    wid, run_path = _register(tmp_path)
    r = relay.TeamRelay(str(run_path), wid)
    r.add_agent("api-coder")
    # an ended run is not addressable for --send, but --notes only needs the pointer
    pointer_file = tmp_path / "qwen-agent" / "watch" / ("%s.json" % wid)
    rec = json.loads(pointer_file.read_text(encoding="utf-8"))
    rec["end"] = time.time()
    pointer_file.write_text(json.dumps(rec), encoding="utf-8")
    with pytest.raises(notes.NotesError) as exc:
        notes.resolve_address("%s/api-coder" % wid)
    assert exc.value.code == 3              # it ended
    inbox, _, unit = notes.resolve_address("%s/api-coder" % wid,
                                           require_running=False)
    assert inbox == str(run_path / "agents" / "api-coder" / "inbox")
    assert unit == "api-coder"
    # a pointer whose run folder is gone still refuses cleanly, not a crash
    rec["end"] = None
    rec["run_path"] = str(tmp_path / "gone")
    pointer_file.write_text(json.dumps(rec), encoding="utf-8")
    with pytest.raises(notes.NotesError) as exc:
        notes.resolve_address("%s/api-coder" % wid)
    assert exc.value.code == 3
    with pytest.raises(notes.NotesError) as exc:
        notes.resolve_address(wid)
    assert exc.value.code == 2
    assert "none" in str(exc.value)         # no agents dir at all: agents: none


def _events_of(cache):
    runs = [p for p in _team_dir(cache).iterdir() if p.is_dir()]
    assert len(runs) == 1
    return [json.loads(x) for x in
            (runs[0] / "events.jsonl").read_text(encoding="utf-8").splitlines()]


@pytest.mark.skipif(os.name == "nt", reason="--team builds on Linux and macOS only")
def test_events_judge_rc_and_merge_only_on_ready(tmp_path, monkeypatch):
    # a run that finishes the build: every judge unit_done carries its rc, and
    # the merge phase is announced beside the build one
    repo, fake, plan_file, cache = _setup(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_done_at(api_n=2, ui_n=2),
               "team-judge": _JUDGE_QUIET},
        tag="evpass")
    assert cli.main(_team_argv(repo, plan_file)) == 0
    events = _events_of(cache)
    judges = [e for e in events if e.get("kind") == "unit_done"
              and str(e.get("unit", "")).endswith("-judge")]
    assert judges, "the judge unit_done lines are missing"
    assert all("rc" in e and e["ok"] == (e["rc"] == 0) for e in judges)
    phases = [e for e in events if e.get("kind") == "phase_start"]
    assert [e["label"] for e in phases] == ["build", "merge"]
    # a run that stops short of ready (round cap): finish never merges, so the
    # merge phase is never announced
    repo2, fake2, plan_file2, cache2 = _setup(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_done_at(api_n=2, ui_n=2),
               "team-judge": _JUDGE_QUIET},
        tag="evcap")
    assert cli.main(_team_argv(repo2, plan_file2, "--max-rounds", "1")) == 11
    phases2 = [e for e in _events_of(cache2) if e.get("kind") == "phase_start"]
    assert [e["label"] for e in phases2] == ["build"]


@pytest.mark.skipif(os.name == "nt", reason="--team builds on Linux and macOS only")
def test_register_before_spawn(tmp_path, monkeypatch):
    repo, fake, plan_file, cache = _setup(
        tmp_path, monkeypatch,
        roles={"team-coder": _coder_done_at(), "team-judge": _JUDGE_QUIET},
        tag="watchspawn")
    monkeypatch.setenv("QWEN_WATCH", "1")
    for name in ("QWEN_WATCH_CHILD", "QWEN_WATCH_PARENT", "QWEN_WATCH_ID"):
        monkeypatch.delenv(name, raising=False)
    assert cli.main(_team_argv(repo, plan_file)) == 0
    envs = [json.loads(x) for x in
            (fake / "env.jsonl").read_text(encoding="utf-8").splitlines()]
    assert envs, "the fake agent recorded no env"
    # the pointer existed before the very first child came up, so the child is a
    # watch child: its rows belong to the team run on the page
    assert envs[0]["QWEN_WATCH_CHILD"] == "1"
