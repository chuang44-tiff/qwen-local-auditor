"""Phase 3 task 7: the data the office scene needs on every poll
(lib/watch_msg flags + flights, spec 11.3).

(1) Text-free per-agent flags on /api/runs and /api/run/<id>: does the agent
have an inbox, does it have an open ask_main question, which of the page's
asks have been answered. (2) A key-gated GET /api/flights listing the
messages that moved in the last two minutes (who to whom, kind, the first 60
characters), so the page can fly an envelope for each.

The poll path never calls notes.resolve_address or notes._unit_states (both
re-fold the events file per agent): the flags ride paths_for's pure paths and
the run entry's own state, and every jsonl read goes through watch_msg's
module cache. States are driven the way the driver and the CLI drive them:
queue_note, then move_note + log_note; replies with msgdir.publish_reply;
findings with msgdir.findings_append; questions with asks.log_event and the
taken record the relay left behind.

Same home as tests/test_watch_thread.py: the watch dir and the registry live
under each test's tmp_path (the twin of test_notes.py's note_env), so no test
here can touch the real watch dir.
"""
import json
import os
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


def write_taken(msg, rid, question, options=()):
    """The taken record the relay left behind for one admitted question."""
    path = os.path.join(msg, msgdir.OUT_DIR, msgdir.TAKEN, "%s.json" % rid)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"id": rid, "t": round(time.time(), 3), "kind": "question",
                   "question": question, "options": list(options)}, fh)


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


def get_text(url, headers=None):
    """One GET as (status, raw body TEXT): the sentinel check reads the whole
    answer exactly as the page's fetch would, parsed or not."""
    req = urllib.request.Request(url, headers=headers or {})
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode("utf-8", "replace")


def start_server():
    """The real viewer on port 0, serving in a daemon thread: (httpd, thread)."""
    httpd = watch.make_server("127.0.0.1", 0)
    thread = threading.Thread(target=httpd.serve_forever,
                              kwargs={"poll_interval": 0.02}, daemon=True)
    thread.start()
    return httpd, thread


def stop_server(httpd, thread):
    httpd.shutdown()
    httpd.server_close()
    thread.join(timeout=10)


# ---------------------------------------------------------------- the flags

def test_agent_flags_inbox_open_q_replies(tmp_path):
    """The office scene's per-agent flags: a coder loop with an inbox names its
    FIRST admitted question as open_q while it runs (no marker yet), and
    `replies` holds the ids of the asks the PAGE sent whose reply landed -- not
    the CLI's ask with its reply. An agent whose inbox was never made reads
    inbox False, and one the page may not read at all reads the same."""
    cache = tmp_path / "cache"
    assert watch_msg.REPLIES_SHOW == 5
    run = tmp_path / "run"
    run.mkdir()
    addr, inbox = live_agent(cache, kind="until-done", run_path=str(run))
    assert asks.init_asks_only(str(run)) is True
    msg = watch_msg.agent_paths(addr)["msg"]
    msgdir.init_msgdir(msg)
    rid = notes.new_note_id()
    write_taken(msg, rid, "which csv library?", ["csv", "pandas"])
    asks.log_event(str(run), "question_admitted", q="q1", asker=addr, id=rid)
    rid2 = notes.new_note_id()
    asks.log_event(str(run), "question_admitted", q="q2", asker=addr, id=rid2)
    page_ask = notes.queue_note(str(inbox), addr, "did the suite go green?",
                                kind="ask", via="page")
    cli_ask = notes.queue_note(str(inbox), addr, "main's own ask", kind="ask")
    assert msgdir.publish_reply(msg, page_ask, "yes: 42 passed")
    assert msgdir.publish_reply(msg, cli_ask, "and the CLI ask got one too")
    flags = watch_msg.agent_flags(addr)
    assert flags["inbox"] is True
    assert flags["open_q"] == "q1"                  # the FIRST admitted one
    assert flags["replies"] == [page_ask]           # the page's ask, not main's

    # an ended run asks nothing: no open question without a runner
    done = tmp_path / "done"
    done.mkdir()
    done_id = "0123456789ab"
    write_pointer(cache, done_id, kind="until-done", run_path=str(done),
                  end=time.time())
    notes.init_inbox(str(done / "inbox"))
    assert asks.init_asks_only(str(done)) is True
    asks.log_event(str(done), "question_admitted", q="q1", asker=done_id,
                   id=notes.new_note_id())
    assert watch_msg.agent_flags(done_id)["open_q"] is None

    # an owner that never made the inbox: messaging off, nothing else
    off = tmp_path / "off"
    off.mkdir()
    write_pointer(cache, "111111111111", kind="until-done", run_path=str(off))
    assert watch_msg.agent_flags("111111111111") == {"inbox": False,
                                                     "open_q": None,
                                                     "replies": []}
    # and an address the page may not read at all (agent_paths' LookupError)
    assert watch_msg.agent_flags("deadbeefdead") == {"inbox": False,
                                                     "open_q": None,
                                                     "replies": []}


