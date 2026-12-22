"""Phase 3 task 6: the watch page can read one agent's message thread
(lib/watch_msg.thread, spec 11.3).

The thread collects, oldest first, what main and the page sent the agent (notes
and asks with their delivery state and sender), the agent's replies, the findings
it shared and the shares it received, and its ask_main questions (open, answered
by whom, or dropped). Served at GET /api/thread/<address> behind the send key --
the items carry message text, so the read rides the POST's gate.

The read path never calls notes.resolve_address (it folds the whole events file
uncached on every call) and never writes anything. States are driven the way the
driver and the CLI drive them: queue_note, then move_note + log_note; replies
with msgdir.publish_reply; findings with msgdir.findings_append; questions with
asks.log_event and the taken record the relay left behind.

Same home as tests/test_watch_msg_send.py: the watch dir and the registry live
under each test's tmp_path (the twin of test_notes.py's note_env), so no test
here can touch the real watch dir.
"""
import builtins
import json
import os
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from lib import asks, msgdir, notes, watch, watch_msg
from test_notes import RUN_ID, dead_pid, live_agent, swarm_run, write_pointer


@pytest.fixture(autouse=True)
def _watch_home(tmp_path, monkeypatch):
    """watch_dir() lives under this test's tmp_path, the developer's own config
    file and every QWEN_WATCH_* switch are out, and so is QWEN_STREAM:
    asks.init_asks_only reads it, and no inherited "0" may decide what the test
    sees (the twin of test_watch_msg_send.py's fixture and ask_run)."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.delenv("QWEN_CONFIG", raising=False)
    for name in [n for n in os.environ if n.startswith("QWEN_WATCH_")]:
        monkeypatch.delenv(name, raising=False)
    monkeypatch.delenv("QWEN_STREAM", raising=False)


# ---------------------------------------------------------------- helpers

def deliver(inbox, note_id, to_addr, sender="main", reason="stream"):
    """The driver's delivery by hand, the way take_pending does it (spec 4.2):
    move_note new/ -> delivered/, then ONE delivered line on the log."""
    box = str(inbox)
    text_len = len(notes.note_text(box, note_id))
    src = os.path.join(box, notes.NEW, "%s.json" % note_id)
    dst = os.path.join(box, notes.DELIVERED, "%s.json" % note_id)
    assert notes.move_note(src, dst)
    notes.log_note(box, note_id, to_addr, sender, "delivered", reason=reason,
                   text_len=text_len)


def append_jsonl(path, rec):
    """One hand-written jsonl line: here the test is the relay, appending the
    share_queued lines that name who received a finding."""
    path = str(path)
    parent = os.path.dirname(path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(path, "ab") as fh:
        fh.write((json.dumps(rec) + "\n").encode("utf-8"))


def item_by_key(res, key):
    """The one item with that key, or a failed assert naming what came back."""
    hits = [it for it in res["items"] if it["key"] == key]
    assert len(hits) == 1, "%s not alone in %r" % (key, [it["key"] for it in res["items"]])
    return hits[0]


def get(url, headers=None):
    """One GET to the live viewer: (status, parsed json or raw bytes) -- urllib
    raises HTTPError for 4xx and the answer IS the body (the 404 one is text)."""
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            raw, status = resp.read(), resp.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    try:
        return status, json.loads(raw.decode("utf-8"))
    except ValueError:
        return status, raw


# ---------------------------------------------------------------- the module

def test_thread_notes_with_states_and_via(tmp_path):
    """One CLI note delivered and one page note queued read back with their
    states and their senders -- and the harness note is not part of the
    conversation."""
    addr, inbox = live_agent(tmp_path / "cache")
    id1 = notes.queue_note(str(inbox), addr, "run the tests first")
    deliver(inbox, id1, addr)
    id2 = notes.queue_note(str(inbox), addr, "use the csv module", via="page")
    notes.queue_note(str(inbox), addr, "round two starts now",
                     sender="harness", kind="harness")
    res = watch_msg.thread(addr, time.time())
    assert [it["key"] for it in res["items"]] == ["note:%s" % id1,
                                                  "note:%s" % id2]
    a, b = res["items"]
    assert a["who"] == "main" and a["state"] == "delivered"
    assert a["reason"] == "stream"                 # the delivered line's reason
    assert isinstance(a["t"], float) and isinstance(a["state_t"], float)
    assert a["state_t"] >= a["t"]                  # state_t is the LAST line's t
    assert b["who"] == "you" and b["state"] == "queued"
    assert b["reason"] is None
    assert res["total"] == 2                       # the harness note reads as nothing
    assert res["running"] is True and res["can_send"] is True
    assert res["why"] is None and res["inbox"] is True


def test_thread_ask_with_reply_and_waiting_and_ended(tmp_path):
    """An ask answered in the msg dir is `answered` and carries its reply item
    after it; one unanswered is `waiting` while the agent runs and `ended` once
    its inbox closes."""
    addr, inbox = live_agent(tmp_path / "cache")
    msg = watch_msg.agent_paths(addr)["msg"]
    msgdir.init_msgdir(msg)
    id_a = notes.queue_note(str(inbox), addr, "is the parser fixed?", kind="ask")
    deliver(inbox, id_a, addr)
    id_b = notes.queue_note(str(inbox), addr, "did the suite go green?", kind="ask")
    assert msgdir.publish_reply(msg, id_a, "yes: 42 passed")
    res = watch_msg.thread(addr, time.time())
    keys = [it["key"] for it in res["items"]]
    assert keys == ["ask:%s" % id_a, "ask:%s" % id_b, "reply:%s" % id_a]
    by_id = {it["id"]: it for it in res["items"] if it["kind"] == "ask"}
    assert by_id[id_a]["reply"] == "answered"
    assert by_id[id_b]["reply"] == "waiting"       # running, inbox open, no reply
    r = item_by_key(res, "reply:%s" % id_a)
    assert r["kind"] == "reply" and r["reply_to"] == id_a
    assert r["who"] == "agent" and r["text"] == "yes: 42 passed"
    notes.close_inbox(str(inbox), "run_end")
    res2 = watch_msg.thread(addr, time.time())
    by_id2 = {it["id"]: it for it in res2["items"] if it["kind"] == "ask"}
    assert by_id2[id_b]["reply"] == "ended"        # nobody can answer it now
    assert by_id2[id_a]["reply"] == "answered"     # the reply that landed stands


def test_thread_shares_out_and_in(tmp_path):
    """A swarm unit's side of the relay: the findings it shared come back with
    the receivers the relay's share_queued lines name, and the share notes its
    siblings sent it read as share_in items named by their sender."""
    cache = tmp_path / "cache"
    run = swarm_run(tmp_path)                       # alpha running, beta cached
    write_pointer(cache, RUN_ID, kind="swarm", run_path=str(run))
    addr = RUN_ID + "/alpha"
    inbox = run / "inbox" / "alpha"
    notes.init_inbox(str(inbox))
    fid = notes.new_note_id()
    msgdir.findings_append(str(run), "p1", {"id": fid, "sender": "alpha",
                                            "role": "prober",
                                            "t": round(time.time(), 3),
                                            "text": "the tie is in the tokenizer",
                                            "paths": ["src/tok.py"]})
    for receiver in ("beta", "gamma"):
        append_jsonl(run / "msg" / "relay.jsonl",
                     {"t": round(time.time(), 3), "ev": "share_queued",
                      "unit": "alpha", "to": receiver, "finding": fid, "pid": "p1"})
    # noise that must NOT reach alpha's thread: another unit's finding, and a
    # dropped attempt at THIS finding (only share_queued lines name receivers)
    fb = notes.new_note_id()
    msgdir.findings_append(str(run), "p1", {"id": fb, "sender": "beta",
                                            "role": "prober",
                                            "t": round(time.time(), 3),
                                            "text": "beta's own finding",
                                            "paths": []})
    append_jsonl(run / "msg" / "relay.jsonl",
                 {"t": round(time.time(), 3), "ev": "share_dropped",
                  "unit": "beta", "to": "delta", "finding": fid, "pid": "p1"})
    append_jsonl(run / "msg" / "relay.jsonl",
                 {"t": round(time.time(), 3), "ev": "share_queued",
                  "unit": "beta", "to": "gamma", "finding": fb, "pid": "p1"})
    sid = notes.queue_note(str(inbox), addr, "beta found the flake",
                           sender="unit beta", kind="share", role="prober",
                           paths=["src/f.py"])
    res = watch_msg.thread(addr, time.time())
    out = item_by_key(res, "share_out:%s" % fid)
    assert out["kind"] == "share_out" and out["who"] == "alpha"
    assert out["id"] == fid
    assert out["to"] == ["beta", "gamma"]          # sorted unique share_queued
    # receivers only (the dropped attempt's "delta" is no receiver)
    assert out["text"] == "the tie is in the tokenizer"
    outs = [it for it in res["items"] if it["kind"] == "share_out"]
    assert [it["id"] for it in outs] == [fid]      # beta's own finding is not
    # listed in alpha's thread (the sender filter)
    in_ = item_by_key(res, "share_in:%s" % sid)
    assert in_["kind"] == "share_in" and in_["who"] == "beta"
    assert in_["text"] == "beta found the flake" and in_["state"] == "queued"
    assert res["running"] is True                  # the fold says alpha runs


def test_thread_questions_open_answered_dropped(tmp_path):
    """The asker's three fortunes: an admitted question nobody answered is
    `open` (its text and options off the taken record the relay moved aside),
    one whose marker flipped to sent by the page is `answered`/`by you` -- and
    the answering note carries the q -- and a dropped one is `dropped` with its
    reason and no q."""
    run = tmp_path / "run"
    run.mkdir()
    addr, inbox = live_agent(tmp_path / "cache", kind="until-done", run_path=str(run))
    assert asks.init_asks_only(str(run)) is True
    msg = watch_msg.agent_paths(addr)["msg"]
    msgdir.init_msgdir(msg)
    taken = os.path.join(msg, msgdir.OUT_DIR, msgdir.TAKEN)

    def record(rid, question, options):
        body = {"id": rid, "t": round(time.time(), 3), "kind": "question",
                "question": question, "options": options}
        with open(os.path.join(taken, "%s.json" % rid), "w", encoding="utf-8") as fh:
            json.dump(body, fh)

    rid1 = notes.new_note_id()
    record(rid1, "which csv library?", ["csv", "pandas"])
    asks.log_event(str(run), "question_admitted", q="q1", asker=addr, id=rid1)
    rid2 = notes.new_note_id()
    record(rid2, "go with sqlite?", ["yes", "no"])
    asks.log_event(str(run), "question_admitted", q="q2", asker=addr, id=rid2)
    answer_id = notes.queue_note(str(inbox), addr, "sqlite, no contest")
    assert asks.take_marker(str(run), "q2", "page") is True
    asks.finish_marker(str(run), "q2", answer_id)
    rid3 = notes.new_note_id()
    asks.log_event(str(run), "question_dropped", reason="run_limit",
                   asker=addr, id=rid3)
    # and a third, answered by the CLI this time (the marker's by is "main")
    rid4 = notes.new_note_id()
    record(rid4, "release now?", ["yes"])
    asks.log_event(str(run), "question_admitted", q="q3", asker=addr, id=rid4)
    cli_answer_id = notes.queue_note(str(inbox), addr, "ship it")
    assert asks.take_marker(str(run), "q3", "main") is True
    asks.finish_marker(str(run), "q3", cli_answer_id)
    # a question admitted for ANOTHER asker: the thread is only this agent's
    rid_foreign = notes.new_note_id()
    record(rid_foreign, "not your question", ["no"])
    asks.log_event(str(run), "question_admitted", q="q4",
                   asker="0123456789ab", id=rid_foreign)
    res = watch_msg.thread(addr, time.time())
    q1 = item_by_key(res, "question:%s" % rid1)
    assert q1["q"] == "q1" and q1["qstate"] == "open"   # running, nobody answered
    assert q1["text"] == "which csv library?"           # from the taken record
    assert q1["options"] == ["csv", "pandas"]
    assert q1["by"] is None and q1["at"] is None
    q2 = item_by_key(res, "question:%s" % rid2)
    assert q2["q"] == "q2" and q2["qstate"] == "answered"
    assert q2["by"] == "you"                           # the marker was page's
    assert isinstance(q2["at"], float)
    q3 = item_by_key(res, "question:%s" % rid3)
    assert q3["qstate"] == "dropped" and q3["reason"] == "run_limit"
    assert q3["q"] is None                             # a drop never named a q
    assert q3["text"] == "" and q3["options"] == []    # no record behind it
    note = item_by_key(res, "note:%s" % answer_id)
    assert note["answers"] == "q2"                     # the sent marker's note id
    q_main = item_by_key(res, "question:%s" % rid4)    # the marker the CLI held
    assert q_main["q"] == "q3" and q_main["qstate"] == "answered"
    assert q_main["by"] == "main"                      # not the page this time
    assert isinstance(q_main["at"], float)
    cli_note = item_by_key(res, "note:%s" % cli_answer_id)
    assert cli_note["answers"] == "q3"
    assert ("question:%s" % rid_foreign) not in [it["key"] for it in res["items"]]


def test_thread_reports_steers_left(tmp_path, monkeypatch):
    monkeypatch.setenv("QWEN_STEER_MAX", "3")
    addr, inbox = live_agent(tmp_path / "cache")
    assert watch_msg.thread(addr, time.time())["steer"] == {"left": 3, "max": 3}
    nid = notes.queue_note(str(inbox), addr, "stop", urgent=True)
    # the driver's later lines for the same note never count a second steer
    notes.log_note(str(inbox), nid, addr, "main", "delivered", text_len=4,
                   extra={"urgent": True, "interrupted": True})
    assert watch_msg.thread(addr, time.time())["steer"] == {"left": 2, "max": 3}
    # more used than a lowered cap allows: never negative
    monkeypatch.setenv("QWEN_STEER_MAX", "0")
    assert watch_msg.thread(addr, time.time())["steer"] == {"left": 0, "max": 0}
    # nothing left to steer once the inbox is closed, or where there is none
    monkeypatch.setenv("QWEN_STEER_MAX", "3")
    notes.close_inbox(str(inbox), "finished")
    assert watch_msg.thread(addr, time.time())["steer"] == {"left": 0, "max": 3}
    other = "0123456789ab"
    write_pointer(tmp_path / "cache", other, kind="agent")     # no .inbox dir
    assert watch_msg.thread(other, time.time())["steer"] == {"left": 0, "max": 3}


def test_thread_marks_steered_notes_and_side_replies(tmp_path):
    """The stream driver's own line shapes: a steer's delivered line carries
    urgent/interrupted/tool, a failed stop adds its reason, and a note sent twice
    has two delivered lines -- the last one that speaks of the stop wins."""
    addr, inbox = live_agent(tmp_path / "cache")
    msg = watch_msg.agent_paths(addr)["msg"]
    msgdir.init_msgdir(msg)
    box = str(inbox)

    def log(nid, state="delivered", reason=None, **extra):
        notes.log_note(box, nid, addr, "main", state, reason=reason, text_len=4,
                       extra=extra)

    plain = notes.queue_note(box, addr, "plain")
    log(plain)
    waiting = notes.queue_note(box, addr, "wait", urgent=True)
    stopped = notes.queue_note(box, addr, "stop", urgent=True)
    log(stopped, urgent=True, interrupted=True, tool="Bash")
    failed = notes.queue_note(box, addr, "fail", urgent=True)
    log(failed, reason="steer_interrupt_failed: nope", urgent=True,
        interrupted=False, tool="Read")
    twice = notes.queue_note(box, addr, "late", urgent=True)
    log(twice, reason="steer_interrupt_failed: no result in 15 s", urgent=True,
        interrupted=False)
    log(twice, urgent=True, interrupted=True, tool="Bash")
    kept = notes.queue_note(box, addr, "kept", urgent=True)
    log(kept, urgent=True, interrupted=True, tool="Edit")
    log(kept)                                       # says nothing of the stop
    side = notes.queue_note(box, addr, "how far?", kind="ask")
    log(side, state="queued", reason="side")
    assert item_by_key(watch_msg.thread(addr, time.time()),
                       "ask:%s" % side)["reply"] == "waiting"
    assert msgdir.publish_reply(msg, side, "halfway", via="side")
    log(side, reason="side")
    own = notes.queue_note(box, addr, "and now?", kind="ask")
    assert msgdir.publish_reply(msg, own, "done")

    res = watch_msg.thread(addr, time.time())

    def marks(nid):
        it = item_by_key(res, "note:%s" % nid)
        return it["urgent"], it["interrupted"], it["tool"], it["reason"]

    assert marks(plain) == (False, False, None, None)
    assert marks(waiting) == (True, False, None, None)
    assert marks(stopped) == (True, True, "Bash", None)
    assert marks(failed) == (True, False, "Read", "steer_interrupt_failed: nope")
    assert marks(twice) == (True, True, "Bash", None)
    assert marks(kept) == (True, True, "Edit", None)
    ask = item_by_key(res, "ask:%s" % side)
    assert (ask["state"], ask["reason"]) == ("delivered", "side")
    assert item_by_key(res, "reply:%s" % side)["via"] == "side"
    assert item_by_key(res, "reply:%s" % own)["via"] is None


def test_thread_cuts_text_and_full_fetch(tmp_path):
    """2500 characters arrive as 2000 plus the `cut` mark; full=<key> builds the
    same item UNCUT and returns just it; a key no item has is a LookupError."""
    addr, inbox = live_agent(tmp_path / "cache")
    long_text = "x" * 2500
    nid = notes.queue_note(str(inbox), addr, long_text)
    now = time.time()
    res = watch_msg.thread(addr, now)
    it = item_by_key(res, "note:%s" % nid)
    assert watch_msg.TEXT_CUT == 2000
    assert len(it["text"]) == 2000 and it["text"] == "x" * 2000
    assert it["cut"] is True
    full = watch_msg.thread(addr, now, full="note:%s" % nid)
    assert set(full) == {"item"}
    assert full["item"]["key"] == "note:%s" % nid
    assert full["item"]["text"] == long_text
    with pytest.raises(LookupError):
        watch_msg.thread(addr, now, full="note:1700000000000000000-abcdef")


def test_thread_keeps_last_50(tmp_path):
    """Fifty-five notes: the thread is the last THREAD_MAX by time, the total
    says how many there were, and the oldest five are gone from the items."""
    addr, inbox = live_agent(tmp_path / "cache")
    ids = [notes.queue_note(str(inbox), addr, "note number %d" % i)
           for i in range(55)]
    res = watch_msg.thread(addr, time.time())
    assert watch_msg.THREAD_MAX == 50
    assert res["total"] == 55
    assert len(res["items"]) == 50
    assert [it["id"] for it in res["items"]] == ids[5:]


def test_thread_why_finished_and_messaging_off(tmp_path):
    """An ended pointer reads as finished; a single-shot whose owner never made
    an inbox reads as messaging off. Neither can send."""
    cache = tmp_path / "cache"
    addr, _inbox = live_agent(cache, end=time.time())
    res = watch_msg.thread(addr, time.time())
    assert res["running"] is False
    assert res["inbox"] is True                    # the dir is there, the run is not
    assert res["why"] == "finished"
    assert res["can_send"] is False
    other = "0123456789ab"
    write_pointer(cache, other, kind="agent")      # live pointer, no .inbox dir
    res2 = watch_msg.thread(other, time.time())
    assert res2["inbox"] is False
    assert res2["why"] == "messaging off"          # it never had messaging at all
    assert res2["can_send"] is False
    assert res2["running"] is True


def test_team_agent_paths_and_msg_dir_for(tmp_path):
    """A team agent lives under RUN/agents/<agent>/ like the until-done helpers
    built it (lib/team/relay.py): its msg dir is beside its inbox, and both the
    viewer's paths and notes.msg_dir_for say so."""
    cache = tmp_path / "cache"
    run = tmp_path / "run"
    notes.init_inbox(str(run / "agents" / "coder" / "inbox"))
    write_pointer(cache, RUN_ID, kind="team", run_path=str(run))
    addr = RUN_ID + "/coder"
    tail = os.path.join("agents", "coder", "msg")
    paths = watch_msg.agent_paths(addr)
    assert paths["msg"] == os.path.join(str(run), tail)
    assert paths["inbox"] == os.path.join(str(run), "agents", "coder", "inbox")
    assert paths["run_dir"] == str(run)            # a team holds asks
    assert paths["name"] == "coder" and paths["address"] == addr
    pointer = notes._pointer(RUN_ID)
    assert notes.msg_dir_for(pointer, "coder") == os.path.join(str(run), tail)
    with pytest.raises(LookupError):
        watch_msg.agent_paths(RUN_ID)              # a team run needs /<agent>
    with pytest.raises(LookupError):
        watch_msg.agent_paths(RUN_ID + "/nobody")  # no such agent's inbox
    # the thread of the team agent: its question's taken record sits at
    # agents/<unit>/msg/out/taken (the fixed msg dir), its asks at RUN/asks
    # -- a wrong msg dir and this record is simply invisible
    assert asks.init_asks_only(str(run)) is True
    msgdir.init_msgdir(paths["msg"])
    rid = notes.new_note_id()
    with open(os.path.join(paths["msg"], msgdir.OUT_DIR, msgdir.TAKEN,
                           "%s.json" % rid), "w", encoding="utf-8") as fh:
        json.dump({"id": rid, "t": round(time.time(), 3), "kind": "question",
                   "question": "which port?", "options": ["80", "443"]}, fh)
    asks.log_event(str(run), "question_admitted", q="q1", asker=addr, id=rid)
    res = watch_msg.thread(addr, time.time())
    q = item_by_key(res, "question:%s" % rid)
    assert q["qstate"] == "open" and q["text"] == "which port?"
    assert q["options"] == ["80", "443"] and q["who"] == "coder"


