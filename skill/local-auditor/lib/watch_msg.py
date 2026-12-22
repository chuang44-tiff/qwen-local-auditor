"""The viewer's messaging side: what the watch page sends (spec 11.3).

This module is the messaging half of lib/watch.py -- `watch.py` itself stays
stdlib-only at load and reaches it lazily through its `_msg()`, so
`python lib/watch.py serve` never imports `lib.*`. It holds the page's two
actions, `send` and `answer` (the POST half, served at `/api/send` and
`/api/answer`), and the GET half: `thread` (one agent's thread, served at
`/api/thread/<address>` under the send key), `flights` (the messages that moved
in the last two minutes, served at `/api/flights` under the same key because its
bubbles carry text) and the text-free per-agent flags -- `flags_for`,
`agent_flags`, `run_flags` -- that the keyless `/api/runs` and `/api/run/<id>`
answers carry as `msg` (inbox, open question id, answered ask ids; no text).

A page note is an ordinary main note: the agent sees exactly `[Note from main ...]`
-- queue_main_note (lib/notes.py) is the ONE door, and `via="page"` marks only the
note's queued log line and the audit below, never the note body. `answer` is the
page's side of first-answer-wins: the same queue_main_note with `answer_q`, so a
question the CLI answered first comes back 409 (`already answered by main at HH:MM`)
and one the page took first comes back that way to the CLI.

`thread` (task 6) is the read half: ONE agent's message thread, oldest first -- the
notes and asks main and the page sent it (with their delivery state and who sent
them: the CLI names them "main", the page's `via="page"` line names them "you"), the
agent's replies to those asks, the findings it shared and the share notes it
received, and its ask_main questions (open, answered by whom, or dropped). Every
text is cut to TEXT_CUT characters and the answer keeps the last THREAD_MAX items;
`full=<key>` builds the items again uncut and hands back that one item. The read
path NEVER calls notes.resolve_address (it folds the whole events file uncached on
every call): agent_paths reads the pointer through notes._pointer and consults the
viewer's own cached incremental fold. Everything tolerates missing folders and files
(absent reads as nothing) and nothing in this module's read half ever writes.

`audit` is the whole of what the page leaves behind: one text-free line per ACCEPTED
action appended to lib/watch.py's page_actions_path() (page-actions.jsonl) --
{"t","action","address","id","len"} plus "q" when the action names a question. The
note's text is never here; `--next-ask` tells the main session these lines later.
Refusals are not audited: what did not go out left no note and no line.

The HTTP codes: 400 for a malformed request (bad address, bad kind, non-string or
empty text, bad q -- notes' usage refusals), 409 when the note could not go out at
all (the run ended, the inbox closed, the question already answered), and 500 as
watch.py's last resort when anything else raises.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
import threading
import time

if __package__ in (None, ""):
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from lib import asks, msgdir, notes, share_relay, watch  # noqa: E402


def audit(action, address, note_id, length, q=None) -> None:
    """One text-free line in page-actions.jsonl for one ACCEPTED action: the stamp,
    what was done, to which address, the note it queued, its length in characters,
    and the question when the action names one. Best effort (the page acted; a lost
    audit line never undoes a queued note)."""
    rec = {"t": round(time.time(), 3), "action": action, "address": address,
           "id": note_id, "len": int(length)}
    if q is not None:
        rec["q"] = q
    with contextlib.suppress(OSError):
        notes.append_jsonl(watch.page_actions_path(), rec)


def _fail(code, err) -> tuple[int, dict]:
    """A refusal as the page sees it: the HTTP code and one JSON answer naming its
    kind. The text never rides any of them."""
    return (code, {"ok": False, "error": err})


def _status(e) -> int:
    """A NotesError's HTTP code: a usage refusal is the page's fault (400), anything
    else -- an unavailable run, an already-answered question -- is a conflict (409)."""
    return 400 if e.code == notes.EXIT_USAGE else 409


def send(body: dict) -> tuple[int, dict]:
    """The page's `--send`/`--ask` (11.3): queue a main note of kind `note` or `ask`
    for `address` with `via="page"`, and audit the one that landed. A note with
    `urgent: true` is `--send --now` (steer now), audited as `steer`. Losing the answer
    race is not an error here: a plain note whose marker went to the CLI still sends,
    `answered` just says None."""
    address = body.get("address")
    kind = body.get("kind")
    text = body.get("text")
    urgent = body.get("urgent", False)
    if not isinstance(address, str) or not notes.valid_address(address):
        return _fail(400, "malformed address")
    if kind not in ("note", "ask"):
        return _fail(400, "kind must be note or ask")
    if not isinstance(urgent, bool):
        return _fail(400, "urgent must be true or false")
    if urgent and kind != "note":
        return _fail(400, "only a note can steer now")
    if not isinstance(text, str):
        return _fail(400, "text must be a string")
    try:
        res = notes.queue_main_note(address, text, kind=kind, via="page",
                                    urgent=urgent)
    except notes.NotesError as e:
        return _fail(_status(e), str(e))
    audit("steer" if urgent else kind, address, res["id"], len(text), q=res["answered"])
    return (200, {"ok": True, "id": res["id"], "state": "queued",
                  "answered": res["answered"]})


def answer(body: dict) -> tuple[int, dict]:
    """The page's `--answer-question` (11.3): queue a note that MUST answer the open
    question `q`, and audit it. First answer wins against the CLI at the marker, so a
    question the CLI answered first is a 409 naming who got there when."""
    address = body.get("address")
    text = body.get("text")
    if not isinstance(address, str) or not notes.valid_address(address):
        return _fail(400, "malformed address")
    if not isinstance(text, str):
        return _fail(400, "text must be a string")
    q = body.get("q")
    if not isinstance(q, str) or not asks.Q_RE.fullmatch(q):
        return _fail(400, "bad question id")
    try:
        res = notes.queue_main_note(address, text, kind="note", via="page",
                                    answer_q=q)
    except notes.NotesError as e:
        return _fail(_status(e), str(e))
    audit("answer", address, res["id"], len(text), q=q)
    return (200, {"ok": True, "id": res["id"], "state": "queued", "answered": q})


# ---------------------------------------------------------------- the thread (task 6)
THREAD_MAX = 50                # items one thread() hands back: the last N, oldest cut
TEXT_CUT = 2000                # characters of one item's text, unless full asks one
_CACHE_MAX = 512               # jsonl files remembered at once; past it the cache clears

_jsonl_cache = {}              # path -> (st_size, st_mtime_ns, records)
_jsonl_lock = threading.Lock()  # the viewer is threaded: the cache is shared


def _jsonl_cached(path) -> list[dict]:
    """One jsonl file as records, re-read only when it changed: the module cache
    keeps (st_size, st_mtime_ns, records) per path under the lock, and a matching
    stat hands back a COPY of the cached records (the caller may sort or slice
    them freely). A missing file or a symlink reads as no records; a line that
    does not parse to a dict (the torn tail a reader caught mid-append) is
    skipped. Split on b"\\n" alone (the findings_read rule): a text carrying an
    unescaped U+2028 must survive the read whole. Past _CACHE_MAX entries the
    cache is cleared before the new one lands: a re-read is cheap, unbounded
    memory is not."""
    try:
        st = os.stat(path)
    except OSError:
        return []                                      # absent (or unreadable): none
    if notes._is_link(path):
        return []                                      # reads never follow a link
    with _jsonl_lock:
        entry = _jsonl_cache.get(path)
        if entry is not None and entry[0] == st.st_size and entry[1] == st.st_mtime_ns:
            return list(entry[2])
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return []
    records = []
    for raw in data.split(b"\n"):
        raw = raw.strip()
        if not raw:
            continue
        try:
            rec = json.loads(raw)
        except (ValueError, RecursionError):   # a crash is "not JSON" too (asks.py)
            continue
        if isinstance(rec, dict):
            records.append(rec)
    with _jsonl_lock:
        if len(_jsonl_cache) >= _CACHE_MAX:
            _jsonl_cache.clear()
        _jsonl_cache[path] = (st.st_size, st.st_mtime_ns, records)
    return list(records)


def _read_body(path) -> dict | None:
    """One note or record file as a dict, or None: a symlink, an OSError (absent,
    a directory), bad JSON or a non-object all read as "not there" -- the thread
    reader never raises for a file it cannot trust."""
    if notes._is_link(path):
        return None
    try:
        with open(path, "rb") as fh:
            data = fh.read()
    except OSError:
        return None
    try:
        body = json.loads(data.decode("utf-8", "replace"))
    except (ValueError, RecursionError):       # a crash is "not JSON" too (asks.py)
        return None
    return body if isinstance(body, dict) else None


def paths_for(pointer, unit) -> dict:
    """The read paths of one agent, from its registry pointer -- PURE: no file is
    opened. The inbox rules are notes.resolve_address's (the single-shot's
    <watch_dir>/<id>.inbox, the until-done loop's RUN/inbox, a swarm/research
    unit's RUN/inbox/<unit>, a team agent's RUN/agents/<unit>/inbox), the msg dir
    is notes.msg_dir_for's; `name` is the unit, "coder" for an until-done loop
    and "agent" for a single-shot; `run_dir` is the run folder only for a kind
    that holds asks (asks.ASKS_KINDS -- a single-shot asks nothing). agent_paths
    vouches for the kind, the unit and the run_path before calling this."""
    kind = pointer.get("kind")
    run_id = pointer.get("id")
    run_path = pointer.get("run_path")
    if not isinstance(run_path, str) or not run_path:
        run_path = ""
    if kind == "agent":
        inbox = os.path.join(watch.watch_dir(), "%s.inbox" % run_id)
        run_dir = None                                  # a single-shot holds no asks
    elif kind == "until-done":
        inbox = os.path.join(run_path, "inbox")
        run_dir = run_path or None
    elif kind in ("swarm", "research"):
        inbox = os.path.join(run_path, "inbox", unit)
        run_dir = run_path or None
    elif kind == "team":
        inbox = os.path.join(run_path, "agents", unit, "inbox")
        run_dir = run_path or None
    else:
        raise LookupError("unknown run kind %r for %s" % (kind, run_id))
    if unit:
        name = unit
    elif kind == "until-done":
        name = "coder"
    else:
        name = "agent"
    return {"address": run_id if not unit else "%s/%s" % (run_id, unit),
            "name": name, "kind": kind, "inbox": inbox,
            "msg": notes.msg_dir_for(pointer, unit), "run_dir": run_dir,
            "pointer": pointer, "unit": unit}


def agent_paths(address) -> dict:
    """The validated read paths of one address -- and NOT through
    notes.resolve_address: that one folds the whole events file uncached on every
    call, and a page polling a thread must not cost a fold of its own. The
    pointer is read through notes._pointer; a swarm/research unit must be in the
    viewer's cached incremental fold (watch._fold_for), a team agent must have
    its RUN/agents/<unit>/inbox on disk. LookupError for everything the page may
    not read (the route turns it into the 404). Adds "unit_state": the folded
    state of a swarm/research unit, None for every other kind."""
    if not isinstance(address, str) or not notes.valid_address(address):
        raise LookupError("malformed address: %r" % (address,))
    run_id, unit = notes.split_address(address)
    pointer = notes._pointer(run_id)
    if pointer is None:
        raise LookupError("no such run: %s" % run_id)
    kind = pointer.get("kind")
    unit_state = None
    if kind in ("agent", "until-done"):
        if unit:
            raise LookupError("run %s (kind %s) has no units: %s"
                              % (run_id, kind, address))
        if kind == "agent":
            agent_id = pointer.get("id")      # msg_dir_for's own check, as LookupError
            if not isinstance(agent_id, str) or not agent_id:
                raise LookupError("pointer for %s has no run id" % run_id)
    elif kind in ("swarm", "research"):
        if not unit:
            raise LookupError("address a %s unit as <id>/<unit>: %s"
                              % (kind, address))
        units = watch._fold_for(pointer).get("units") or {}
        folded = units.get(unit)
        if not isinstance(folded, dict):
            raise LookupError("no such unit: %s" % address)
        unit_state = folded.get("state")
    elif kind == "team":
        if not unit:
            raise LookupError("address a team agent as <id>/<agent>: %s" % address)
    else:
        raise LookupError("unknown run kind %r for %s" % (kind, run_id))
    if kind != "agent":
        run_path = pointer.get("run_path")
        if not isinstance(run_path, str) or not run_path:
            raise LookupError("run %s has no run folder" % run_id)
        if kind == "team" and not os.path.isdir(
                os.path.join(run_path, "agents", unit, "inbox")):
            raise LookupError("no such agent: %s" % address)
    paths = paths_for(pointer, unit)
    paths["unit_state"] = unit_state
    return paths


def _running(paths) -> bool:
    """Is this agent still up: the pointer's `end` unset and its pid alive (the
    sender's own judge -- watch._alive answers True off POSIX), and for a
    swarm/research unit the folded unit state still "running"."""
    pointer = paths.get("pointer") or {}
    if pointer.get("end") is not None:
        return False
    if not notes.pid_alive(pointer.get("pid")):
        return False
    if paths.get("kind") in ("swarm", "research"):
        return paths.get("unit_state") == "running"
    return True


def _cut(text) -> tuple[str, bool]:
    """(the first TEXT_CUT characters, was it longer): the ONE cut every item's
    text passes through unless full builds it. A non-string is empty, never a
    TypeError."""
    if not isinstance(text, str):
        return "", False
    return text[:TEXT_CUT], len(text) > TEXT_CUT


def _num_t(value, now):
    """An item's `t` as a float: a JSON number rides, anything else (absent, a
    string, a bool, junk from a hand-edited line) reads as the caller's now --
    the (t, key) sort never crashes."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return float(now)
    return float(value)


