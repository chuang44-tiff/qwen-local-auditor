"""--answer-question (phase 3, spec 11.3): queue_main_note is the ONE door a
main-session note goes through, and first-answer-wins decides who answers an
agent's open ask_main question.

Group A drives the module in-process (conftest puts skill/local-auditor on
sys.path) and the CLI as a child, exactly the way test_notes.py does; one test
drives qwen-agent.sh itself, the way test_ask_cli.py does. The agent-facing text
must not change with any of this: test_stream_parity.py and test_notes_render.py
hold the renderer still.
"""
import json
import os
import re
import subprocess
import time

import pytest

from lib import asks, notes
from test_cli import AGENT, BASH, posix
from test_notes import RUN_ID, env_for, live_agent, read_log_lines, run_cli


@pytest.fixture
def note_env(tmp_path, monkeypatch):
    """One watch dir for both halves (test_notes.py's twin): the in-process lib and
    the CLI child resolve pointers and inboxes under this test's cache home."""
    cache = tmp_path / "cache"
    monkeypatch.setenv("XDG_CACHE_HOME", str(cache))
    monkeypatch.setenv("QWEN_CONFIG", str(tmp_path / "no-config"))
    return cache, env_for(tmp_path)


@pytest.fixture
def ask_run(note_env, tmp_path, monkeypatch):
    """An until-done run whose agent asked q1: a live pointer, its inbox, the asks
    half of the layout, and one question_admitted line for the run's own address
    (the ambient QWEN_STREAM of the developer's shell never decides what the test
    sees -- the twin of test_answer_marker.py's make_run)."""
    cache, env = note_env
    monkeypatch.delenv("QWEN_STREAM", raising=False)
    run = tmp_path / "run"
    run.mkdir()
    addr, inbox = live_agent(cache, kind="until-done", run_path=str(run))
    assert asks.init_asks_only(str(run)) is True
    asks.log_event(str(run), "question_admitted", q="q1", asker=addr, id="1-abcdef")
    return addr, inbox, str(run), env


def launcher_env(tmp_path, extra=None):
    """A launcher child env built from scratch (test_ask_cli.py's twin): no
    developer QWEN_*/CLAUDE_*/ANTHROPIC_* setting leaks in, and the watch home is
    this test's own cache dir."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("QWEN_", "CLAUDE_", "ANTHROPIC_"))}
    env["QWEN_CONFIG"] = posix(tmp_path / "no-such-config")
    env["QWEN_NO_NOTICE"] = "1"
    env["QWEN_DEPTH"] = "shallow"
    env["QWEN_WATCH"] = "0"
    env["QWEN_WATCH_NOSERVE"] = "1"
    env["QA_SUPERVISED"] = "0"
    env["XDG_CACHE_HOME"] = posix(tmp_path / "cache")
    env["PYTHONIOENCODING"] = "utf-8"
    env.update(extra or {})
    return env


def launcher(tmp_path, env, *args, timeout=90):
    """qwen-agent itself, run as the main session would run it."""
    return subprocess.run([BASH, posix(AGENT), *[str(a) for a in args]], env=env,
                          capture_output=True, encoding="utf-8", errors="replace",
                          cwd=str(tmp_path), timeout=timeout)


# ------------------------------------------------------------------ the door


def test_via_only_on_queued_log_line(ask_run):
    """The page's mark rides the log line, never the body: what the agent reads
    must be identical to a CLI send."""
    addr, inbox, _run, _env = ask_run
    res = notes.queue_main_note(addr, "hi", via="page")
    queued = [rec for rec in read_log_lines(inbox) if rec["state"] == "queued"]
    assert len(queued) == 1
    assert queued[0]["id"] == res["id"]
    assert queued[0]["via"] == "page"
    with open(os.path.join(str(inbox), notes.NEW, "%s.json" % res["id"]),
              encoding="utf-8") as fh:
        body = json.load(fh)
    assert "via" not in body
    assert body["text"] == "hi" and body["kind"] == "note"


# ---------------------------------------------------- plain sends and the marker


def test_plain_send_takes_open_question_marker(ask_run, tmp_path):
    """The first note to an asker with an open question IS the answer: the CLI
    send takes the marker and the note id rides it."""
    addr, _inbox, run, env = ask_run
    res = run_cli(env, tmp_path, ["send", addr, "use None"])
    assert res.returncode == 0, res.stderr
    note_id = res.stdout.strip()
    marker = asks.read_marker(run, "q1")
    assert marker is not None
    assert marker["state"] == "sent" and marker["by"] == "main"
    assert marker["note"] == note_id
    assert asks.open_questions(run, addr) == []


def test_plain_send_after_marker_still_queues(ask_run, tmp_path):
    """Losing the race is not an error: with the page holding q1's marker, a CLI
    send still queues -- as a plain note, with the page's marker untouched."""
    addr, inbox, run, env = ask_run
    assert asks.take_marker(run, "q1", "page")
    page = notes.queue_main_note(addr, "the page answer", via="page")
    asks.finish_marker(run, "q1", page["id"])
    res = run_cli(env, tmp_path, ["send", addr, "late from main"])
    assert res.returncode == 0, res.stderr
    queued = [rec for rec in read_log_lines(inbox) if rec["state"] == "queued"]
    assert len(queued) == 2
    assert queued[1]["id"] == res.stdout.strip()
    assert "via" not in queued[1]
    marker = asks.read_marker(run, "q1")
    assert marker["state"] == "sent" and marker["by"] == "page"
    assert marker["note"] == page["id"]