def test_thread_never_resolves_or_refolds(tmp_path, monkeypatch):
    """The read path must not pay for notes.resolve_address (it folds the whole
    events file uncached on every call) and must not reach notes._unit_states
    either -- agent_paths runs on notes._pointer and the viewer's own cached
    incremental fold, so both go up in smoke here and the thread still reads."""
    def forbidden(*args, **kwargs):
        raise AssertionError("the thread read path called a resolver")
    monkeypatch.setattr(notes, "resolve_address", forbidden)
    monkeypatch.setattr(notes, "_unit_states", forbidden)
    cache = tmp_path / "cache"
    run = swarm_run(tmp_path)
    write_pointer(cache, RUN_ID, kind="swarm", run_path=str(run))
    alpha = RUN_ID + "/alpha"
    inbox = run / "inbox" / "alpha"
    notes.init_inbox(str(inbox))
    nid = notes.queue_note(str(inbox), alpha, "keep going")
    res = watch_msg.thread(alpha, time.time())
    assert [it["key"] for it in res["items"]] == ["note:%s" % nid]
    assert res["running"] is True                  # the fold still answers alpha
    run2 = tmp_path / "run2"
    run2.mkdir()
    addr2, _inbox2 = live_agent(cache, kind="until-done", run_path=str(run2))
    res2 = watch_msg.thread(addr2, time.time())
    assert res2["items"] == [] and res2["total"] == 0
    assert res2["running"] is True and res2["name"] == "coder"