def thread(address, now, full=None) -> dict:
    """The agent's message thread, oldest first: what main and the page sent it
    (delivery state and all: the LAST log line is the state, the FIRST its `via`
    -- "you" for a page send, "main" for the CLI), the agent's replies to those
    asks, the findings it shared (with the relay's receivers) and the share notes
    it received, and its ask_main questions (open, answered by whom, or dropped).
    A note also says whether it was `urgent`, and whether a turn was `interrupted`
    for it and in which `tool`; a reply's `via` is "side" when a side copy answered;
    `steer` is how many urgent notes this run still takes, 0 when it takes none.
    Every text is cut to TEXT_CUT (`cut` says so); the answer keeps the last
    THREAD_MAX items of `total`. With full=<key> the items are built the same way
    UNCUT and that one item comes back (LookupError when no item has the key).
    Reads only: a missing folder or file is nothing, and no note, marker or log
    line is ever written here."""
    paths = agent_paths(address)
    name = paths["name"]
    unit = paths["unit"]
    kind = paths["kind"]
    run_dir = paths["run_dir"]
    inbox = paths["inbox"]
    cutting = full is None

    def text_of(value):
        if cutting:
            return _cut(value)
        return (value if isinstance(value, str) else ""), False

    running = _running(paths)
    inbox_exists = os.path.isdir(inbox)
    closed = notes.is_closed(inbox)
    items, ask_items = [], []
    answers = {}                          # the answering note's id -> its q

    # -- the agent's ask_main questions (and the answer map a sent marker feeds)
    if run_dir is not None:
        for rec in _jsonl_cached(os.path.join(run_dir, asks.ASKS_DIR,
                                              asks.LOG_FILE)):
            if rec.get("asker") != address:
                continue
            ev = rec.get("ev")
            rid = rec.get("id")
            if not isinstance(rid, str) or not notes.NOTE_ID_RE.fullmatch(rid):
                continue                  # no record id the writer could have made:
                                          # no file to read, no key to build
            q = by = at = reason = None
            if ev == "question_admitted":
                if isinstance(rec.get("q"), str) and asks.Q_RE.fullmatch(rec["q"]):
                    q = rec["q"]
                marker = asks.read_marker(run_dir, q) if q is not None else None
                if marker is not None and marker.get("state") == "sent":
                    qstate = "answered"
                    by = "you" if marker.get("by") == "page" else "main"
                    at = _num_t(marker.get("t"), now)
                    note = marker.get("note")
                    if isinstance(note, str):
                        answers[note] = q
                elif running:
                    qstate = "open"
                else:
                    qstate = "unanswered"
            elif ev == "question_dropped":
                qstate = "dropped"
                reason = rec.get("reason")
            else:
                continue
            body = _read_body(os.path.join(paths["msg"], msgdir.OUT_DIR,
                                           msgdir.TAKEN, "%s.json" % rid)) or {}
            question = body.get("question")
            options = body.get("options")
            if not isinstance(options, (list, tuple)):
                options = []
            text, cut = text_of(question if isinstance(question, str) else "")
            items.append({"key": "question:%s" % rid, "kind": "question",
                          "id": rid, "q": q, "t": _num_t(rec.get("t"), now),
                          "who": name, "text": text, "cut": cut,
                          "options": [o for o in options if isinstance(o, str)],
                          "qstate": qstate, "by": by, "at": at, "reason": reason})

    # -- what main and the page sent: the inbox log grouped by note id, the body
    # read from whichever state folder still holds it (a harness note is the
    # harness's voice, never part of the conversation)
    first, last, order = {}, {}, []
    stops = {}                            # id -> the last line that says what was cut
    for rec in notes.read_log(inbox):
        nid = rec.get("id")
        if not isinstance(nid, str) or not notes.NOTE_ID_RE.fullmatch(nid):
            continue                          # notes.latest_states' rule: an id the
        if nid not in first:                  # writer cannot have made builds no path
            first[nid] = rec
            order.append(nid)
        last[nid] = rec
        if "interrupted" in rec:
            stops[nid] = rec
    for nid in order:
        body = None
        for folder in (notes.NEW, notes.DELIVERED, notes.UNDELIVERED):
            body = _read_body(os.path.join(inbox, folder, "%s.json" % nid))
            if body is not None:
                break
        if body is None:
            continue
        frm = body.get("from")
        if frm == "harness":
            continue
        body_kind = body.get("kind")
        if body_kind not in ("note", "ask", "share"):
            body_kind = "note"            # a phase 1 body is a plain note
        text, cut = text_of(body.get("text"))
        base = {"id": nid, "t": _num_t(first[nid].get("t"), now), "text": text,
                "cut": cut, "state": last[nid].get("state"),
                "state_t": _num_t(last[nid].get("t"), now),
                "reason": last[nid].get("reason")}
        if body_kind in ("note", "ask") and frm == "main":
            item = dict(base, key="%s:%s" % (body_kind, nid), kind=body_kind,
                        who="you" if first[nid].get("via") == "page" else "main",
                        answers=answers.get(nid))
            if body_kind == "ask":
                ask_items.append(item)
            else:
                stop = stops.get(nid, {})
                tool = stop.get("tool")
                item.update(urgent=body.get("urgent") is True,
                            interrupted=stop.get("interrupted") is True,
                            tool=tool if isinstance(tool, str) else None)
            items.append(item)
        elif body_kind == "share" and isinstance(frm, str) \
                and frm.startswith("unit "):
            items.append(dict(base, key="share_in:%s" % nid, kind="share_in",
                              who=frm[len("unit "):]))

    # -- the agent's replies: an ask is answered when its reply file exists,
    # ended when nobody is left to write one, waiting while it runs
    for item in ask_items:
        reply = msgdir.read_reply(paths["msg"], item["id"])
        if reply is None:
            item["reply"] = "ended" if (not running or closed) else "waiting"
        else:
            item["reply"] = "answered"
            text, cut = text_of(reply.get("text"))
            items.append({"key": "reply:%s" % item["id"], "kind": "reply",
                          "id": item["id"], "reply_to": item["id"],
                          "t": _num_t(reply.get("t"), now), "who": name,
                          "text": text, "cut": cut,
                          "via": "side" if reply.get("via") == "side" else None})

    # -- the findings this unit shared out (a swarm/research unit only): the
    # phase findings it sent, with the receivers off the relay's share_queued
    if run_dir is not None and kind in ("swarm", "research"):
        receivers = {}
        for rec in _jsonl_cached(os.path.join(run_dir, msgdir.MSG_DIR,
                                              share_relay.RELAY_LOG)):
            if rec.get("ev") == "share_queued":
                fid, to = rec.get("finding"), rec.get("to")
                if isinstance(fid, str) and isinstance(to, str):
                    receivers.setdefault(fid, set()).add(to)
        try:
            pids = sorted(os.listdir(os.path.join(run_dir, msgdir.MSG_DIR,
                                                  msgdir.PHASES_DIR)))
        except OSError:
            pids = []
        for pid in pids:
            for finding in msgdir.findings_read(run_dir, pid):
                if finding.get("sender") != unit:
                    continue
                fid = finding.get("id")
                if not isinstance(fid, str):
                    continue              # a finding with no id keys nothing
                text, cut = text_of(finding.get("text"))
                items.append({"key": "share_out:%s" % fid, "kind": "share_out",
                              "id": fid, "t": _num_t(finding.get("t"), now),
                              "who": name, "text": text, "cut": cut,
                              "to": sorted(receivers.get(fid, ()))})

    items.sort(key=lambda it: (it["t"], it["key"]))
    if full is not None:
        for item in items:
            if item["key"] == full:
                return {"item": item}
        raise LookupError("no such thread item: %r" % (full,))
    total = len(items)
    can_send = running and inbox_exists and not closed
    limit = notes.steer_max()
    left = max(0, limit - notes.steers_used(inbox)) if can_send else 0
    return {"address": address, "name": name, "running": running,
            "inbox": inbox_exists,
            "can_send": can_send,
            "steer": {"left": left, "max": limit},
            "why": "messaging off" if not inbox_exists else (
                "finished" if not running else None),
            "items": items[-THREAD_MAX:], "total": total}


