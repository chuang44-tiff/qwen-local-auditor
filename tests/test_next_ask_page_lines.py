"""--next-ask tells the main session what the user sent from the watch page
(phase 3, task 4): one short `page: ...` line per action on that run since the
last telling, on STDERR; stdout stays exactly the claimed path.

The audit log is written by a later task -- these tests plant lines directly
at watch.page_actions_path() (the dir is created first). The run folder comes
from test_asks.make_run (asks.init_run); the CLI half uses test_asks_cli's
setup/write_pointer and drives asks.main in-process with capsys, so no test
sleeps longer than the 1 s --wait. XDG_CACHE_HOME points at the test's own
cache and QWEN_CONFIG at a missing file: no read or write reaches the
developer's real watch dir or config."""
import json
import os
import sys
import time

import pytest

from lib import asks, watch
from test_asks import make_run
from test_asks_cli import (JOIN_TIMEOUT, RUN_ID, lease_path, setup,
                           start_listener, wait_for)

posix_only = pytest.mark.skipif(sys.platform == "win32",
                                reason="symlinks are POSIX")


@pytest.fixture(autouse=True)
def _watch_env(monkeypatch, tmp_path):
    """The whole module runs against this cache home and a config that does
    not exist, never the developer's real watch dir or settings."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    monkeypatch.setenv("QWEN_CONFIG", str(tmp_path / "no-such-config"))


def seen_path(run):
    return os.path.join(run, asks.ASKS_DIR, asks.PAGE_SEEN_FILE)


def lock_path(run):
    return os.path.join(run, asks.ASKS_DIR, asks.PAGE_SEEN_LOCK)


def write_audit(*recs):
    """Append the records to <watch_dir>/page-actions.jsonl, one JSON line
    each -- exactly what the server's POST handler will do in a later task."""
    path = watch.page_actions_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "ab") as fh:
        for rec in recs:
            fh.write(json.dumps(rec).encode("utf-8") + b"\n")
    return path


def read_seen(run):
    with open(seen_path(run), "rb") as fh:
        return json.loads(fh.read().decode("utf-8"))


# ----------------------------------------------------------------- the one line

def test_page_line_formats():
    t = 1764600000.123
    clock = time.strftime("%H:%M", time.localtime(t))   # the same call page_line makes
    note = {"t": t, "action": "note", "address": "%s/alpha" % RUN_ID,
            "id": "1-abcdef", "len": 212}
    assert asks.page_line(note) == ("page: note to %s/alpha at %s (212 chars)"
                                    % (RUN_ID, clock))
    ask = {"t": t, "action": "ask", "address": RUN_ID,
           "id": "2-abcdef", "len": 5}
    assert asks.page_line(ask) == ("page: ask 2-abcdef to %s at %s (5 chars)"
                                   % (RUN_ID, clock))
    answer = {"t": t, "action": "answer", "address": "%s/beta" % RUN_ID,
              "id": "3-abcdef", "q": "q3", "len": 1}
    assert asks.page_line(answer) == ("page: answer q3 to %s/beta at %s (1 chars)"
                                      % (RUN_ID, clock))