def test_jsonl_cache_rereads_on_change(tmp_path, monkeypatch):
    """The cached reads: an appended line (size changed) comes back on the next
    call, and a file whose size and mtime are unchanged is NOT opened again --
    with builtins.open patched to fail, the cached read still works."""
    path = str(tmp_path / "log.jsonl")
    with open(path, "wb") as fh:
        fh.write(b'{"n": 1}\n')
    assert watch_msg._jsonl_cached(path) == [{"n": 1}]
    with open(path, "ab") as fh:
        fh.write(b'{"n": 2}\n')                    # the size changed: re-read
    recs = watch_msg._jsonl_cached(path)
    assert recs == [{"n": 1}, {"n": 2}]

    def no_open(*args, **kwargs):
        raise AssertionError("an unchanged file must come from the cache")
    monkeypatch.setattr(builtins, "open", no_open)
    again = watch_msg._jsonl_cached(path)
    assert again == recs
    assert again is not recs                        # a copy, never the cached list


def test_jsonl_cache_clears_at_its_cap():
    """The eviction rule the spec names: when the cache holds _CACHE_MAX
    entries, it is cleared before the next store -- 512 distinct files fill it
    exactly, the 513th resets it to one (a re-read is cheap, unbounded memory
    is not). The module cache is the thing under test, and it is a cache:
    emptying it here costs other tests nothing but re-reads."""
    watch_msg._jsonl_cache.clear()
    with tempfile.TemporaryDirectory() as box:
        for i in range(watch_msg._CACHE_MAX):
            p = os.path.join(box, "log-%d.jsonl" % i)
            with open(p, "wb") as fh:
                fh.write(b'{"i": %d}\n' % i)
            assert watch_msg._jsonl_cached(p) == [{"i": i}]
        assert len(watch_msg._jsonl_cache) == watch_msg._CACHE_MAX == 512
        last = os.path.join(box, "log-last.jsonl")
        with open(last, "wb") as fh:
            fh.write(b'{"i": 999}\n')
        assert watch_msg._jsonl_cached(last) == [{"i": 999}]
        assert len(watch_msg._jsonl_cache) == 1     # cleared, then the one store
    watch_msg._jsonl_cache.clear()


