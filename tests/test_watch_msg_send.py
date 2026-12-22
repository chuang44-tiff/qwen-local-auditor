"""Phase 3 task 5: the watch page can send (lib/watch_msg.py, spec 11.3).

`send` and `answer` are the page's doors onto queue_main_note: the agent sees an
ordinary main note (the same text the CLI sends -- test_stream_parity.py holds the
renderer still), the page shows up only as "via": "page" on the queued log line and
as one text-free line in page-actions.jsonl. The HTTP half runs against the real
viewer: the POST gate (tests/test_watch_send.py) answers before lib.watch_msg is
ever imported, and every route below rides that gate.

Same home as tests/test_watch.py: the watch dir and the config file live under each
test's tmp_path (the cache home at tmp_path/"cache", the twin of test_notes.py's
note_env), so no test here can write page-actions.jsonl into the real watch dir.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.request

import pytest

from lib import asks, notes, watch, watch_msg
from test_notes import RUN_ID, live_agent, read_log_lines


@pytest.fixture(autouse=True)
def _watch_home(tmp_path, monkeypatch):
    """watch_dir() lives under this test's tmp_path, and no real config file can
    change host/port defaults; a previous test's register() may have set the child
    switch, the owner pid and the run-id stamp into os.environ (register writes them
    directly), so they go -- before the test AND after it: a delenv of a variable
    that was not set records nothing to restore, so what THIS test's register()
    wrote would otherwise leak into the next test file. tests/test_watch.py's
    fixture with one difference: the cache home is tmp_path/"cache", the twin of
    test_notes.py's note_env, because live_agent plants its pointer there."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("QWEN_CONFIG", str(tmp_path / "no-such-config"))
    names = ("QWEN_WATCH_CHILD", "QWEN_WATCH_PARENT", "QWEN_WATCH_ID")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    yield
    for name in names:
        os.environ.pop(name, None)


@pytest.fixture
def ask_run(_watch_home, tmp_path, monkeypatch):
    """An until-done run whose agent asked q1: a live pointer, its inbox, the asks
    half of the layout, and one question_admitted line for the run's own address
    (the ambient QWEN_STREAM of the developer's shell never decides what the test
    sees -- the twin of test_answer_question_cli.py's ask_run)."""
    monkeypatch.delenv("QWEN_STREAM", raising=False)
    run = tmp_path / "run"
    run.mkdir()
    addr, inbox = live_agent(tmp_path / "cache", kind="until-done", run_path=str(run))
    assert asks.init_asks_only(str(run)) is True
    asks.log_event(str(run), "question_admitted", q="q1", asker=addr, id="1-abcdef")
    return addr, inbox, str(run)


def audit_lines():
    """The parsed page-actions.jsonl, oldest first; [] when no audit line exists
    yet. Read from lib/watch.py's own page_actions_path(), never a hand-built one."""
    path = watch.page_actions_path()
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return []
    return [json.loads(raw) for raw in data.decode("utf-8", "replace").splitlines()
            if raw.strip()]


def queued_lines(inbox):
    """The queued lines of the agent's notes.jsonl, in log order."""
    return [rec for rec in read_log_lines(inbox) if rec.get("state") == "queued"]


def new_bodies(inbox):
    """The note bodies still pending in new/, parsed: what the agent will read."""
    out = []
    for name in sorted(os.listdir(os.path.join(str(inbox), notes.NEW))):
        if not notes.NOTE_FILE_RE.fullmatch(name):
            continue
        with open(os.path.join(str(inbox), notes.NEW, name), "rb") as fh:
            out.append(json.loads(fh.read().decode("utf-8")))
    return out