def test_run_flags_on_list_runs_and_detail(tmp_path, monkeypatch):
    """The poll path builds `msg` through paths_for and the entry's own state
    ALONE: notes.resolve_address and notes._unit_states both go up in smoke
    here and /api/runs still answers. A running entry carries msg keyed by the
    agent addresses; a swarm names only its RUNNING units (alpha, not the
    cached beta); run_detail carries it too; an ended run has no msg at all."""
    def forbidden(*args, **kwargs):
        raise AssertionError("the poll path called a resolver")
    monkeypatch.setattr(notes, "resolve_address", forbidden)
    monkeypatch.setattr(notes, "_unit_states", forbidden)
    cache = tmp_path / "cache"
    loop = tmp_path / "loop"
    loop.mkdir()
    addr, _inbox = live_agent(cache, kind="until-done", run_path=str(loop))
    sw = swarm_run(tmp_path)                        # alpha running, beta cached
    sw_id = "0123456789ab"
    write_pointer(cache, sw_id, kind="swarm", run_path=str(sw))
    ended = tmp_path / "ended"
    ended.mkdir()
    ended_id = "111111111111"
    write_pointer(cache, ended_id, kind="until-done", run_path=str(ended),
                  end=time.time())
    now = time.time()
    runs = {st["id"]: st for st in watch.list_runs(now)}
    assert set(runs) == {RUN_ID, sw_id, ended_id}
    entry = runs[RUN_ID]
    assert entry["state"] == "running"
    assert set(entry["msg"]) == {addr}
    assert entry["msg"][addr] == {"inbox": True, "open_q": None, "replies": []}
    went = runs[sw_id]["msg"]
    assert set(went) == {sw_id + "/alpha"}           # the running unit only
    detail = watch.run_detail(sw_id, now)
    assert set(detail["msg"]) == {sw_id + "/alpha"}
    assert set(detail["msg"][sw_id + "/alpha"]) == {"inbox", "open_q", "replies"}
    assert "msg" not in runs[ended_id]               # an ended run carries none
    assert "msg" not in watch.run_detail(ended_id, now)


# ---------------------------------------------------------------- the flights

