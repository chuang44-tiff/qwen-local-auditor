"""The build team's relay: an agent's question reaches the asks queue, a note from
the main session reaches the next prompt, and the child env carries the msg and
inbox names the tools and the page read.

The runs are driven through loop.Run directly (the way tests/test_team_loop.py
drives them) on the team's fake agent, and the question and note records are
written the way the ask_main tool and --send write them.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import time

import pytest

from lib import msgdir, notes
from lib.team import agents, finish, gitops, loop, plan, relay
from swarm_fixtures import FAKE
from team_fixtures import fake_env, tiny_repo
from test_team_cli import _HEAD, _JUDGE_QUIET, _coder_done_at, plan_text

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

RUN_ID = "0123456789ab"


@pytest.fixture(autouse=True)
def _cache_and_ask_env(tmp_path, monkeypatch):
    """The registry home (the admitted question's pointer lookup may read it) and
    a clean asks environment."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("QWEN_ASK_MAIN_MAX", raising=False)
    monkeypatch.delenv("QWEN_ASK_LEASE", raising=False)


def _live_lease(root):
    """The listener's claim, written the way the answer side writes it: without
    it every question would drop as no_listener."""
    now = round(time.time(), 3)
    asks_dir = os.path.join(str(root), "asks")
    os.makedirs(asks_dir, exist_ok=True)
    with open(os.path.join(asks_dir, "lease.json"), "w", encoding="utf-8") as fh:
        fh.write(json.dumps({"pid": os.getpid(), "until": now + 600, "t": now}))


def _plant_question(r, name, question):
    """One question in the agent's msg dir, exactly as ask_main plants it: the
    record msgdir.take_out hands the relay."""
    msgdir.write_out(r.msg_dir(name), "question",
                     {"question": question, "options": ["this", "that"]})


def _make(tmp_path, monkeypatch, *, with_relay=False, roles=None, events=None,
          tag="run"):
    """One Run over the two-part plan and the fake agent, with or without a
    TeamRelay over its root."""
    root = tmp_path / ("team-" + tag)
    root.mkdir(parents=True, exist_ok=True)
    (root / ".no-hooks").mkdir(exist_ok=True)
    monkeypatch.setenv("QWEN_TEST_WORKTREES", str(tmp_path / ("wts-" + tag)))
    repo = tiny_repo(tmp_path / ("repo-" + tag))
    fake = fake_env(tmp_path / tag, roles or {})
    for name, value in fake.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("FAKE_SWARM_SLEEP", "0")
    p = plan.parse_plan(plan_text())
    git = gitops.Git(str(root / ".no-hooks"))
    launcher = agents.Launcher([sys.executable, str(FAKE)], str(root), str(repo),
                               30, 30)
    sessions = agents.Sessions(True, 128000, context_of=lambda cwd, sid: None)
    r = relay.TeamRelay(str(root), RUN_ID) if with_relay else None
    run = loop.Run(p, str(root), str(repo), loop.Knobs(), launcher, git,
                   sessions=sessions, events=events, relay=r)
    return run, root, pathlib.Path(repo), pathlib.Path(fake["FAKE_SWARM_DIR"]), r


def test_relay_admits_question_and_drains_answer(tmp_path, monkeypatch):
    monkeypatch.setenv("QWEN_SIDE_ASK", "0")        # with it on, a drain leaves asks alone
    root = tmp_path / "run"
    r = relay.TeamRelay(str(root), RUN_ID)
    _live_lease(root)
    env = r.add_agent("api-coder")
    assert env == {"QWEN_MSG_DIR": str(root / "agents" / "api-coder" / "msg"),
                   "QWEN_MSG_SELF": "%s/api-coder" % RUN_ID,
                   "QWEN_MSG_TOOLS": "reply,ask_main",
                   "QWEN_ASKS_DIR": str(root / "asks")}
    assert r.add_agent("api-coder") is env          # idempotent: the same dict
    _plant_question(r, "api-coder", "Which queue, FIFO or LIFO?")
    r.poll_once()
    new = sorted((root / "asks" / "new").iterdir())
    assert [p.name for p in new] == ["q1.md"]       # the asks dir holds the question
    assert "Which queue, FIFO or LIFO?" in new[0].read_text(encoding="utf-8")
    assert r.questions == [{"asker": "%s/api-coder" % RUN_ID,
                            "text": "Which queue, FIFO or LIFO?",
                            "admitted": True, "why": ""}]
    # and the answer the way --send leaves it: a note in the agent's inbox
    notes.queue_note(r.inbox("api-coder"), "%s/api-coder" % RUN_ID,
                     "FIFO, obviously", kind="ask")
    drained = r.drain("api-coder")
    assert "Notes from the main session" in drained
    assert "FIFO, obviously" in drained


def test_ask_main_cap(tmp_path, monkeypatch):
    monkeypatch.setenv("QWEN_ASK_MAIN_MAX", "1")
    root = tmp_path / "run"
    r = relay.TeamRelay(str(root), RUN_ID)
    _live_lease(root)
    r.add_agent("api-coder")
    r.add_agent("ui-coder")
    _plant_question(r, "api-coder", "a question for the coder")
    _plant_question(r, "ui-coder", "a question for the other coder")
    r.poll_once()
    assert len(r.questions) == 2                    # every question is recorded
    admitted = [q for q in r.questions if q["admitted"]]
    refused = [q for q in r.questions if not q["admitted"]]
    assert [q["asker"] for q in admitted] == ["%s/api-coder" % RUN_ID]
    assert [q["asker"] for q in refused] == ["%s/ui-coder" % RUN_ID]
    assert refused[0]["why"] == "run_limit"
    assert len(list((root / "asks" / "new").iterdir())) == 1   # the cap held
    drained = r.drain("ui-coder")                   # the notice waits in its inbox
    assert "your question was not sent (run_limit)" in drained


def test_child_env_has_inbox_and_msg(tmp_path, monkeypatch):
    run, root, repo, fake, r = _make(
        tmp_path, monkeypatch, with_relay=True,
        roles={"team-coder": _coder_done_at(), "team-judge": _JUDGE_QUIET})
    assert run.build() == "ready"
    envs = [json.loads(x) for x in
            (fake / "env.jsonl").read_text(encoding="utf-8").splitlines()]
    coder = [e for e in envs if e.get("QWEN_INBOX") == r.inbox("api-coder")]
    assert coder, "the coder child never got its own inbox"
    env = coder[0]
    assert env["QWEN_INBOX_DEFER"] == "1"
    assert env["QWEN_MSG_DIR"] == r.msg_dir("api-coder")
    assert env["QWEN_MSG_TOOLS"] == "reply,ask_main"
    assert env["QWEN_MSG_SELF"] == "%s/api-coder" % RUN_ID
    assert env["QWEN_WATCH_ACTIVITY"] == str(root / "activity" / "api-coder.jsonl")
    assert (root / "activity").is_dir()


def test_drained_note_reaches_next_prompt(tmp_path, monkeypatch):
    queued = []

    def events(kind, **fields):
        # between api's rounds: the note waits in its inbox for the next prompt
        if (kind == "checks" and fields.get("part") == "api"
                and fields.get("round") == 1 and not queued):
            queued.append(notes.queue_note(r.inbox("api-coder"),
                                           "%s/api-coder" % RUN_ID,
                                           "prefer a deque over a list"))

    run, root, repo, fake, r = _make(
        tmp_path, monkeypatch, with_relay=True, events=events,
        roles={"team-coder": _coder_done_at(api_n=2, ui_n=2),
               "team-judge": _JUDGE_QUIET})
    assert run.build() == "ready"
    assert len(queued) == 1
    prompt = (root / "parts" / "api" / "turn-2.prompt.md").read_text(encoding="utf-8")
    assert "prefer a deque over a list" in prompt
    first = (root / "parts" / "api" / "turn-1.prompt.md").read_text(encoding="utf-8")
    assert "prefer a deque over a list" not in first


def test_drained_note_survives_resume_failure(tmp_path, monkeypatch):
    """The coder behaviour of tests/test_team_loop.py's
    test_resume_failure_retries_once_fresh on a relay run with a note queued into
    api's inbox between rounds 1 and 2: the note drains into the round-2 prompt,
    the resume then fails and a fresh retry follows -- and the retry's prompt, the
    final turn-2.prompt.md, still carries the note (the inbox is drained once per
    turn, not once per attempt)."""
    queued = []

    def events(kind, **fields):
        # between api's rounds: the note waits in its inbox for the next prompt
        if (kind == "checks" and fields.get("part") == "api"
                and fields.get("round") == 1 and not queued):
            queued.append(notes.queue_note(r.inbox("api-coder"),
                                           "%s/api-coder" % RUN_ID,
                                           "prefer a deque over a list"))

    coder = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "api" and call == 2:
        return 2, "no such session"                       # the resume dies
    if pid == "ui" or call >= 3:
        _done(cwd, pid)
    return 0, "round " + str(call) + " on " + pid
'''
    run, root, repo, fake, r = _make(
        tmp_path, monkeypatch, with_relay=True, events=events,
        roles={"team-coder": coder, "team-judge": _JUDGE_QUIET})
    assert run.build() == "ready"
    assert len(queued) == 1
    api_fresh = [f for f in run.fresh_starts if f["part"] == "api"]
    assert {"part": "api", "role": "coder", "round": 2,
            "reason": "resume failed"} in api_fresh
    prompt = (root / "parts" / "api" / "turn-2.prompt.md").read_text(encoding="utf-8")
    assert "prefer a deque over a list" in prompt          # the note survived the retry
    first = (root / "parts" / "api" / "turn-1.prompt.md").read_text(encoding="utf-8")
    assert "prefer a deque over a list" not in first


def test_stop_before_start_and_quirks(tmp_path):
    """A relay that never ran stops silently; draining an agent that was never
    added gives ""; a record that cannot be parsed is taken and gone, never a
    raised pass."""
    root = tmp_path / "run"
    r = relay.TeamRelay(str(root), RUN_ID)
    r.stop()                                # never started: no thread to join
    assert r.drain("ghost") == ""           # no inbox: nothing, not a raise
    r.add_agent("api-coder")
    _live_lease(root)
    junk = pathlib.Path(r.msg_dir("api-coder")) / "out" / "new"
    (junk / "7-abcdef.json").write_text("not json at all", encoding="utf-8")
    _plant_question(r, "api-coder", "still relayed?")
    r.poll_once()                           # the junk file costs nothing
    assert r.questions == [{"asker": "%s/api-coder" % RUN_ID,
                            "text": "still relayed?",
                            "admitted": True, "why": ""}]
    _plant_question(r, "api-coder", "")     # an empty question still comes through
    r.poll_once()
    assert r.questions[-1] == {"asker": "%s/api-coder" % RUN_ID, "text": "",
                               "admitted": True, "why": ""}


def test_question_with_stamp_in_a_spaced_root(tmp_path):
    """The tool's exact shape -- a record in out/new PLUS the open-question stamp
    ask_main writes with it -- and a run root whose name carries spaces: the
    stamp must not block its own record, and every path operation must survive
    the spaces."""
    root = tmp_path / "team runs" / "the run"
    r = relay.TeamRelay(str(root), RUN_ID)
    _live_lease(root)
    r.add_agent("api-coder")
    M = r.msg_dir("api-coder")
    q_id = msgdir.write_out(M, "question", {"question": "ok to vendor deps?",
                                            "options": []})
    msgdir.set_open_question(M, q_id, msgdir.main_count(M))   # as ask_main stamps it
    r.poll_once()
    assert r.questions == [{"asker": "%s/api-coder" % RUN_ID,
                            "text": "ok to vendor deps?",
                            "admitted": True, "why": ""}]
    assert (root / "asks" / "new" / "q1.md").exists()
    notes.queue_note(r.inbox("api-coder"), "%s/api-coder" % RUN_ID,
                     "yes, vendor it")
    assert "yes, vendor it" in r.drain("api-coder")


def test_second_open_question_from_one_agent(tmp_path):
    """Two records in one msg dir, the stamp naming the second: the first drops
    as the other's open question (the until-done relay's rule) and the second is
    admitted -- every question, dropped or not, lands in `questions`."""
    root = tmp_path / "run"
    r = relay.TeamRelay(str(root), RUN_ID)
    _live_lease(root)
    r.add_agent("api-coder")
    M = r.msg_dir("api-coder")
    msgdir.write_out(M, "question", {"question": "first?", "options": []})
    q2 = msgdir.write_out(M, "question", {"question": "second?", "options": []})
    msgdir.set_open_question(M, q2, msgdir.main_count(M))
    r.poll_once()
    assert [(q["text"], q["admitted"], q["why"]) for q in r.questions] \
        == [("first?", False, "open_question"), ("second?", True, "")]


def test_report_lists_questions(tmp_path, monkeypatch):
    run, root, repo, fake, r = _make(
        tmp_path, monkeypatch, with_relay=True,
        roles={"team-coder": _coder_done_at(), "team-judge": _JUDGE_QUIET})
    assert run.build() == "ready"
    _live_lease(root)
    _plant_question(r, "api-coder", "may I rename the api module?")
    r.poll_once()
    assert run.relay is r and r.questions[0]["admitted"] is True
    report = finish.write_report(run, outcome="pass", ref="", errors=[])
    text = pathlib.Path(report).read_text(encoding="utf-8")
    section = text.split("## Questions to Claude", 1)[1].split("## Repairs", 1)[0]
    assert "%s/api-coder" % RUN_ID in section       # the asker
    assert "may I rename the api module?" in section  # and its question
    assert "admitted" in section