def test_thread_route_key_gated_and_404(tmp_path, monkeypatch):
    """The real viewer on port 0: without the send key the thread route answers
    403 `read-only` (the POST gate's own refusal); with it, 200 JSON carrying the
    items and the page version; an unknown run is 404; ?full= rides HTTP too.
    QWEN_WATCH_KEY=always pins this to the KEY path -- under the default `local`
    the loopback connection and Host would ride the localhost rule keyless."""
    monkeypatch.setenv("QWEN_WATCH_KEY", "always")
    addr, inbox = live_agent(tmp_path / "cache")
    text = "the page must be able to read this"
    nid = notes.queue_note(str(inbox), addr, text)
    key = watch.send_key(create=True)
    httpd = watch.make_server("127.0.0.1", 0)
    port = httpd.server_address[1]
    server_thread = threading.Thread(target=httpd.serve_forever,
                                     kwargs={"poll_interval": 0.02}, daemon=True)
    server_thread.start()
    base = "http://127.0.0.1:%d" % port
    try:
        status, obj = get(base + "/api/thread/" + addr)
        assert status == 403
        assert obj == {"ok": False, "error": "read-only"}
        hdrs = {watch.KEY_HEADER: key}
        status, obj = get(base + "/api/thread/" + addr, hdrs)
        assert status == 200
        assert obj["address"] == addr and obj["name"] == "agent"
        assert obj["running"] is True and obj["can_send"] is True
        assert [it["key"] for it in obj["items"]] == ["note:%s" % nid]
        assert obj["items"][0]["text"] == text
        assert obj["total"] == 1
        assert obj["page"] == watch.page_version()
        status, _body = get(base + "/api/thread/deadbeefdead", hdrs)
        assert status == 404
        full_url = (base + "/api/thread/" + addr + "?full="
                    + urllib.parse.quote("note:%s" % nid, safe=""))
        status, obj = get(full_url, hdrs)
        assert status == 200
        assert obj["item"]["key"] == "note:%s" % nid
        assert obj["item"]["text"] == text
        status, _body = get(base + "/api/thread/" + addr + "?full=nope", hdrs)
        assert status == 404                        # an unknown key is LookupError
        # a reader that explodes is the viewer's 500, named by kind only, and
        # never a stack trace or a wedge (the last request of this test)
        def boom(inbox):
            raise RuntimeError("the reader exploded")
        monkeypatch.setattr(notes, "read_log", boom)
        status, obj = get(base + "/api/thread/" + addr, hdrs)
        assert status == 500
        assert obj == {"ok": False,
                       "error": "the viewer could not read the thread"}
    finally:
        httpd.shutdown()
        httpd.server_close()
        server_thread.join(timeout=10)