# ------------------------------------------------- the office scene (task 7)
BUBBLE_CUT = 60                # characters of one flight bubble (the page adds the "…")
FLIGHT_WINDOW = 120.0          # seconds one /api/flights poll looks back
REPLIES_SHOW = 5               # answered page asks one agent's flags name


def flags_for(paths, running) -> dict:
    """The text-free per-agent flags the office scene polls, from a paths_for /
    agent_paths dict and the caller's own judge of whether the agent runs: does
    it have an inbox, is one of its ask_main questions still open (the FIRST,
    while it runs, or None), and which of the page's asks did it answer (the
    ids in log order, the last REPLIES_SHOW). A page ask is an ask whose FIRST
    log line carries via == "page" (queue_main_note's rule: the mark rides the
    queued line only) and whose reply file exists in the msg dir. Nothing here
    carries a character of message text."""
    inbox = paths["inbox"]
    has_inbox = isinstance(inbox, str) and bool(inbox) and os.path.isdir(inbox)
    open_q = None
    run_dir = paths["run_dir"]
    if run_dir and running:
        open_ = asks.open_questions(run_dir, paths["address"])
        if open_:
            open_q = open_[0]
    replies = []
    first, order = {}, []
    for rec in _jsonl_cached(os.path.join(inbox, notes.LOG_FILE)):
        nid = rec.get("id")
        if not isinstance(nid, str) or not notes.NOTE_ID_RE.fullmatch(nid):
            continue                            # notes.latest_states' rule: an id the
        if nid not in first:                    # writer cannot have made names no
            first[nid] = rec                    # file the reader may join to
            order.append(nid)
    msg = paths["msg"]
    for nid in order:
        if first[nid].get("via") != "page":
            continue
        body = None
        for folder in (notes.NEW, notes.DELIVERED, notes.UNDELIVERED):
            body = _read_body(os.path.join(inbox, folder, "%s.json" % nid))
            if body is not None:
                break
        if body is None or body.get("kind") != "ask":
            continue                            # the page's notes are not asks
        if msgdir.read_reply(msg, nid) is not None:
            replies.append(nid)
    return {"inbox": has_inbox, "open_q": open_q,
            "replies": replies[-REPLIES_SHOW:]}