@pytest.mark.parametrize("side", ["1", "0"])
def test_ask_never_takes_the_marker(ask_run, monkeypatch, side):
    """A question about the run is not the answer to the agent's question, with
    the side lane on or off: the marker stays free."""
    addr, _inbox, run, _env = ask_run
    monkeypatch.setenv("QWEN_SIDE_ASK", side)
    res = notes.queue_main_note(addr, "how far?", kind="ask")
    assert res["answered"] is None
    assert asks.read_marker(run, "q1") is None
    assert asks.open_questions(run, addr) == ["q1"]


@pytest.mark.parametrize("urgent", [False, True])
def test_note_after_an_ask_still_takes_the_marker(ask_run, monkeypatch, urgent):
    addr, _inbox, run, _env = ask_run
    monkeypatch.delenv("QWEN_STEER_MAX", raising=False)
    notes.queue_main_note(addr, "how far?", kind="ask")
    res = notes.queue_main_note(addr, "use None", urgent=urgent)
    assert res["answered"] == "q1"
    marker = asks.read_marker(run, "q1")
    assert marker["state"] == "sent" and marker["by"] == "main"
    assert marker["note"] == res["id"]


# -------------------------------------------------------------- answer-question


def test_answer_question_queues_and_marks_sent(ask_run, tmp_path):
    addr, inbox, run, env = ask_run
    res = run_cli(env, tmp_path, ["answer-question", addr, "q1", "Empty string"])
    assert res.returncode == 0, res.stderr
    note_id = res.stdout.strip()
    assert notes.NOTE_ID_RE.fullmatch(note_id)
    marker = asks.read_marker(run, "q1")
    assert marker is not None
    assert marker["state"] == "sent" and marker["by"] == "main"
    assert marker["note"] == note_id
    queued = [rec for rec in read_log_lines(inbox) if rec["state"] == "queued"]
    assert len(queued) == 1 and queued[0]["id"] == note_id
    assert "via" not in queued[0]                       # the CLI is main, not page


def test_answer_question_wait_reports_the_outcome(ask_run, tmp_path):
    """--wait is answer-question's own line of code (cmd_answer_question): the id
    prints first, the outcome line follows -- 'still queued' and 10 while nobody
    drains, and the marker says sent all the same."""
    addr, _inbox, run, env = ask_run
    res = run_cli(env, tmp_path, ["answer-question", addr, "q1", "--wait", "1",
                                  "answer text"])
    assert res.returncode == 10, res.stdout + res.stderr
    lines = res.stdout.splitlines()
    assert len(lines) == 2, res.stdout
    assert notes.NOTE_ID_RE.fullmatch(lines[0])
    assert lines[1] == "still queued"
    marker = asks.read_marker(run, "q1")
    assert marker["state"] == "sent" and marker["note"] == lines[0]