# ---------------------------------------------------------------- edge cases

def test_thread_refuses_every_address_it_may_not_read(tmp_path):
    """The whole LookupError set of agent_paths: non-strings and bad grammar, no
    such run, a unit on a single-shot, the run id alone for a swarm, a unit no
    fold names, a pointer of a kind the viewer does not know, and a run kind that
    needs a run folder without one -- thread() carries the same refusal."""
    for bad in (None, 5, "", "nope!", "deadbeefdeadde", RUN_ID + "/a/b",
                RUN_ID + "/", RUN_ID + "/.."):
        with pytest.raises(LookupError):
            watch_msg.agent_paths(bad)
        with pytest.raises(LookupError):
            watch_msg.thread(bad, time.time())
    cache = tmp_path / "cache"
    addr, _inbox = live_agent(cache)               # kind agent, a live pointer
    with pytest.raises(LookupError):
        watch_msg.agent_paths(addr + "/alpha")     # a single-shot has no units
    with pytest.raises(LookupError):
        watch_msg.agent_paths("deadbeefdead")      # grammar fine, no such run
    run = swarm_run(tmp_path)
    write_pointer(cache, RUN_ID, kind="swarm", run_path=str(run))
    with pytest.raises(LookupError):
        watch_msg.agent_paths(RUN_ID)              # a swarm: address a unit
    with pytest.raises(LookupError):
        watch_msg.agent_paths(RUN_ID + "/gamma")   # never in the events fold
    assert watch_msg.agent_paths(RUN_ID + "/alpha")["name"] == "alpha"
    write_pointer(cache, "0123456789ab", kind="weird")
    with pytest.raises(LookupError):
        watch_msg.agent_paths("0123456789ab")      # an unknown kind reads as none
    write_pointer(cache, "0123456789ab", kind="until-done")   # run_path None
    with pytest.raises(LookupError):
        watch_msg.agent_paths("0123456789ab")      # an until-done wants a folder