def post(base, path, body, headers):
    """One POST to the live viewer: (status, parsed json) -- urllib raises HTTPError
    for 4xx, and the gate's answers ARE bodies, so the error is read as the answer."""
    req = urllib.request.Request(base + path, data=json.dumps(body).encode("utf-8"),
                                 headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw, status = resp.read(), resp.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    return status, json.loads(raw.decode("utf-8"))


# ---------------------------------------------------------------- the module


def test_send_note_queues_with_via_page_and_audits(ask_run):
    """The page's note lands as a main note -- the queued log line carries the page's
    mark, the note body does not -- and the audit names the action, not the text."""
    addr, inbox, _run = ask_run
    code, obj = watch_msg.send({"address": addr, "kind": "note",
                                "text": "use the csv module"})
    assert code == 200
    assert obj["ok"] is True
    assert notes.NOTE_ID_RE.fullmatch(obj["id"])
    assert obj["state"] == "queued"
    assert obj["answered"] == "q1"           # the page's note took the open ask
    queued = queued_lines(inbox)
    assert len(queued) == 1
    assert queued[0]["id"] == obj["id"]
    assert queued[0]["via"] == "page"
    assert queued[0]["len"] == 18
    assert "text" not in queued[0]           # the log stays text-free too
    lines = audit_lines()
    assert len(lines) == 1
    rec = lines[0]
    assert rec["action"] == "note"
    assert rec["address"] == addr
    assert rec["id"] == obj["id"]
    assert rec["len"] == 18
    assert rec["q"] == "q1"
    assert isinstance(rec["t"], float)


def test_send_ask_kind_ask(ask_run):
    """kind ask is queue_note's kind, not a new shape: the pending body reads as the
    ask the CLI would have queued, and the audit names the action `ask`."""
    addr, inbox, _run = ask_run
    code, obj = watch_msg.send({"address": addr, "kind": "ask",
                                "text": "did you run the tests?"})
    assert code == 200
    bodies = new_bodies(inbox)
    assert len(bodies) == 1
    assert bodies[0]["id"] == obj["id"]
    assert bodies[0]["kind"] == "ask"
    assert bodies[0]["from"] == "main"
    assert "via" not in bodies[0]            # the body never hears of the page
    lines = audit_lines()
    assert len(lines) == 1
    assert lines[0]["action"] == "ask"


def test_send_refusals_map_to_400_and_409(ask_run):
    """A malformed request is the page's fault (400); a note that cannot go out is a
    conflict (409, the ended run's `run not running (it ended)` -- NotesError 3);
    and NOTHING that was refused left an audit line."""
    addr, _inbox, _run = ask_run
    code, obj = watch_msg.send({"address": "nope!", "kind": "note", "text": "hi"})
    assert code == 400 and obj == {"ok": False, "error": "malformed address"}
    code, obj = watch_msg.send({"address": 12345, "kind": "note", "text": "hi"})
    assert code == 400 and obj["error"] == "malformed address"
    code, obj = watch_msg.send({"address": addr, "kind": "share", "text": "hi"})
    assert code == 400 and obj == {"ok": False, "error": "kind must be note or ask"}
    code, obj = watch_msg.send({"address": addr, "text": "hi"})
    assert code == 400 and obj["error"] == "kind must be note or ask"
    code, obj = watch_msg.send({"address": addr, "kind": "note", "text": 5})
    assert code == 400 and obj == {"ok": False, "error": "text must be a string"}
    code, obj = watch_msg.send({"address": addr, "kind": "note", "text": "   "})
    assert code == 400                       # empty after strip: validate_text's own
    assert obj["error"] == "note text is empty after strip"
    # an ended run: the pointer's end set, the same file live_agent planted
    pointer = os.path.join(watch.watch_dir(), "%s.json" % RUN_ID)
    with open(pointer, encoding="utf-8") as fh:
        rec = json.load(fh)
    rec["end"] = time.time()
    with open(pointer, "w", encoding="utf-8") as fh:
        json.dump(rec, fh)
    code, obj = watch_msg.send({"address": addr, "kind": "note", "text": "hi"})
    assert code == 409
    assert obj["ok"] is False and obj["error"].startswith("run not running (it ended)")
    assert audit_lines() == []               # no refusal was ever accepted


def test_answer_route_first_wins_then_409(ask_run):
    """The page answers q1 first; the second answer -- page or CLI, same marker --
    reads `already answered by you at HH:MM` and is refused 409."""
    addr, inbox, _run = ask_run
    code, obj = watch_msg.answer({"address": addr, "q": "q1", "text": "Empty string"})
    assert code == 200 and obj["ok"] is True
    assert obj["answered"] == "q1"
    assert obj["state"] == "queued"
    code, obj = watch_msg.answer({"address": addr, "q": "q1", "text": "Empty string"})
    assert code == 409
    assert obj["ok"] is False
    assert obj["error"].startswith("already answered by you at ")
    assert len(queued_lines(inbox)) == 1     # the refusal queued nothing
    lines = audit_lines()
    assert len(lines) == 1                   # and audited nothing
    assert lines[0]["action"] == "answer"
    assert lines[0]["q"] == "q1"


def test_answer_bad_q_400(ask_run):
    """A q must be the whole marker name: `1` (no q) and a missing q are the page's
    fault, refused before anything is touched."""
    addr, _inbox, _run = ask_run
    for bad in ("1", None):
        code, obj = watch_msg.answer({"address": addr, "q": bad, "text": "an answer"})
        assert code == 400, "%r -> %d" % (bad, code)
        assert obj == {"ok": False, "error": "bad question id"}
    assert audit_lines() == []


def test_send_after_the_cli_took_the_answer_is_plain(ask_run):
    """Losing the first-answer race is not an error: the CLI holds q1's marker, the
    page's plain send still lands (answered None), and its audit line carries no
    "q" key at all -- q rides only when the action names a question."""
    addr, inbox, run = ask_run
    assert asks.take_marker(run, "q1", "main") is True
    code, obj = watch_msg.send({"address": addr, "kind": "note", "text": "plain note"})
    assert code == 200 and obj["ok"] is True
    assert obj["answered"] is None
    queued = queued_lines(inbox)
    assert len(queued) == 1 and queued[0]["via"] == "page"
    lines = audit_lines()
    assert len(lines) == 1
    assert lines[0]["action"] == "note"
    assert "q" not in lines[0]


def test_answer_unadmitted_q_is_409(ask_run):
    """A q nobody admitted is NotesError 3 (unavailable), not a usage error: the
    page gets 409 and the refusal is never audited."""
    addr, _inbox, _run = ask_run
    code, obj = watch_msg.answer({"address": addr, "q": "q7", "text": "answering 7"})
    assert code == 409
    assert obj["ok"] is False
    assert obj["error"] == "no open question q7 for %s" % addr
    assert audit_lines() == []


def test_audit_has_no_text(ask_run):
    """The sentinel the page typed appears in the note (that IS the message) and
    nowhere in the audit file -- the audit is names, never text."""
    addr, _inbox, _run = ask_run
    sentinel = "SENTINEL-p3-7f3a"
    code, obj = watch_msg.send({"address": addr, "kind": "note", "text": sentinel})
    assert code == 200
    data = open(watch.page_actions_path(), "rb").read()
    assert sentinel.encode("utf-8") not in data
    assert b'"' + sentinel.encode("utf-8") + b'"' not in data
    assert len(audit_lines()) == 1           # the line that IS there stays clean


def test_send_survives_an_unwritable_audit(ask_run, monkeypatch, tmp_path):
    """The audit is best effort: the note HAS gone out, so an OSError on the audit
    file (the watch dir path is a plain file here) never turns a 200 into a 500 and
    never retracts the queued note."""
    addr, inbox, _run = ask_run
    blocker = tmp_path / "not-a-dir"
    blocker.write_text("x")
    monkeypatch.setattr(watch, "page_actions_path",
                        lambda: str(blocker / "page-actions.jsonl"))
    code, obj = watch_msg.send({"address": addr, "kind": "note", "text": "audited not"})
    assert code == 200 and obj["ok"] is True
    assert len(queued_lines(inbox)) == 1
    assert queued_lines(inbox)[0]["id"] == obj["id"]


def test_note_text_agent_sees_is_main_header(ask_run):
    """The agent's one text is the ordinary main-note header -- `via` never reaches
    the renderer, so a page note reads exactly like a --send note."""
    addr, inbox, _run = ask_run
    code, obj = watch_msg.send({"address": addr, "kind": "note",
                                "text": "check the failing test first"})
    assert code == 200
    bodies = new_bodies(inbox)
    assert len(bodies) == 1
    rendered = notes.render_note(bodies[0])
    assert rendered.startswith("[Note from main at ")
    assert "page" not in rendered
    assert rendered.endswith("check the failing test first")


def test_send_urgent_queues_and_audits_as_steer(ask_run):
    """Steer now is a note with `urgent` in its body; the audit names it a steer."""
    addr, inbox, _run = ask_run
    code, obj = watch_msg.send({"address": addr, "kind": "note", "urgent": True,
                                "text": "stop, wrong file"})
    assert code == 200, obj
    assert obj["ok"] is True and obj["state"] == "queued"
    bodies = new_bodies(inbox)
    assert [b["id"] for b in bodies] == [obj["id"]]
    assert bodies[0]["urgent"] is True
    lines = audit_lines()
    assert [rec["action"] for rec in lines] == ["steer"]
    assert lines[0]["len"] == 16
    assert "stop, wrong file" not in json.dumps(lines)


def test_send_urgent_false_is_a_plain_note(ask_run):
    addr, inbox, _run = ask_run
    code, _obj = watch_msg.send({"address": addr, "kind": "note", "urgent": False,
                                 "text": "use tabs"})
    assert code == 200
    body, = new_bodies(inbox)
    assert body["kind"] == "note" and "urgent" not in body
    assert [rec["action"] for rec in audit_lines()] == ["note"]


def test_send_urgent_refusals(ask_run, monkeypatch):
    """Only a note steers, `urgent` is a boolean, and the cap is the server's to
    refuse; nothing refused is queued or audited."""
    addr, inbox, _run = ask_run
    monkeypatch.delenv("QWEN_STEER_MAX", raising=False)
    code, obj = watch_msg.send({"address": addr, "kind": "ask", "urgent": True,
                                "text": "hi"})
    assert code == 400 and obj == {"ok": False, "error": "only a note can steer now"}
    for bad in ("yes", 1, None):
        code, obj = watch_msg.send({"address": addr, "kind": "note", "urgent": bad,
                                    "text": "hi"})
        assert code == 400, bad
        assert obj == {"ok": False, "error": "urgent must be true or false"}
    assert new_bodies(inbox) == [] and audit_lines() == []
    for n in range(5):
        notes.queue_note(str(inbox), addr, "steer %d" % n, urgent=True)
    code, obj = watch_msg.send({"address": addr, "kind": "note", "urgent": True,
                                "text": "one too many"})
    assert code == 400
    assert obj == {"ok": False,
                   "error": "steer limit reached: 5 of 5 used in this run"}
    assert len(queued_lines(inbox)) == 5 and len(new_bodies(inbox)) == 5
    assert audit_lines() == []


# ---------------------------------------------------------------- the HTTP routes


def test_routes_through_http_with_key(ask_run, monkeypatch):
    """The real viewer, gated the way tests/test_watch_send.py gates it: with the
    send key the routes answer, without it the POST gate answers 403 and nothing
    is queued; /api/answer rides the same first-answer-wins marker the module
    tests drove in-process. QWEN_WATCH_KEY=always keeps this on the KEY path:
    a loopback request under the default `local` would ride the localhost rule
    and the keyless POST would answer 200, not the 403 under test."""
    monkeypatch.setenv("QWEN_WATCH_KEY", "always")
    addr, inbox, _run = ask_run
    key = watch.send_key(create=True)
    httpd = watch.make_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    thread = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    base = "http://127.0.0.1:%d" % port
    try:
        hdrs = {"Content-Type": "application/json", watch.KEY_HEADER: key}
        status, obj = post(base, "/api/send",
                           {"address": addr, "kind": "note", "text": "via http"}, hdrs)
        assert status == 200, obj
        assert obj["ok"] is True and obj["state"] == "queued"
        assert notes.NOTE_ID_RE.fullmatch(obj["id"])
        assert os.path.isfile(os.path.join(str(inbox), notes.NEW,
                                           "%s.json" % obj["id"]))
        before = sorted(os.listdir(os.path.join(str(inbox), notes.NEW)))
        status, obj = post(base, "/api/send",
                           {"address": addr, "kind": "note", "text": "no key"},
                           {"Content-Type": "application/json"})
        assert status == 403
        assert obj == {"ok": False, "error": "read-only"}
        assert sorted(os.listdir(os.path.join(str(inbox), notes.NEW))) == before
        # steer now is behind the same two checks: no key, or a foreign origin
        steer = {"address": addr, "kind": "note", "urgent": True, "text": "stop"}
        status, obj = post(base, "/api/send", steer,
                           {"Content-Type": "application/json"})
        assert status == 403 and obj == {"ok": False, "error": "read-only"}
        status, obj = post(base, "/api/send", steer,
                           dict(hdrs, Origin="http://evil.example"))
        assert status == 403 and obj == {"ok": False, "error": "origin"}
        assert sorted(os.listdir(os.path.join(str(inbox), notes.NEW))) == before
        # an empty dict body is a real body (not the gate's None): it reaches the
        # module and answers 400, and still queues nothing
        status, obj = post(base, "/api/send", {}, hdrs)
        assert status == 400
        assert obj == {"ok": False, "error": "malformed address"}
        assert sorted(os.listdir(os.path.join(str(inbox), notes.NEW))) == before
        # the plain send above took q1's marker (by: page), so the page's own
        # answer to q1 is the second answerer: 409 accordingly
        a_status, a_obj = post(base, "/api/answer",
                               {"address": addr, "q": "q1", "text": "the page answer"},
                               hdrs)
        assert a_status in (200, 409), a_obj
        if a_status == 409:
            assert a_obj["error"].startswith("already answered by you at ")
        else:
            assert a_obj["answered"] == "q1"
            s2, o2 = post(base, "/api/answer",
                          {"address": addr, "q": "q1", "text": "again"}, hdrs)
            assert s2 == 409
            assert o2["error"].startswith("already answered by you at ")
        # the audit rode every ACCEPTED action and none of the refused ones
        expected = ["note", "answer"] if a_status == 200 else ["note"]
        assert [rec["action"] for rec in audit_lines()] == expected
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)