def test_answer_question_loses_race_exit_13(ask_run, tmp_path):
    """The page took the marker first: exit 13, the named answerer on stderr,
    and no note queued at all."""
    addr, inbox, run, env = ask_run
    assert asks.take_marker(run, "q1", "page")
    res = run_cli(env, tmp_path, ["answer-question", addr, "q1", "x"])
    assert res.returncode == 13, res.stdout + res.stderr
    assert "already answered by you at " in res.stderr
    assert read_log_lines(inbox) == []
    assert os.listdir(os.path.join(str(inbox), notes.NEW)) == []


def test_answer_question_unknown_q_exit_3(ask_run, tmp_path):
    """A q nobody admitted -- and a question ANOTHER address asked -- is
    unavailable, not answered: exit 3."""
    addr, _inbox, run, env = ask_run
    asks.log_event(run, "question_admitted", q="q2",
                   asker="%s/beta" % RUN_ID, id="2-abcdef")
    res = run_cli(env, tmp_path, ["answer-question", addr, "q9", "x"])
    assert res.returncode == 3, res.stderr
    assert "no open question q9" in res.stderr
    res2 = run_cli(env, tmp_path, ["answer-question", addr, "q2", "x"])
    assert res2.returncode == 3, res2.stderr
    assert "no open question q2" in res2.stderr


def test_answer_question_bad_q_exit_2(ask_run, tmp_path):
    """9 is not a question name, and a bare address is too few tokens: both are
    the usage line, exit 2."""
    addr, _inbox, _run, env = ask_run
    r1 = run_cli(env, tmp_path, ["answer-question", addr, "9", "x"])
    assert r1.returncode == 2, r1.stdout + r1.stderr
    assert "usage: qwen-agent --answer-question" in r1.stderr
    r2 = run_cli(env, tmp_path, ["answer-question", addr])
    assert r2.returncode == 2, r2.stdout + r2.stderr


def test_marker_released_when_queue_fails(ask_run, monkeypatch):
    """A note that never landed answers nothing: the taken marker goes back, and
    the question is open again."""
    addr, _inbox, run, _env = ask_run

    def boom(*args, **kwargs):
        raise notes.NotesError("inbox closed", 3)

    monkeypatch.setattr(notes, "queue_note", boom)
    with pytest.raises(notes.NotesError) as excinfo:
        notes.queue_main_note(addr, "x", answer_q="q1")
    assert excinfo.value.code == 3
    assert asks.read_marker(run, "q1") is None
    assert asks.open_questions(run, addr) == ["q1"]


def test_finish_marker_failure_still_returns_the_note(ask_run, monkeypatch):
    """The note is the fact, the marker is bookkeeping: a finish_marker that
    raises AFTER the note landed never fails the sender -- the door still
    returns the dict with the note id and the note sits in the inbox, and the
    marker left "claimed" simply goes stale on its own (11.3)."""
    addr, inbox, _run, _env = ask_run

    def boom(*args, **kwargs):
        raise OSError("answered/ refuses the rewrite")

    monkeypatch.setattr(asks, "finish_marker", boom)
    res = notes.queue_main_note(addr, "the answer", answer_q="q1")
    assert isinstance(res, dict) and notes.NOTE_ID_RE.fullmatch(res["id"])
    assert res["answered"] == "q1"
    assert os.path.lexists(os.path.join(str(inbox), notes.NEW, "%s.json" % res["id"]))
    queued = [rec for rec in read_log_lines(inbox) if rec["state"] == "queued"]
    assert len(queued) == 1 and queued[0]["id"] == res["id"]