def test_jsonl_and_body_reads_tolerate_junk_and_links(tmp_path):
    """The two lenient readers: a missing or symlinked jsonl is no records, a
    torn tail / junk / non-dict / non-UTF-8 line is skipped, and a note body
    that is absent, symlinked, a directory, unparsable or not an object reads
    as None -- never a raise, never a followed link."""
    assert watch_msg._jsonl_cached(str(tmp_path / "absent.jsonl")) == []
    log = tmp_path / "log.jsonl"
    log.write_bytes(b'{"a": 1}\njunk line\n[1, 2]\n"bare string"\n'
                    b'\xff\xfe not utf-8\n{"b": 2}\n{"c": 3}')
    assert watch_msg._jsonl_cached(str(log)) == [{"a": 1}, {"b": 2}, {"c": 3}]
    link = tmp_path / "link.jsonl"
    os.symlink(str(log), str(link))
    assert watch_msg._jsonl_cached(str(link)) == []
    good = tmp_path / "note.json"
    good.write_text('{"id": "1-a"}', encoding="utf-8")
    assert watch_msg._read_body(str(good)) == {"id": "1-a"}
    link2 = tmp_path / "link-note.json"
    os.symlink(str(good), str(link2))
    assert watch_msg._read_body(str(link2)) is None
    assert watch_msg._read_body(str(tmp_path / "absent.json")) is None
    bad = tmp_path / "bad.json"
    bad.write_text("{not json", encoding="utf-8")
    assert watch_msg._read_body(str(bad)) is None
    arr = tmp_path / "arr.json"
    arr.write_text("[1, 2]", encoding="utf-8")
    assert watch_msg._read_body(str(arr)) is None
    d = tmp_path / "dir.json"
    d.mkdir()
    assert watch_msg._read_body(str(d)) is None    # a directory: never opened as one