def test_flights_note_delivered_reply_question_share(tmp_path):
    """One delivered page note (from "you" to the loop's desk "coder"), one
    reply to a page ask (kind "reply", back to "you"), one admitted question
    (from the desk to "main") and one delivered share in a swarm (from "beta"
    to "alpha"): the keys, the desks, the kinds, and ONE list sorted by t with
    the newest last."""
    assert watch_msg.BUBBLE_CUT == 60
    assert watch_msg.FLIGHT_WINDOW == 120.0
    cache = tmp_path / "cache"
    loop = tmp_path / "loop"
    loop.mkdir()
    addr, inbox = live_agent(cache, kind="until-done", run_path=str(loop))
    assert asks.init_asks_only(str(loop)) is True
    msg = watch_msg.agent_paths(addr)["msg"]
    msgdir.init_msgdir(msg)
    note_id = notes.queue_note(str(inbox), addr, "tighten the parser",
                               via="page")
    deliver(inbox, note_id, addr)
    ask_id = notes.queue_note(str(inbox), addr, "is the flake gone?",
                              kind="ask", via="page")
    deliver(inbox, ask_id, addr)
    assert msgdir.publish_reply(msg, ask_id, "yes: the tie was the tokenizer")
    rid = notes.new_note_id()
    write_taken(msg, rid, "go with pandas?", ["yes", "no"])
    asks.log_event(str(loop), "question_admitted", q="q1", asker=addr, id=rid)
    sw = swarm_run(tmp_path)                        # its own folder: alpha runs
    sw_id = "0123456789ab"
    write_pointer(cache, sw_id, kind="swarm", run_path=str(sw))
    alpha_box = sw / "inbox" / "alpha"
    notes.init_inbox(str(alpha_box))
    share_id = notes.queue_note(str(alpha_box), sw_id + "/alpha",
                                "beta found the flake", sender="unit beta",
                                kind="share", role="prober", paths=[])
    deliver(alpha_box, share_id, sw_id + "/alpha")

    fl = watch_msg.flights(time.time())
    by_key = {}
    for ev in fl:
        assert ev not in by_key.values()
        by_key[ev["key"]] = ev

    n = by_key["n:%s" % note_id]
    assert set(n) == {"key", "t", "run", "kind", "from", "to", "text"}
    assert n["kind"] == "note" and n["from"] == "you" and n["to"] == "coder"
    assert n["run"] == RUN_ID and n["text"] == "tighten the parser"
    a = by_key["n:%s" % ask_id]
    assert a["kind"] == "ask" and a["from"] == "you" and a["to"] == "coder"
    r = by_key["r:%s" % ask_id]
    assert r["kind"] == "reply" and r["from"] == "coder" and r["to"] == "you"
    assert r["run"] == RUN_ID and r["text"] == "yes: the tie was the tokenizer"
    q = by_key["q:%s:q1" % RUN_ID]
    assert q["kind"] == "question" and q["from"] == "coder" and q["to"] == "main"
    assert q["text"] == "go with pandas?"
    s = by_key["s:%s" % share_id]
    assert s["kind"] == "share" and s["from"] == "beta" and s["to"] == "alpha"
    assert s["run"] == sw_id and s["text"] == "beta found the flake"
    assert len(fl) == 5                              # nothing else flew
    ts = [ev["t"] for ev in fl]
    assert ts == sorted(ts)                          # newest last