def test_a_steer_from_the_page_is_told(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    rec = {"t": 1764600000.1, "action": "steer", "address": RUN_ID, "id": "1-a",
           "len": 7}
    write_audit(rec)
    clock = time.strftime("%H:%M", time.localtime(rec["t"]))
    assert asks.page_lines(run, RUN_ID) == [
        "page: steer to %s at %s (7 chars)" % (RUN_ID, clock)]


# ------------------------------------------------------------------- page_lines

def test_page_lines_filter_run_and_advance_cursor(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    t1, t2 = 1764600000.100, 1764600002.500
    mine_a = {"t": t1, "action": "note", "address": RUN_ID, "id": "1-a", "len": 10}
    theirs = {"t": t1 + 0.2, "action": "note", "address": "000000000000",
              "id": "2-a", "len": 11}                      # another run's: not told
    mine_b = {"t": t2, "action": "ask", "address": "%s/alpha" % RUN_ID,
              "id": "3-a", "len": 12}
    write_audit(mine_a, theirs, mine_b)
    assert asks.page_lines(run, RUN_ID) == [asks.page_line(mine_a),
                                            asks.page_line(mine_b)]
    assert read_seen(run) == {"t": t2}                     # the second kept line's t


def test_page_lines_once_across_two_calls(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    t1 = 1764600000.1
    write_audit({"t": t1, "action": "note", "address": RUN_ID, "id": "1-a",
                 "len": 3})
    assert len(asks.page_lines(run, RUN_ID)) == 1          # the first call tells it
    assert asks.page_lines(run, RUN_ID) == []              # already told
    late = {"t": t1 + 3600.0, "action": "answer", "address": RUN_ID,
            "id": "2-a", "q": "q1", "len": 4}
    write_audit(late)                                      # appended in between
    assert asks.page_lines(run, RUN_ID) == [asks.page_line(late)]


def test_page_lines_busy_lock_returns_nothing(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    rec = {"t": 1764600000.1, "action": "note", "address": RUN_ID,
           "id": "1-a", "len": 3}
    write_audit(rec)
    lock = lock_path(run)
    with open(lock, "wb") as fh:
        fh.write(b"")                                      # someone else is telling
    assert asks.page_lines(run, RUN_ID) == []              # busy: no lines ...
    assert not os.path.lexists(seen_path(run))             # ... and no cursor move
    assert os.path.lexists(lock)                           # the lock was left alone
    old = time.time() - 60.0                               # far over PAGE_SEEN_STALE
    os.utime(lock, (old, old))                             # its holder crashed
    assert asks.page_lines(run, RUN_ID) == [asks.page_line(rec)]   # taken over
    assert not os.path.lexists(lock)                       # gone on the way out
    assert read_seen(run) == {"t": rec["t"]}


def test_missing_audit_log_is_no_lines(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)                 # no page-actions.jsonl at all
    assert asks.page_lines(run, RUN_ID) == []
    assert not os.path.lexists(seen_path(run))             # no cursor created either
    assert not os.path.lexists(lock_path(run))             # and the lock went


# ------------------------------------------------------------- --next-ask prints

def test_next_ask_prints_page_lines_on_stderr_only(tmp_path, monkeypatch, capsys):
    run = setup(tmp_path, monkeypatch)
    asks.write_ask(run, 3, "the stuck round's body is never printed")
    rec = {"t": time.time(), "action": "note", "address": "%s/alpha" % RUN_ID,
           "id": "1-abcdef", "len": 40}
    write_audit(rec)
    assert asks.main(["next-ask", RUN_ID, "--wait", "1"]) == 0
    cap = capsys.readouterr()
    assert cap.out.strip() == os.path.join(run, asks.ASKS_DIR, asks.CLAIMED, "3.md")
    assert "page:" not in cap.out                          # stdout: only the path
    assert "page: note to " in cap.err                     # stderr: the tell
    assert cap.err == asks.page_line(rec) + "\n"           # the one line, whole


def test_next_ask_release_prints_none(tmp_path, monkeypatch, capsys):
    run = setup(tmp_path, monkeypatch)
    write_audit({"t": time.time(), "action": "note", "address": RUN_ID,
                 "id": "1-a", "len": 7})                   # a line waits untold
    assert asks.main(["next-ask", RUN_ID, "--release"]) == 0
    cap = capsys.readouterr()
    assert "page:" not in cap.err                          # --release tells nothing
    assert "page:" not in cap.out
    assert not os.path.lexists(seen_path(run))             # and the cursor untouched
    assert not os.path.lexists(lock_path(run))             # ... nor a lock taken


def test_next_ask_ended_during_wait_prints_page_lines(tmp_path, monkeypatch):
    # the in-loop `run ended` (11) is a tell site too: the waiter reads the
    # page log before its verdict (POLL patched fast -- nothing idles past 1 s)
    run = setup(tmp_path, monkeypatch)
    monkeypatch.setattr(asks, "POLL", 0.05)
    box, th = start_listener("next-ask", RUN_ID, "--wait", "10")
    wait_for(lambda: os.path.lexists(lease_path(run)),
             message="the listener never stamped a lease")
    rec = {"t": time.time(), "action": "note", "address": "%s/alpha" % RUN_ID,
           "id": "7-abcdef", "len": 8}
    write_audit(rec)                                       # the line lands first...
    open(asks.ended_path(run), "a").close()                # ... then the loop ends
    th.join(timeout=JOIN_TIMEOUT)
    assert not th.is_alive()
    assert box["rc"] == 11
    assert box["err"] == asks.page_line(rec) + "\nrun ended\n"
    assert read_seen(run) == {"t": rec["t"]}               # told once, cursor moved


def test_next_ask_ended_before_start_still_tells(tmp_path, monkeypatch, capsys):
    # the early `run ended` (11) is a return after the resolve too: the tell
    # comes first, the verdict after, and stdout stays empty
    setup(tmp_path, monkeypatch, ended=True)
    rec = {"t": time.time(), "action": "ask", "address": RUN_ID,
           "id": "4-abcdef", "len": 9}
    write_audit(rec)
    assert asks.main(["next-ask", RUN_ID]) == 11
    cap = capsys.readouterr()
    assert cap.out == ""
    assert cap.err == asks.page_line(rec) + "\nrun ended\n"


def test_next_ask_wait_over_prints_then_no_ask_yet(tmp_path, monkeypatch, capsys):
    # no ask at all: the 1 s wait runs out, and the (one) tell precedes the 10
    setup(tmp_path, monkeypatch)
    rec = {"t": time.time(), "action": "answer", "address": "%s/alpha" % RUN_ID,
           "id": "5-abcdef", "q": "q2", "len": 11}
    write_audit(rec)
    assert asks.main(["next-ask", RUN_ID, "--wait", "1"]) == 10
    cap = capsys.readouterr()
    assert cap.out == ""
    assert cap.err == asks.page_line(rec) + "\nno ask yet\n"


def test_next_ask_lease_vanish_prints_page_lines(tmp_path, monkeypatch, capsys):
    # the fourth tell site: --release under a waiting listener makes IT tell
    # (fast-polling like test_listener_refreshes_lease, so nothing idles past 1 s)
    run = setup(tmp_path, monkeypatch)
    monkeypatch.setattr(asks, "POLL", 0.05)
    box, th = start_listener("next-ask", RUN_ID, "--wait", "10")
    wait_for(lambda: os.path.lexists(lease_path(run)),
             message="the listener never stamped a lease")
    rec = {"t": time.time(), "action": "note", "address": RUN_ID,
           "id": "6-abcdef", "len": 6}
    write_audit(rec)
    assert asks.main(["next-ask", RUN_ID, "--release"]) == 0
    th.join(timeout=JOIN_TIMEOUT)
    assert not th.is_alive()
    assert box["rc"] == 10
    assert box["err"] == asks.page_line(rec) + "\nno ask yet\n"
    # the told line is spent: a later waiter starts from the advanced cursor
    assert read_seen(run) == {"t": rec["t"]}


# ----------------------------------------------------------------- edge probes

def test_page_lines_missing_run_answers_empty(tmp_path, monkeypatch):
    # no asks/ folder to take the lock in: [] and no raise, nothing is created
    assert asks.page_lines(str(tmp_path / "no-such-run"), RUN_ID) == []
    assert not (tmp_path / "no-such-run").exists()


def test_page_lines_empty_junk_and_malformed_lines(tmp_path, monkeypatch):
    # the file is the SERVER's (a later task): blank, non-JSON, non-UTF-8,
    # non-dict, unknown action, non-str address and a t-less line are simply
    # not actions -- only the one well-formed record of this run is told
    run = make_run(tmp_path, monkeypatch)
    path = watch.page_actions_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    good = {"t": 1764600000.5, "action": "note", "address": "%s/alpha" % RUN_ID,
            "id": "1-a", "len": 2}
    with open(path, "wb") as fh:
        fh.write(b"\n")
        fh.write(b"not json at all\n")
        fh.write(b"\xff\xfe\n")                             # not UTF-8 at all
        fh.write(b"[1, 2]\n")                               # JSON, not a dict
        fh.write(json.dumps({"t": 1.0, "action": "poke",
                             "address": RUN_ID, "id": "x", "len": 1}).encode() + b"\n")
        fh.write(json.dumps({"t": 2.0, "action": "note",
                             "address": 7, "id": "y", "len": 1}).encode() + b"\n")
        fh.write(json.dumps({"action": "note", "address": RUN_ID,
                             "id": "z", "len": 1}).encode() + b"\n")  # no t
        fh.write(json.dumps(good).encode() + b"\n")
    assert asks.page_lines(run, RUN_ID) == [asks.page_line(good)]
    assert read_seen(run) == {"t": good["t"]}


def test_page_lines_empty_log_tells_and_cursors_nothing(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    path = watch.page_actions_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "wb").close()                                # exists, zero bytes
    assert asks.page_lines(run, RUN_ID) == []
    assert not os.path.lexists(seen_path(run))              # no cursor for nothing


@posix_only
def test_page_lines_symlinked_audit_log_refused(tmp_path, monkeypatch):
    # a planted link at the audit path is not followed: no lines, and the
    # target is left alone (the _is_link refusal every reader here keeps)
    run = make_run(tmp_path, monkeypatch)
    real = tmp_path / "elsewhere.jsonl"
    real.write_bytes(json.dumps({"t": 1.0, "action": "note", "address": RUN_ID,
                                 "id": "1-a", "len": 2}).encode("utf-8") + b"\n")
    path = watch.page_actions_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    os.symlink(str(real), str(path))
    assert asks.page_lines(run, RUN_ID) == []
    assert not os.path.lexists(seen_path(run))
    assert real.read_bytes().endswith(b"\n")                # the target untouched


def test_page_lines_garbage_cursor_reads_as_zero(tmp_path, monkeypatch):
    # an unreadable cursor is not a reason to mute the tell: 0.0, everything
    # above it is still to tell, and the write-back replaces the garbage
    run = make_run(tmp_path, monkeypatch)
    rec_a = {"t": 1764600000.1, "action": "note", "address": RUN_ID,
             "id": "1-a", "len": 3}
    rec_b = {"t": 1764600001.1, "action": "note", "address": RUN_ID,
             "id": "2-a", "len": 4}
    write_audit(rec_a, rec_b)
    asks.safe_write(seen_path(run), b"not json at all")
    assert asks.page_lines(run, RUN_ID) == [asks.page_line(rec_a),
                                            asks.page_line(rec_b)]
    assert read_seen(run) == {"t": rec_b["t"]}


@posix_only
def test_page_lines_planted_links_refused(tmp_path, monkeypatch):
    # a symlinked asks/ DIR: O_NOFOLLOW guards the final component only, so
    # the lock open would land inside the planted target -- refused outright
    # (the _acquire_admit_lock rule). A symlinked LOCK: refused by O_NOFOLLOW
    # itself, and never unlinked as if it were ours.
    write_audit({"t": 1764600000.1, "action": "note", "address": RUN_ID,
                 "id": "1-a", "len": 2})                   # would be told...
    run1 = tmp_path / "run1"
    run1.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    os.symlink(str(outside), str(run1 / asks.ASKS_DIR))
    assert asks.page_lines(str(run1), RUN_ID) == []
    assert os.listdir(str(outside)) == []                  # nothing built through it
    run2 = make_run(tmp_path, monkeypatch)
    target = tmp_path / "lock-target"
    target.write_bytes(b"")
    os.symlink(str(target), lock_path(run2))
    assert asks.page_lines(run2, RUN_ID) == []             # the lock link: refused
    assert target.read_bytes() == b""                      # never written through it
    assert os.path.lexists(lock_path(run2))                # not touched as "ours"
    assert not os.path.lexists(seen_path(run2))            # nothing told or cursed


def test_page_lines_directory_lock_is_not_spun_on(tmp_path, monkeypatch):
    # a planted DIRECTORY as the lock is not removable: the stale takeover
    # unlinks nothing, the single retry fails the same way, [] answers without
    # a raise and without spinning -- and the planted dir stays untouched
    run = make_run(tmp_path, monkeypatch)
    write_audit({"t": 1764600000.1, "action": "note", "address": RUN_ID,
                 "id": "1-a", "len": 2})
    lock = lock_path(run)
    os.mkdir(lock)
    old = time.time() - 60.0                               # "stale" by age alone
    os.utime(lock, (old, old))
    assert asks.page_lines(run, RUN_ID) == []
    assert os.path.isdir(lock)                             # still there, untouched
    assert not os.path.lexists(seen_path(run))


def test_page_lines_run_dir_with_spaces(tmp_path, monkeypatch):
    # a run folder path with spaces and non-ASCII is just a path: lock, cursor
    # and tell all work through it
    monkeypatch.delenv("QWEN_STREAM", raising=False)
    run = str(tmp_path / "my run ünïcode")
    assert asks.init_asks_only(run) is True
    rec = {"t": 1764600000.1, "action": "ask", "address": RUN_ID,
           "id": "1-a", "len": 5}
    write_audit(rec)
    assert asks.page_lines(run, RUN_ID) == [asks.page_line(rec)]
    assert read_seen(run) == {"t": rec["t"]}


def test_next_ask_malformed_line_silences_tell_not_the_claim(tmp_path, monkeypatch,
                                                             capsys):
    # an answer record without "q" breaks the writer's schema (a later task):
    # the tell is suppressed and the CLAIM survives (0, stdout only the path).
    # Spec order: the cursor moves FIRST, the lines are returned after -- so
    # the raising batch is spent (kept[-1]'s t is the cursor even though the
    # raise ate the return), the lock still goes with the raise
    run = setup(tmp_path, monkeypatch)
    asks.write_ask(run, 4, "body")
    path = watch.page_actions_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(json.dumps({"t": 1764600000.1, "action": "answer",
                             "address": RUN_ID, "id": "1-a",
                             "len": 2}).encode() + b"\n")  # no "q": page_line dies
        fh.write(json.dumps({"t": 1764600001.1, "action": "note",
                             "address": RUN_ID, "id": "2-a",
                             "len": 3}).encode() + b"\n")  # last kept t wins
    assert asks.main(["next-ask", RUN_ID, "--wait", "1"]) == 0
    cap = capsys.readouterr()
    assert cap.out.strip() == os.path.join(run, asks.ASKS_DIR, asks.CLAIMED, "4.md")
    assert "page:" not in cap.err                          # the whole tell silent
    assert not os.path.lexists(lock_path(run))             # lock freed even on the raise
    assert read_seen(run) == {"t": 1764600001.1}           # cursor moved first
    assert asks.page_lines(run, RUN_ID) == []              # that batch stays spent


def test_page_lines_bool_t_counts_as_a_number(tmp_path, monkeypatch):
    # True IS a number (True > 0.0 keeps the line, the spec's filter) -- and
    # the {"t": true} cursor it writes reads back as float(True) = 1.0, so the
    # line is told exactly once: True > 1.0 is False
    run = make_run(tmp_path, monkeypatch)
    rec = {"t": True, "action": "note", "address": RUN_ID, "id": "1-a", "len": 2}
    write_audit(rec)
    assert asks.page_lines(run, RUN_ID) == [asks.page_line(rec)]
    assert read_seen(run) == {"t": True}
    assert asks.page_lines(run, RUN_ID) == []