def agent_flags(address) -> dict:
    """One address's flags by its own validated paths (agent_paths' judge and
    the sender's own _running); an address the page may not read is no
    messaging at all -- a LookupError answers the empty flags, never a raise."""
    try:
        paths = agent_paths(address)
    except LookupError:
        return {"inbox": False, "open_q": None, "replies": []}
    return flags_for(paths, _running(paths))


def run_flags(st) -> dict:
    """{address: flags} for every AGENT THE OFFICE SCENE SHOWS of one run entry
    (a run_state / list_runs dict: the pointer plus `state` and the folded
    `units`). The poll runs this every 2.5 s over every running card, so it
    NEVER calls notes.resolve_address or agent_paths (both re-fold the events
    file per agent): the paths are built with paths_for(st, unit) and the one
    fact _running would dig for -- running -- is read off `st` itself. A
    single-shot or a coder loop is its run's one agent (running == the run's
    state); a swarm/research/team entry shows its RUNNING units in the fold's
    order, MOODS_SHOW at most, each taken as running. Any other kind or a
    missing id is the empty dict; a run whose folder is gone reads as no agent
    with messaging, never as a raise."""
    if not isinstance(st, dict):
        return {}
    kind = st.get("kind")
    run_id = st.get("id")
    if not isinstance(run_id, str) or not run_id:
        return {}
    if kind != "agent":
        run_path = st.get("run_path")
        if not isinstance(run_path, str) or not run_path:
            return {}                            # agent_paths' own refusal, as none
    flags = {}
    if kind in ("agent", "until-done"):
        flags[run_id] = flags_for(paths_for(st, None),
                                  st.get("state") == "running")
    elif kind in ("swarm", "research", "team"):
        units = st.get("units")
        if not isinstance(units, dict):
            return {}
        for name, unit in units.items():
            if not isinstance(name, str) or not watch.UNIT_NAME.fullmatch(name):
                continue                          # the fold is untrusted data: a
                                                  # name outside notes.ADDRESS_RE's
                                                  # unit rule (start alphanumeric,
                                                  # no /, no ..) is no unit -- it
                                                  # would aim paths_for outside the
                                                  # run and eat a MOODS_SHOW slot
                                                  # (watch._unit_activity_file's rule)
            if not isinstance(unit, dict) or unit.get("state") != "running":
                continue
            if len(flags) >= watch.MOODS_SHOW:
                break
            flags["%s/%s" % (run_id, name)] = flags_for(paths_for(st, name), True)
    return flags