def test_flights_window_and_cut(tmp_path):
    """The window and the bubble: a note delivered 200 s ago is out (the poll
    looks back FLIGHT_WINDOW seconds), a 100-character text comes back as its
    first 60 characters, and a pointer whose end is set flies no envelopes even
    with a note delivered this very second. Junk pointers read as nothing."""
    cache = tmp_path / "cache"
    run = tmp_path / "run"
    run.mkdir()
    addr, inbox = live_agent(cache, kind="until-done", run_path=str(run))
    now = time.time()
    old_id = notes.new_note_id()
    with open(os.path.join(str(inbox), notes.DELIVERED, "%s.json" % old_id),
              "w", encoding="utf-8") as fh:
        json.dump({"id": old_id, "t": now - 210, "from": "main", "to": addr,
                   "kind": "note", "text": "stale news"}, fh)
    notes.append_jsonl(os.path.join(str(inbox), notes.LOG_FILE),
                       {"t": now - 200, "id": old_id, "to": addr,
                        "from": "main", "state": "delivered", "len": 11})
    long_text = "x" * 100
    fresh_id = notes.queue_note(str(inbox), addr, long_text)
    deliver(inbox, fresh_id, addr)
    # an ended pointer with a note delivered NOW contributes nothing
    dead = tmp_path / "dead"
    dead.mkdir()
    dead_id = "0123456789ab"
    write_pointer(cache, dead_id, kind="until-done", run_path=str(dead),
                  end=now)
    notes.init_inbox(str(dead / "inbox"))
    dead_note = notes.queue_note(str(dead / "inbox"), dead_id, "too late")
    deliver(dead / "inbox", dead_note, dead_id)
    # junk in the registry: a name that is no id, and a body that is no dict
    wdir = cache / "qwen-agent" / "watch"
    (wdir / "notanid.json").write_text('{"id": "notanid", "end": null}',
                                       encoding="utf-8")
    (wdir / "0f0f0f0f0f0f.json").write_text("nope", encoding="utf-8")

    fl = watch_msg.flights(time.time())
    keys = [ev["key"] for ev in fl]
    assert ("n:%s" % old_id) not in keys              # 200 s old: out
    assert ("n:%s" % dead_note) not in keys           # an ended pointer: silent
    fresh = [ev for ev in fl if ev["key"] == "n:%s" % fresh_id]
    assert len(fresh) == 1
    assert len(fresh[0]["text"]) == 60
    assert fresh[0]["text"] == "x" * 60


def test_flights_route_key_gated(tmp_path, monkeypatch):
    """The real viewer on port 0: without the send key /api/flights answers 403
    `read-only` (the POST gate's own refusal); with it, 200 JSON carrying the
    flights list and the page version. QWEN_WATCH_KEY=always pins this to the KEY
    path -- under the default `local` the loopback rule answers keyless."""
    monkeypatch.setenv("QWEN_WATCH_KEY", "always")
    cache = tmp_path / "cache"
    run = tmp_path / "run"
    run.mkdir()
    addr, inbox = live_agent(cache, kind="until-done", run_path=str(run))
    note_id = notes.queue_note(str(inbox), addr, "fly the envelope", via="page")
    deliver(inbox, note_id, addr)
    key = watch.send_key(create=True)
    httpd, thread = start_server()
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    try:
        status, obj = get(base + "/api/flights")
        assert status == 403
        assert obj == {"ok": False, "error": "read-only"}
        status, obj = get(base + "/api/flights", {watch.KEY_HEADER: key})
        assert status == 200
        assert isinstance(obj["flights"], list)
        assert any(ev["key"] == "n:%s" % note_id for ev in obj["flights"])
        assert obj["page"] == watch.page_version()
    finally:
        stop_server(httpd, thread)