def test_queue_crash_releases_marker_and_the_run_resumes(ask_run, monkeypatch):
    """The interrupted sender: a signal landing between the take and the queue
    releases the marker (except BaseException, not just NotesError), and the
    retried answer after the crash goes through."""
    addr, _inbox, run, _env = ask_run

    def boom(*args, **kwargs):
        raise KeyboardInterrupt

    real_queue = notes.queue_note
    monkeypatch.setattr(notes, "queue_note", boom)
    with pytest.raises(KeyboardInterrupt):
        notes.queue_main_note(addr, "x", answer_q="q1")
    assert asks.read_marker(run, "q1") is None
    notes.queue_note = real_queue                # restore directly: monkeypatch
                                                 # .undo() would tear down the
                                                 # fixture's own env patches too
    res = notes.queue_main_note(addr, "the real answer", answer_q="q1")
    assert res["answered"] == "q1"
    assert asks.read_marker(run, "q1")["state"] == "sent"


def test_stale_claim_from_a_dead_taker_is_taken_over(ask_run):
    """The resumed run's first answer: a claimed marker whose holder died
    (older than MARKER_STALE) answers to nobody -- answer_q takes it over."""
    addr, _inbox, run, _env = ask_run
    answered = os.path.join(run, asks.ASKS_DIR, asks.ANSWERED_DIR)
    os.makedirs(answered, mode=notes.DIR_MODE, exist_ok=True)
    stale = json.dumps({"state": "claimed", "by": "page",
                        "t": time.time() - 2 * asks.MARKER_STALE,
                        "note": None}).encode("utf-8")
    with open(os.path.join(answered, "q1"), "wb") as fh:
        fh.write(stale)
    assert asks.read_marker(run, "q1") is None          # dead: not an answer
    res = notes.queue_main_note(addr, "late answer", answer_q="q1")
    assert res["answered"] == "q1"
    marker = asks.read_marker(run, "q1")
    assert marker["state"] == "sent" and marker["by"] == "main"
    assert marker["note"] == res["id"]


def test_second_answer_is_13_from_main_too(ask_run):
    """The CLI losing to the CLI reads the other way: `already answered by
    main`, and the second call queues nothing."""
    addr, inbox, _run, _env = ask_run
    first = notes.queue_main_note(addr, "the answer", answer_q="q1")
    assert first["answered"] == "q1"
    with pytest.raises(notes.NotesError) as excinfo:
        notes.queue_main_note(addr, "too late", answer_q="q1")
    assert excinfo.value.code == 13
    assert str(excinfo.value).startswith("already answered by main at ")
    assert len([rec for rec in read_log_lines(inbox) if rec["state"] == "queued"]) == 1


def test_bad_text_never_touches_a_marker(ask_run, tmp_path):
    """validate_text comes first: an empty or oversized answer is a usage 2 with
    the question still open -- claimed and sent markers are both a step we never
    reached."""
    addr, _inbox, run, env = ask_run
    with pytest.raises(notes.NotesError) as excinfo:
        notes.queue_main_note(addr, "   ", answer_q="q1")
    assert excinfo.value.code == 2
    res = run_cli(env, tmp_path, ["answer-question", addr, "q1", "x" * 8001])
    assert res.returncode == 2, res.stdout + res.stderr
    assert "note text is" in res.stderr
    res2 = run_cli(env, tmp_path, ["answer-question", addr, "q1", "-f", "-"],
                   input="")
    assert res2.returncode == 2, res2.stdout + res2.stderr
    assert asks.read_marker(run, "q1") is None
    assert asks.open_questions(run, addr) == ["q1"]