def _bubble(text) -> str:
    """The first BUBBLE_CUT characters of one flight bubble (the page adds the
    ellipsis). A non-string is empty, never a TypeError."""
    return (text if isinstance(text, str) else "")[:BUBBLE_CUT]


def _dir_names(path) -> list[str]:
    """The directory names under `path`, sorted; a missing or unreadable folder
    (or a symlink, which reads never follow) is no names."""
    if notes._is_link(path):
        return []
    try:
        names = sorted(os.listdir(path))
    except OSError:
        return []
    return [n for n in names if os.path.isdir(os.path.join(path, n))]


def _live_pointers():
    """(run id, pointer) for every registry entry the poll reads: a valid id, a
    dict body, end unset. The folder itself missing reads as no runs."""
    out = []
    try:
        names = os.listdir(watch.watch_dir())
    except OSError:
        return out
    for name in names:
        if not name.endswith(".json"):
            continue
        run_id = name[:-len(".json")]
        if not watch.ID_RE.fullmatch(run_id):
            continue
        pointer = _read_body(os.path.join(watch.watch_dir(), name))
        if pointer is None or pointer.get("end") is not None:
            continue
        out.append((run_id, pointer))
    return out


def _agent_flights(events, paths, run_id, cutoff, now) -> None:
    """One agent's flights: every delivered main note or ask (n:<id>, sent "you"
    when its first log line carries via == "page"), every delivered share note
    (s:<id>, from the sending unit), and every reply the agent published to a
    main ask (r:<ask id>, flying back "you" when the page asked). A note whose
    body the folders no longer hold names no kind and flies nowhere."""
    inbox = paths["inbox"]
    name = paths["name"]
    first, delivered, order = {}, {}, []
    for rec in _jsonl_cached(os.path.join(inbox, notes.LOG_FILE)):
        nid = rec.get("id")
        if not isinstance(nid, str) or not notes.NOTE_ID_RE.fullmatch(nid):
            continue                              # the thread's own id rule
        if nid not in first:
            first[nid] = rec
            order.append(nid)
        if rec.get("state") == notes.DELIVERED:
            delivered[nid] = rec                  # the LAST delivered line's t
    for nid in order:
        body = None
        for folder in (notes.NEW, notes.DELIVERED, notes.UNDELIVERED):
            body = _read_body(os.path.join(inbox, folder, "%s.json" % nid))
            if body is not None:
                break
        if body is None:
            continue
        frm = body.get("from")
        kind = body.get("kind")
        if kind not in ("note", "ask", "share"):
            kind = "note"                           # a phase 1 body is a plain note
        dl = delivered.get(nid)
        if dl is not None:
            t = _num_t(dl.get("t"), now)
            if t >= cutoff:
                if kind in ("note", "ask") and frm == "main":
                    events.append({"key": "n:%s" % nid, "t": t, "run": run_id,
                                   "kind": kind,
                                   "from": "you" if first[nid].get("via") == "page"
                                   else "main",
                                   "to": name, "text": _bubble(body.get("text"))})
                elif kind == "share" and isinstance(frm, str) \
                        and frm.startswith("unit "):
                    events.append({"key": "s:%s" % nid, "t": t, "run": run_id,
                                   "kind": "share", "from": frm[len("unit "):],
                                   "to": name, "text": _bubble(body.get("text"))})
        if kind == "ask" and frm == "main":
            reply = msgdir.read_reply(paths["msg"], nid)
            if reply is not None:
                t = _num_t(reply.get("t"), now)
                if t >= cutoff:
                    events.append({"key": "r:%s" % nid, "t": t, "run": run_id,
                                   "kind": "reply", "from": name,
                                   "to": "you" if first[nid].get("via") == "page"
                                   else "main",
                                   "text": _bubble(reply.get("text"))})