def test_keyless_routes_carry_no_message_text(tmp_path, monkeypatch):
    """SENTINEL-p3-a91c in a note, an ask reply, a finding and a question: the
    keyless /api/runs and /api/run/<id> answers never breathe it (their msg
    flags are ids and booleans), while the key-gated /api/thread/<address>
    answers with it -- every one of the four places the text lives.
    QWEN_WATCH_KEY=always is what makes /api/flights and /api/thread KEY-gated
    here: under the default `local` the loopback path reads them keyless, and
    this test's whole point is the no-key-without-a-key answer."""
    monkeypatch.setenv("QWEN_WATCH_KEY", "always")
    sentinel = "SENTINEL-p3-a91c"
    cache = tmp_path / "cache"
    sw = swarm_run(tmp_path)
    write_pointer(cache, RUN_ID, kind="swarm", run_path=str(sw))
    addr = RUN_ID + "/alpha"
    alpha_box = sw / "inbox" / "alpha"
    notes.init_inbox(str(alpha_box))
    msg = watch_msg.agent_paths(addr)["msg"]
    msgdir.init_msgdir(msg)
    assert asks.init_asks_only(str(sw)) is True
    note_id = notes.queue_note(str(alpha_box), addr, "%s: the page note" % sentinel,
                               via="page")
    deliver(alpha_box, note_id, addr)
    ask_id = notes.queue_note(str(alpha_box), addr, "an ask the agent answers",
                              kind="ask")
    deliver(alpha_box, ask_id, addr)
    assert msgdir.publish_reply(msg, ask_id, "%s: the answer rode back" % sentinel)
    msgdir.findings_append(str(sw), "p1", {"id": notes.new_note_id(),
                                           "sender": "alpha", "role": "prober",
                                           "t": round(time.time(), 3),
                                           "text": "%s: a shared finding" % sentinel,
                                           "paths": []})
    rid = notes.new_note_id()
    write_taken(msg, rid, "%s: which seat is free?" % sentinel, ["a", "b"])
    asks.log_event(str(sw), "question_admitted", q="q1", asker=addr, id=rid)
    key = watch.send_key(create=True)
    httpd, thread = start_server()
    base = "http://127.0.0.1:%d" % httpd.server_address[1]
    try:
        status, body = get_text(base + "/api/runs")
        assert status == 200 and sentinel not in body
        status, body = get_text(base + "/api/run/" + RUN_ID)
        assert status == 200 and sentinel not in body
        status, body = get_text(base + "/api/flights")      # no key, no text
        assert status == 403 and sentinel not in body
        status, body = get_text(base + "/api/thread/" + urllib.parse.quote(addr,
                                                                            safe=""))
        assert status == 403 and sentinel not in body       # not even refused
        hdrs = {watch.KEY_HEADER: key}
        status, body = get_text(base + "/api/thread/" + urllib.parse.quote(addr,
                                                                            safe=""), hdrs)
        assert status == 200
        assert body.count(sentinel) == 4                    # all four carry it
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(timeout=10)


# ---------------------------------------------------------------- edge cases

def test_flights_tolerates_gone_registry_junk_and_links(tmp_path, monkeypatch):
    """Every missing thing reads as nothing and nothing crashes the poll: no
    watch dir at all; a delivered line whose body the folders no longer hold;
    a log id the writer cannot have made (the planted "../escape" file outside
    the state folders is never read); a non-string note text; a KILLED pointer
    (end is null -- the spec's only judge is `end`, so it still flies); the
    window edge (t == now - window rides); and the run folders may carry
    spaces."""
    assert watch_msg.flights(time.time()) == []     # no registry: nothing flew
    cache = tmp_path / "cache"
    run = tmp_path / "my runs" / "the loop"         # the spaced-path shape
    run.mkdir(parents=True)
    addr, inbox = live_agent(cache, kind="until-done", run_path=str(run))
    now = time.time()
    # a delivered line whose body file is gone: names no kind, flies nowhere
    notes.append_jsonl(os.path.join(str(inbox), notes.LOG_FILE),
                       {"t": now, "id": notes.new_note_id(), "to": addr,
                        "from": "main", "state": "delivered", "len": 3})
    # a log id the writer cannot have made, with its body planted one level out
    esc_body = json.dumps({"id": "x", "t": now, "from": "main", "to": addr,
                           "kind": "note", "text": "read through the back door"})
    with open(os.path.join(str(inbox), "escape.json"), "w",
              encoding="utf-8") as fh:
        fh.write(esc_body)
    notes.append_jsonl(os.path.join(str(inbox), notes.LOG_FILE),
                       {"t": now, "id": "../escape", "to": addr, "from": "main",
                        "state": "delivered", "len": 26})
    # a delivered note whose body carries a non-string text: the bubble is empty
    junk_id = notes.new_note_id()
    with open(os.path.join(str(inbox), notes.DELIVERED, "%s.json" % junk_id),
              "w", encoding="utf-8") as fh:
        json.dump({"id": junk_id, "t": now - 30, "from": "main", "to": addr,
                   "kind": "note", "text": 123}, fh)
    notes.append_jsonl(os.path.join(str(inbox), notes.LOG_FILE),
                       {"t": now - 30, "id": junk_id, "to": addr, "from": "main",
                        "state": "delivered", "len": 3})
    # a killed pointer (end null, pid gone) still flies: the flights rule does not exempt it
    killed = tmp_path / "killed"
    killed.mkdir()
    killed_id = "0123456789ab"
    write_pointer(cache, killed_id, kind="until-done", run_path=str(killed),
                  pid=dead_pid())
    notes.init_inbox(str(killed / "inbox"))
    kid = notes.queue_note(str(killed / "inbox"), killed_id, "gone but flying")
    deliver(killed / "inbox", kid, killed_id)
    fl = watch_msg.flights(now)
    keys = [ev["key"] for ev in fl]
    assert sorted(keys) == sorted(["n:%s" % junk_id, "n:%s" % kid])
    assert all("back door" not in ev["text"] for ev in fl)
    junk = [ev for ev in fl if ev["key"] == "n:%s" % junk_id][0]
    assert junk["text"] == ""                       # a non-string is empty
    # the window edge: t == now - window rides, one second older does not
    assert any(ev["key"] == "n:%s" % junk_id for ev in
               watch_msg.flights(now, window=30.0))
    assert all(ev["key"] != "n:%s" % junk_id for ev in
               watch_msg.flights(now, window=29.0))