def test_thread_run_folder_with_spaces(tmp_path):
    """A run folder under "my runs/the loop" (a Windows user-home with a space
    in it) is still one path: the thread resolves, queues, reads and answers
    it the same."""
    run = tmp_path / "my runs" / "the loop"
    addr, inbox = live_agent(tmp_path / "cache", kind="until-done",
                             run_path=str(run))
    nid = notes.queue_note(str(inbox), addr, "notes still land")
    msg = watch_msg.agent_paths(addr)["msg"]
    assert msg == os.path.join(str(run), "msg")    # RUN/msg, spaces and all
    msgdir.init_msgdir(msg)
    res = watch_msg.thread(addr, time.time())
    assert [it["key"] for it in res["items"]] == ["note:%s" % nid]
    assert res["inbox"] is True and res["can_send"] is True


def test_thread_pid_dead_reads_finished_and_asks_end(tmp_path):
    """A pointer whose pid has died is not running: the thread says finished,
    can_send is off, and an unanswered ask reads ended (the driver never died
    with a pending answer to give)."""
    addr, inbox = live_agent(tmp_path / "cache", pid=dead_pid())
    aid = notes.queue_note(str(inbox), addr, "still there?", kind="ask")
    res = watch_msg.thread(addr, time.time())
    assert res["running"] is False
    assert res["why"] == "finished" and res["can_send"] is False
    it = item_by_key(res, "ask:%s" % aid)
    assert it["reply"] == "ended"