def _question_flights(events, pointer, run_id, run_dir, cutoff, now) -> None:
    """One run's ask_main questions admitted in the window (q:<run id>:<q>, from
    the asker's desk to main, the taken record's question in the bubble): the
    asks log is ONE file per run, so the poll reads it once here, never once
    per unit."""
    for rec in _jsonl_cached(os.path.join(run_dir, asks.ASKS_DIR, asks.LOG_FILE)):
        if rec.get("ev") != "question_admitted":
            continue
        q = rec.get("q")
        asker = rec.get("asker")
        rid = rec.get("id")
        if not isinstance(q, str) or not asks.Q_RE.fullmatch(q):
            continue
        if not isinstance(asker, str) or not notes.valid_address(asker):
            continue
        if not isinstance(rid, str) or not notes.NOTE_ID_RE.fullmatch(rid):
            continue                                # no id, no record to read
        t = _num_t(rec.get("t"), now)
        if t < cutoff:
            continue
        asker_run, asker_unit = notes.split_address(asker)
        kind = pointer.get("kind")
        msg = None
        if asker_run == run_id:
            if kind == "until-done":
                msg = paths_for(pointer, None)["msg"]
            elif asker_unit:
                msg = paths_for(pointer, asker_unit)["msg"]
        desk = asker_unit or ("coder" if kind == "until-done" else "agent")
        record = {}
        if msg is not None:
            record = _read_body(os.path.join(msg, msgdir.OUT_DIR, msgdir.TAKEN,
                                             "%s.json" % rid)) or {}
        events.append({"key": "q:%s:%s" % (run_id, q), "t": t, "run": run_id,
                       "kind": "question", "from": desk, "to": "main",
                       "text": _bubble(record.get("question"))})