def test_flights_team_agents_undelivered_ask_reply_and_replies_show(tmp_path):
    """The team shape (agents/<name>/inbox, the desk is the agent name), a
    reply to an ask that was never delivered (the spec asks only that the reply
    exists), and the flags' REPLIES_SHOW rule: seven answered page asks come
    back as the LAST five, in log order."""
    assert watch_msg.REPLIES_SHOW == 5
    cache = tmp_path / "cache"
    run = tmp_path / "team"
    lead_box = run / "agents" / "lead" / "inbox"
    notes.init_inbox(str(lead_box))
    (run / "agents" / "dreamer").mkdir(parents=True)    # no inbox: no agent
    team_id = "0123456789ab"
    write_pointer(cache, team_id, kind="team", run_path=str(run))
    assert asks.init_asks_only(str(run)) is True
    paths = watch_msg.paths_for(notes._pointer(team_id), "lead")
    msgdir.init_msgdir(paths["msg"])
    nid = notes.queue_note(str(lead_box), team_id + "/lead", "lead the crew",
                           sender="main")
    deliver(lead_box, nid, team_id + "/lead")
    rid = notes.new_note_id()
    with open(os.path.join(paths["msg"], msgdir.OUT_DIR, msgdir.TAKEN,
                           "%s.json" % rid), "w", encoding="utf-8") as fh:
        json.dump({"id": rid, "t": round(time.time(), 3), "kind": "question",
                   "question": "which seat?", "options": []}, fh)
    asks.log_event(str(run), "question_admitted", q="q1",
                   asker=team_id + "/lead", id=rid)
    fl = watch_msg.flights(time.time())
    by_key = {ev["key"]: ev for ev in fl}
    n = by_key["n:%s" % nid]
    assert n["to"] == "lead" and n["from"] == "main" and n["run"] == team_id
    q = by_key["q:%s:q1" % team_id]
    assert q["from"] == "lead" and q["to"] == "main" and q["text"] == "which seat?"
    assert all(ev["to"] != "dreamer" and ev["from"] != "dreamer" for ev in fl)
    # an ask that was never delivered: its published reply still flies
    aid = notes.queue_note(str(lead_box), team_id + "/lead", "unanswered?",
                           kind="ask")
    assert msgdir.publish_reply(paths["msg"], aid, "answered anyway")
    fl2 = {ev["key"]: ev for ev in watch_msg.flights(time.time())}
    assert fl2["r:%s" % aid]["kind"] == "reply"
    assert fl2["r:%s" % aid]["to"] == "main"        # a CLI ask: not page-sent
    # the flags: seven answered page asks, the last five answer
    ids = [notes.queue_note(str(lead_box), team_id + "/lead", "ask %d" % i,
                            kind="ask", via="page") for i in range(7)]
    for i in ids:
        assert msgdir.publish_reply(paths["msg"], i, "a" * 200)
    flags = watch_msg.agent_flags(team_id + "/lead")
    assert flags["inbox"] is True
    assert flags["open_q"] == "q1"
    assert flags["replies"] == ids[2:]
    assert len(flags["replies"]) == watch_msg.REPLIES_SHOW