def test_thread_survives_broken_shapes(tmp_path):
    """A tampered log is still just data: an id the writer cannot have made
    builds no path at all (the "../escape" note planted where the join WOULD
    land is never read -- the NOTE_ID_RE rule notes.latest_states keeps), a
    deeply nested JSON file reads as unreadable rather than crashing the reader
    (the asks.py RecursionError rule), and an agent pointer without its own id
    is a LookupError, not a NotesError the route would answer 500."""
    addr, inbox = live_agent(tmp_path / "cache")
    # a log line naming the id "../escape": inbox/new/../escape.json resolves to
    # a file OUTSIDE the state folders -- planted where it WOULD land, so the
    # NOTE_ID_RE rule (notes.latest_states' own) is what keeps it unread
    esc_body = json.dumps({"id": "x", "t": 1.0, "from": "main", "to": addr,
                           "kind": "note", "text": "read through the back door"})
    with open(os.path.join(str(inbox), "escape.json"), "w",
              encoding="utf-8") as fh:
        fh.write(esc_body)
    notes.append_jsonl(os.path.join(str(inbox), notes.LOG_FILE),
                       {"t": 1.0, "id": "../escape", "to": addr, "from": "main",
                        "state": "queued", "len": 26})
    res = watch_msg.thread(addr, time.time())
    assert res["items"] == []                  # the escape line reads as nothing
    assert all("back door" not in it["text"] for it in res["items"])
    # a real note whose log line has a junk t and whose body carries a raw
    # 0xFF byte: the stamp falls back to the caller's now (the sort never
    # crashes) and the bytes decode leniently (replace), never a raise
    now = 1234567.0
    nid = notes.new_note_id()
    with open(os.path.join(str(inbox), notes.NEW, "%s.json" % nid), "wb") as fh:
        fh.write(b'{"id": "' + nid.encode("ascii") + b'", "from": "main",'
                 b' "kind": "note", "to": "' + addr.encode("ascii") + b'",'
                 b' "text": "a\xffb"}')
    notes.append_jsonl(os.path.join(str(inbox), notes.LOG_FILE),
                       {"t": "junk", "id": nid, "to": addr, "from": "main",
                        "state": "queued", "len": 3})
    res2 = watch_msg.thread(addr, now)
    it = item_by_key(res2, "note:%s" % nid)
    assert it["t"] == now and it["state_t"] == now    # _num_t: junk rides as now
    assert it["state"] == "queued" and it["who"] == "main"
    assert it["text"] == "a�b"                   # the bad byte is replaced
    deep = tmp_path / "deep.json"
    deep.write_text("[" * 200000, encoding="utf-8")
    assert watch_msg._read_body(str(deep)) is None   # RecursionError, not a crash
    dlog = tmp_path / "deep.jsonl"
    with open(str(dlog), "wb") as fh:
        fh.write(b'{"a": ' + b"[" * 200000 + b"}\n" + b'{"ok": 1}\n')
    assert watch_msg._jsonl_cached(str(dlog)) == [{"ok": 1}]
    write_pointer(tmp_path / "cache", "0123456789ab", kind="agent", run_path=None)
    broken = tmp_path / "cache" / "qwen-agent" / "watch" / "0123456789ab.json"
    with open(str(broken), encoding="utf-8") as fh:
        rec = json.load(fh)
    rec["id"] = None
    with open(str(broken), "w", encoding="utf-8") as fh:
        json.dump(rec, fh)
    with pytest.raises(LookupError):
        watch_msg.agent_paths("0123456789ab")  # msg_dir_for's refusal, as a 404