def test_non_utf8_text_rides_the_send_path(ask_run, tmp_path):
    """Non-UTF-8 bytes the two ways they arrive: -f decodes them leniently
    (_read_text_source's errors="replace"), so the answer lands and takes the
    marker; raw argv bytes reach validate_text as lone surrogates -- that is
    --send's own pre-existing fate, and queue_main_note validates before any
    marker is touched -- so answer-question must share it exactly, marker
    untouched."""
    addr, inbox, run, env = ask_run
    src = tmp_path / "answer.txt"
    src.write_bytes(b"caf\xe9 and \xff\xfe bad bytes\n")
    res = run_cli(env, tmp_path, ["answer-question", addr, "q1", "-f", str(src)])
    assert res.returncode == 0, res.stderr
    marker = asks.read_marker(run, "q1")
    assert marker["state"] == "sent" and marker["note"] == res.stdout.strip()
    with open(os.path.join(str(inbox), notes.NEW, "%s.json" % res.stdout.strip()),
              "rb") as fh:
        raw = fh.read()
    assert b"caf" in raw and b"\xff" not in raw          # replaced, never raw
    if os.name != "nt":        # raw argv bytes are posix only: Windows argv is text
        bad = b"\xff\xfe bad"
        r_send = run_cli(env, tmp_path, ["send", addr, bad])
        r_q = run_cli(env, tmp_path, ["answer-question", addr, "q1", bad])
        assert r_send.returncode == r_q.returncode != 0  # the same shared refusal
        assert asks.read_marker(run, "q1")["note"] == res.stdout.strip()


def test_run_path_with_spaces(note_env, tmp_path, monkeypatch):
    """A run folder under a path with spaces: every marker path is a plain join
    and the CLI child reads run_path from the pointer verbatim."""
    cache, env = note_env
    monkeypatch.delenv("QWEN_STREAM", raising=False)
    run = tmp_path / "a run dir" / "run"
    run.mkdir(parents=True)
    addr, _inbox = live_agent(cache, kind="until-done", run_path=str(run))
    assert asks.init_asks_only(str(run)) is True
    asks.log_event(str(run), "question_admitted", q="q1", asker=addr, id="1-abcdef")
    res = run_cli(env, tmp_path, ["answer-question", addr, "q1", "spaced answer"])
    assert res.returncode == 0, res.stderr
    marker = asks.read_marker(str(run), "q1")
    assert marker["state"] == "sent" and marker["by"] == "main"
    assert marker["note"] == res.stdout.strip()


def test_single_shot_has_no_marker_logic(note_env):
    """A single-shot agent has no asks folder: plain notes queue as always and
    an answer_q has nothing to answer (3), with no marker logic run at all."""
    cache, _env = note_env
    addr, _inbox = live_agent(cache)                     # kind "agent"
    assert addr == RUN_ID
    res = notes.queue_main_note(addr, "hello")
    assert res["answered"] is None
    with pytest.raises(notes.NotesError) as excinfo:
        notes.queue_main_note(addr, "hello", answer_q="q1")
    assert excinfo.value.code == 3


# ---------------------------------------------------------------------- --notes


def test_notes_shows_page_rows(ask_run, tmp_path):
    """The log's via is what --notes reads: a page row carries (page) before the
    preview, a CLI row never does."""
    addr, _inbox, _run, env = ask_run
    page = notes.queue_main_note(addr, "from the page", via="page")
    plain = notes.queue_main_note(addr, "from the CLI")
    res = run_cli(env, tmp_path, ["notes", addr])
    assert res.returncode == 0, res.stderr
    lines = res.stdout.splitlines()
    assert len(lines) == 2
    page_row = next(ln for ln in lines if page["id"] in ln)
    plain_row = next(ln for ln in lines if plain["id"] in ln)
    assert "  (page) " in page_row
    assert "(page)" not in plain_row


# ---------------------------------------------------------------- the launcher


def test_sh_dispatch_and_help_list_answer_question(tmp_path):
    env = launcher_env(tmp_path)
    h = launcher(tmp_path, env, "--help")
    assert h.returncode == 0, h.stderr
    assert re.search(r"^\s*--answer-question ADDRESS qN\s", h.stdout,
                     re.M), "--answer-question not in --help"
    r = launcher(tmp_path, env, "--answer-question")     # the takeover, verbatim
    assert r.returncode == 2, r.stdout + r.stderr        # notes.py: ADDRESS qN both