def _run_flights(events, pointer, run_id, cutoff, now) -> None:
    """One run's flights: the notes, shares and replies of every agent the page
    shows (the run itself for a single-shot or a coder loop, every dir under
    RUN/inbox/ for a swarm or research unit, every dir under RUN/agents/ with
    an inbox for a team), and the questions the run's asks log admitted. The
    paths are built with paths_for -- never resolve_address, never a fold."""
    kind = pointer.get("kind")
    run_path = pointer.get("run_path")
    if not isinstance(run_path, str) or not run_path:
        run_path = ""
    if kind == "agent":
        agents = [paths_for(pointer, None)]
    elif kind == "until-done":
        agents = [paths_for(pointer, None)] if run_path else []
    elif kind in ("swarm", "research"):
        agents = [paths_for(pointer, name)
                  for name in _dir_names(os.path.join(run_path, "inbox"))] \
            if run_path else []
    elif kind == "team":
        base = os.path.join(run_path, "agents")
        agents = [paths_for(pointer, name) for name in _dir_names(base)
                  if os.path.isdir(os.path.join(base, name, "inbox"))] \
            if run_path else []
    else:
        return
    for paths in agents:
        _agent_flights(events, paths, run_id, cutoff, now)
    if run_path and kind in asks.ASKS_KINDS:
        _question_flights(events, pointer, run_id, run_path, cutoff, now)


def flights(now, window=FLIGHT_WINDOW) -> list[dict]:
    """Every message that moved in the last `window` seconds, oldest first (the
    newest flight last): a delivered main note or ask, a delivered share note,
    a reply to a main ask and a question admitted by the asks log -- each one
    dict naming its kind, who sent it, which desk it lands on and its first
    BUBBLE_CUT characters, beside its key, stamp and run. The desk names are
    the page's own: the unit, "coder" for a loop, "agent" for a single-shot.
    Read-only and tolerant: every jsonl comes through the module cache, a gone
    folder or a tampered pointer is nothing, and a run whose pointer has an end
    set flies no envelopes at all."""
    cutoff = now - window
    events = []
    for run_id, pointer in _live_pointers():
        try:
            _run_flights(events, pointer, run_id, cutoff, now)
        except Exception:                     # a broken pointer never kills the
            continue                          # poll: that run simply flies nothing
    events.sort(key=lambda ev: (ev["t"], ev["key"]))
    return events