def test_run_flags_answers_none_for_shapes_it_cannot_name(tmp_path):
    """run_flags is the poll's hot path and never raises: no dict, a missing
    id, a kind the viewer does not know, a units entry that is no dict, a run
    whose folder is gone (the until-done refusal agent_paths would give as
    LookupError reads as no flags at all for the whole run)."""
    assert watch_msg.run_flags(None) == {}
    assert watch_msg.run_flags({"kind": "until-done"}) == {}   # no id
    assert watch_msg.run_flags({"id": RUN_ID, "kind": "weird",
                                "state": "running"}) == {}
    assert watch_msg.run_flags({"id": RUN_ID, "kind": "until-done",
                                "state": "running"}) == {}     # no run folder
    assert watch_msg.run_flags({"id": RUN_ID, "kind": "swarm",
                                "run_path": "/no/such/folder",
                                "state": "running",
                                "units": "not a dict"}) == {}
    st = {"id": RUN_ID, "kind": "swarm", "run_path": str(tmp_path / "r"),
          "state": "running", "units": {"a": "not a dict",
                                         "b": {"state": "running"}}}
    assert set(watch_msg.run_flags(st)) == {RUN_ID + "/b"}


def test_run_flags_skips_bad_unit_names(tmp_path):
    """The unit names off the folded events are untrusted data: one outside
    notes.ADDRESS_RE's unit rule (start alphanumeric, no /, no ..) is no unit
    the page may read -- ../x, .., a/b, "", .hidden, ü, and shapes that are
    not even names (None, 17) get no entry and never reach paths_for to be
    joined into an inbox or msg path outside the run. They consume no
    MOODS_SHOW slot either: MORE than MOODS_SHOW bad names come FIRST, so
    without the skip the good units would never be reached."""
    units = {"../x": {"state": "running"}, "..": {"state": "running"},
             "a/b": {"state": "running"}, "": {"state": "running"},
             ".hidden": {"state": "running"}, "ü": {"state": "running"},
             "good\n": {"state": "running"},      # $ would let a trailing \n
                                                  # through a match; fullmatch
                                                  # (valid_address's own reason)
                                                  # does not
             None: {"state": "running"}, 17: {"state": "running"}}
    for i in range(watch.MOODS_SHOW):
        units["../ghost%d" % i] = {"state": "running"}
    for i in range(2000):                         # a huge junk fold: the good
        units["../p%d" % i] = {"state": "running"}  # names still found, no raise
    units["good"] = {"state": "running"}
    units["a.b-c_1"] = {"state": "running"}
    units["done-unit"] = {"state": "done"}        # not running: not shown anyway
    st = {"id": RUN_ID, "kind": "swarm", "run_path": str(tmp_path / "r"),
          "state": "running", "units": units}
    flags = watch_msg.run_flags(st)               # nothing raises: no folder there
    assert set(flags) == {RUN_ID + "/good", RUN_ID + "/a.b-c_1"}
    assert flags[RUN_ID + "/good"] == {"inbox": False, "open_q": None,
                                       "replies": []}
    st["kind"] = "team"                           # the same loop builds the
    assert set(watch_msg.run_flags(st)) == {      # team paths of paths_for too
        RUN_ID + "/good", RUN_ID + "/a.b-c_1"}
