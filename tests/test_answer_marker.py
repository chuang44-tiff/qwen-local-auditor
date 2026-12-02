"""The answer marker of lib/asks.py (spec 11.3, "first answer wins"): the
RUN/asks/answered/q<N> exclusive create, its claimed/sent staleness rules, the
finish and release, the log's admitted view and the per-asker open questions,
and the claim_oldest skip of an already-answered question.

The run folder comes from asks.init_asks_only; the admitted lines are written
with asks.log_event itself. XDG_CACHE_HOME points at the test's own cache so
no read ever looks at the developer's watch dir. Staleness comes from an
explicit t and the claim order from os.utime -- no test here sleeps."""
import json
import os
import pathlib
import subprocess
import sys
import threading
import time

import pytest

from lib import asks

posix_only = pytest.mark.skipif(sys.platform == "win32",
                                reason="symlinks and the uid check are POSIX")

ASKER_A = "ab12cd34ef56/alpha"
ASKER_B = "ab12cd34ef56/beta"

_SKILL_DIR = str(pathlib.Path(__file__).resolve().parents[1]
                 / "skill" / "local-auditor")
SCRIPT = ("import sys; sys.path.insert(0, %r); from lib import asks; "
          "print(asks.take_marker(sys.argv[1], 'q1', 'main'))" % (_SKILL_DIR,))


@pytest.fixture(autouse=True)
def _asks_questions_cache_home(monkeypatch, tmp_path):
    """Nothing here reads the registry, but the module's own helpers do read the
    watch dir: the whole module runs against this cache home, never the real
    one (the twin of test_asks_questions' fixture of the same name)."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))


def make_run(tmp_path, monkeypatch):
    """A run folder with the asks half of the layout (a swarm or research run
    is exactly this); the ambient QWEN_STREAM of the developer's shell never
    decides what the test sees."""
    monkeypatch.delenv("QWEN_STREAM", raising=False)
    run = tmp_path / "run"
    assert asks.init_asks_only(str(run)) is True
    return str(run)


def admit(run, q, asker, qid):
    """One admission on the asks log, exactly as admit_question logs it."""
    asks.log_event(run, "question_admitted", q=q, asker=asker, id=qid)


def write_raw_marker(run, q, rec):
    """A marker written by hand (bypassing take_marker) to plant an exact
    state/by/t; the answered folder may not exist yet."""
    path = asks.marker_path(run, q)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as fh:
        fh.write(json.dumps(rec).encode("utf-8"))


def read_raw_marker(run, q):
    with open(asks.marker_path(run, q), "rb") as fh:
        return json.loads(fh.read().decode("utf-8"))


# ----------------------------------------------------------------- the grammar

def test_marker_path_rejects_bad_q(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    for bad in ("q0", "1", "q1/../x", None):
        with pytest.raises(ValueError):
            asks.marker_path(run, bad)
    assert asks.marker_path(run, "q12").endswith(
        os.path.join("asks", "answered", "q12"))


# ----------------------------------------------------------------- taking once

def test_take_marker_once(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    assert asks.take_marker(run, "q1", "page") is True
    assert asks.take_marker(run, "q1", "main") is False   # the page answered first
    rec = asks.read_marker(run, "q1")
    assert rec["state"] == "claimed"
    assert rec["by"] == "page"
    assert rec["note"] is None


def test_take_marker_once_across_processes(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    procs = [subprocess.Popen([sys.executable, "-c", SCRIPT, run],
                              stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                              text=True)
             for _ in range(2)]
    outs = [p.communicate()[0].strip() for p in procs]
    assert sorted(outs) == ["False", "True"]              # exactly one won


# ------------------------------------------------------------------- staleness

def test_stale_claimed_marker_is_taken_over(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    write_raw_marker(run, "q1", {"state": "claimed", "by": "main",
                                 "t": time.time() - 120, "note": None})
    assert asks.read_marker(run, "q1") is None            # nobody holds it
    assert asks.take_marker(run, "q1", "page") is True    # the dead claim is free
    rec = asks.read_marker(run, "q1")
    assert rec["state"] == "claimed" and rec["by"] == "page"


def test_stale_takeover_has_one_winner(tmp_path, monkeypatch):
    """The takeover of a stale marker is a race of its own: two takers that
    both find the same corpse used to be able to BOTH win (A unlinked and
    created, B unlinked A's LIVE marker and created its own). The whole branch
    now runs under the answered/.takeover.lock flock, so the takers queue,
    exactly one comes back True, and the marker on disk names the winner's
    `by`. os.unlink sleeps 50 ms so the two takeovers really overlap in the
    window where the old code lost one; twenty rounds, because a race that
    is only sometimes lost is the dangerous kind -- the rounds run CONCURRENT
    (one run folder each), so the whole test costs about one round."""
    monkeypatch.delenv("QWEN_STREAM", raising=False)
    real_unlink = os.unlink

    def slow_unlink(path):
        real_unlink(path)
        time.sleep(0.05)

    monkeypatch.setattr(asks.os, "unlink", slow_unlink)

    def race(i, out):
        run = str(tmp_path / ("run%d" % i))
        assert asks.init_asks_only(run) is True
        write_raw_marker(run, "q1", {"state": "claimed", "by": "main",
                                     "t": time.time() - 2 * asks.MARKER_STALE,
                                     "note": None})
        won = {}

        def take(who):
            won[who] = asks.take_marker(run, "q1", who)

        takers = [threading.Thread(target=take, args=("page",)),
                  threading.Thread(target=take, args=("main",))]
        for t in takers:
            t.start()
        for t in takers:
            t.join()
        out[i] = (won, asks.read_marker(run, "q1"))

    results = [None] * 20                           # the twenty rounds at once
    rounds = [threading.Thread(target=race, args=(i, results))
              for i in range(20)]
    for t in rounds:
        t.start()
    for t in rounds:
        t.join(timeout=60)
    assert all(r is not None for r in results)      # no round stranded
    for won, rec in results:
        assert sorted(won.values()) == [False, True]  # exactly one winner
        assert rec is not None and rec["state"] == "claimed"
        assert rec["by"] == ("page" if won["page"] else "main")


def test_fast_take_never_touches_the_takeover_lock(tmp_path, monkeypatch):
    """The fast path (the exclusive create landing on the first try) takes no
    lock: answered/ holds exactly the marker, no .takeover.lock was ever made."""
    run = make_run(tmp_path, monkeypatch)
    assert asks.take_marker(run, "q1", "main") is True
    answered = os.path.join(run, asks.ASKS_DIR, asks.ANSWERED_DIR)
    assert sorted(os.listdir(answered)) == ["q1"]


def test_takeover_lock_held_means_no_takeover(tmp_path, monkeypatch):
    """The takeover lock's give-up branch: a live taker holding
    answered/.takeover.lock for the whole window is not stolen -- the takeover
    waits to TAKEOVER_LOCK_GIVEUP and comes back False, and the stale marker
    on disk is left exactly as it was. The window is shortened to prove the
    WAIT loop itself; the shipped constant's 2 s value is asserted beside it."""
    run = make_run(tmp_path, monkeypatch)
    assert asks.TAKEOVER_LOCK_GIVEUP == 2.0 and asks.TAKEOVER_LOCK_POLL == 0.02
    write_raw_marker(run, "q1", {"state": "claimed", "by": "main",
                                 "t": time.time() - 2 * asks.MARKER_STALE,
                                 "note": None})
    monkeypatch.setattr(asks, "TAKEOVER_LOCK_GIVEUP", 0.05)
    lock = os.path.join(run, asks.ASKS_DIR, asks.ANSWERED_DIR,
                        asks.TAKEOVER_LOCK_FILE)
    fd = os.open(lock, os.O_RDWR | os.O_CREAT, 0o600)
    assert asks._try_lock(fd) is True                     # ours, and held
    try:
        t0 = time.time()
        assert asks.take_marker(run, "q1", "page") is False
        # it really polled the 20 ms loop and gave up at the window, not at once
        assert 0.04 <= time.time() - t0 < 1.0
    finally:
        asks._unlock(fd)
        os.close(fd)
    rec = read_raw_marker(run, "q1")                      # the corpse untouched
    assert rec["state"] == "claimed" and rec["by"] == "main"


def test_sent_marker_never_stale(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    assert asks.take_marker(run, "q1", "page") is True
    asks.finish_marker(run, "q1", "1-abcdef")
    rec = read_raw_marker(run, "q1")
    rec["t"] = time.time() - 10_000                       # ancient, but sent
    with open(asks.marker_path(run, "q1"), "wb") as fh:
        fh.write(json.dumps(rec).encode("utf-8"))
    got = asks.read_marker(run, "q1")
    assert got is not None                                # the answer was sent
    assert got["state"] == "sent"
    assert got["note"] == "1-abcdef"
    assert got["by"] == "page"                            # finish kept the taker


# ---------------------------------------------------------------- finish, release

def test_finish_and_release(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    assert asks.take_marker(run, "q1", "main") is True
    asks.finish_marker(run, "q1", "1-abcdef")
    assert asks.read_marker(run, "q1")["state"] == "sent"
    asks.release_marker(run, "q1")                        # the send did not go
    assert asks.read_marker(run, "q1") is None
    assert not os.path.lexists(asks.marker_path(run, "q1"))
    asks.release_marker(run, "q1")                        # missing: no raise


# --------------------------------------------------------------------- the modes

@posix_only
def test_marker_files_0600_dir_0700(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    assert asks.take_marker(run, "q1", "main") is True
    answered = os.path.join(run, asks.ASKS_DIR, asks.ANSWERED_DIR)
    assert os.stat(answered).st_mode & 0o777 == 0o700
    assert os.stat(asks.marker_path(run, "q1")).st_mode & 0o777 == 0o600
    asks.finish_marker(run, "q1", "1-abcdef")             # rewritten, still 0600
    assert os.stat(asks.marker_path(run, "q1")).st_mode & 0o777 == 0o600


@posix_only
def test_symlinked_answered_dir_refused(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    target = tmp_path / "elsewhere"
    target.mkdir()
    answered = os.path.join(run, asks.ASKS_DIR, asks.ANSWERED_DIR)
    os.symlink(str(target), answered)                     # a planted link, not walked
    assert asks.take_marker(run, "q1", "main") is False
    assert os.listdir(str(target)) == []                  # nothing landed in it
    assert asks.read_marker(run, "q1") is None


@posix_only
def test_symlinked_asks_dir_refused(tmp_path, monkeypatch):
    """The refusal names BOTH folders: with asks/ itself a link, take_marker
    returns False and creates nothing in the target, and the log reads empty
    through the planted link (admitted_questions/open_questions' refusal)."""
    run = make_run(tmp_path, monkeypatch)
    admit(run, "q1", ASKER_A, "1-abcdef")                 # a real line, behind the link
    target = tmp_path / "asks-target"
    target.mkdir()
    asks_dir = os.path.join(run, asks.ASKS_DIR)
    os.rename(asks_dir, str(tmp_path / "asks-moved"))     # keep the queue out of reach
    os.symlink(str(target), asks_dir)
    assert asks.take_marker(run, "q1", "main") is False   # asks/ is a link: refused
    assert os.listdir(str(target)) == []                  # nothing created in it
    assert asks.read_marker(run, "q1") is None
    assert asks.admitted_questions(run) == []             # the log is behind a link
    assert asks.open_questions(run, ASKER_A) == []
    assert asks.claim_oldest(run) is None                 # no queue through the link


# ------------------------------------------------------------ the log's admissions

def test_admitted_questions_reads_log(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    admit(run, "q1", ASKER_A, "1-abcdef")
    admit(run, "q2", ASKER_B, "2-abcdef")
    asks.log_event(run, "question_dropped", reason="run_limit",   # not an admission
                   asker=ASKER_A, id="3-abcdef")
    with open(os.path.join(run, asks.ASKS_DIR, asks.LOG_FILE), "ab") as fh:
        fh.write(b"{not json}\n")                                   # junk line
    recs = asks.admitted_questions(run)
    assert [r["q"] for r in recs] == ["q1", "q2"]                   # file order
    assert recs[0]["asker"] == ASKER_A and recs[0]["id"] == "1-abcdef"
    assert recs[1]["asker"] == ASKER_B and recs[1]["id"] == "2-abcdef"
    for r in recs:
        assert isinstance(r["t"], float)


def test_open_questions_per_asker_minus_markers(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    admit(run, "q1", ASKER_A, "1-abcdef")
    admit(run, "q2", ASKER_B, "2-abcdef")                 # beta's, in between
    admit(run, "q3", ASKER_A, "3-abcdef")
    assert asks.open_questions(run, ASKER_A) == ["q1", "q3"]   # admission order
    assert asks.take_marker(run, "q1", "page") is True
    assert asks.open_questions(run, ASKER_A) == ["q3"]    # q1 is answered
    assert asks.open_questions(run, ASKER_B) == ["q2"]    # other asker untouched
    assert asks.open_questions(run, "ab12cd34ef56/gamma") == []


def test_open_questions_dedupes_the_repeated_admission(tmp_path, monkeypatch):
    """A log that names q1 twice (a relay replaying an admission): the admitted
    view keeps every line in file order, the open list names q1 exactly once --
    and its marker closes BOTH lines at once."""
    run = make_run(tmp_path, monkeypatch)
    admit(run, "q1", ASKER_A, "1-abcdef")
    admit(run, "q2", ASKER_A, "2-abcdef")
    admit(run, "q1", ASKER_A, "3-abcdef")                 # the repeat
    recs = asks.admitted_questions(run)
    assert [r["q"] for r in recs] == ["q1", "q2", "q1"]   # file order kept
    assert asks.open_questions(run, ASKER_A) == ["q1", "q2"]   # deduped, order
    assert asks.take_marker(run, "q1", "page") is True
    assert asks.open_questions(run, ASKER_A) == ["q2"]    # one marker, both lines


# -------------------------------------------------------------- the claim's skip

def test_claim_oldest_skips_marked_question(tmp_path, monkeypatch):
    run = make_run(tmp_path, monkeypatch)
    new_dir = os.path.join(run, asks.ASKS_DIR, asks.NEW)
    q1 = os.path.join(new_dir, "q1.md")
    q2 = os.path.join(new_dir, "q2.md")
    asks.safe_write(q1, b"one\n")
    asks.safe_write(q2, b"two\n")
    old = time.time() - 100                               # q1 would claim first
    os.utime(q1, (old, old))
    assert asks.take_marker(run, "q1", "page") is True    # ... but the page holds it
    got = asks.claim_oldest(run)
    assert got == os.path.abspath(os.path.join(run, asks.ASKS_DIR,
                                               asks.CLAIMED, "q2.md"))
    assert os.path.lexists(q1)                            # left in new/, untouched
    assert asks.take_marker(run, "q2", "main") is True    # both now answered
    assert asks.claim_oldest(run) is None                 # nothing to hand out


# ---------------------------------------------------------------- edge probes

def test_read_marker_refuses_planted_bodies(tmp_path, monkeypatch):
    """Anything the marker writer would not write reads as "no live marker",
    never a raise -- and a broken marker is still takeable."""
    run = make_run(tmp_path, monkeypatch)
    for bad in ({"state": "maybe", "by": "main", "t": time.time(), "note": None},
                {"state": "claimed", "by": "who", "t": time.time(), "note": None},
                {"state": "claimed", "by": "main", "t": "soon", "note": None}):
        write_raw_marker(run, "q1", bad)
        assert asks.read_marker(run, "q1") is None        # state/by/t malformed
    with open(asks.marker_path(run, "q1"), "wb") as fh:
        fh.write(b'"a json string, not an object"\n')
    assert asks.read_marker(run, "q1") is None            # JSON but not a dict
    with open(asks.marker_path(run, "q1"), "wb") as fh:
        fh.write(b"nope")
    assert asks.read_marker(run, "q1") is None            # not JSON at all
    with open(asks.marker_path(run, "q1"), "wb") as fh:
        fh.write(b"x" * 5000)                             # past the 4096 limit
    assert asks.read_marker(run, "q1") is None
    os.unlink(asks.marker_path(run, "q1"))
    os.mkdir(asks.marker_path(run, "q1"))                 # a planted directory
    assert asks.read_marker(run, "q1") is None
    os.rmdir(asks.marker_path(run, "q1"))
    assert asks.take_marker(run, "q1", "page") is True    # broken: taken over
    assert asks.read_marker(run, "q1")["by"] == "page"


def test_take_marker_empty_marker_is_a_live_birth(tmp_path, monkeypatch):
    """The exclusive winner sits between its create and its write with the
    marker empty: that is a live taker, not a corpse -- the loser of the race
    must not steal it (or two takers answer and the loser's note is lost). A
    dead-at-birth holder's empty marker is taken over once it stops being
    brand new."""
    run = make_run(tmp_path, monkeypatch)
    path = asks.marker_path(run, "q1")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    open(path, "wb").close()                          # 0 bytes, mtime now
    assert asks.read_marker(run, "q1") is None        # no JSON to a reader
    assert asks.take_marker(run, "q1", "main") is False   # the birth instant
    birth = time.time() - 10                          # the taker died at birth
    os.utime(path, (birth, birth))
    assert asks.take_marker(run, "q1", "page") is True    # corpse: taken over
    assert asks.read_marker(run, "q1")["by"] == "page"


def test_run_dir_with_spaces(tmp_path, monkeypatch):
    """A run folder path with spaces (and non-ASCII) is just a path: take,
    read, admit-log and open_questions all work through it -- and so does the
    stale-marker takeover with its answered/.takeover.lock."""
    monkeypatch.delenv("QWEN_STREAM", raising=False)
    run = str(tmp_path / "my run ünïcode")
    assert asks.init_asks_only(run) is True
    assert asks.take_marker(run, "q1", "main") is True
    assert asks.read_marker(run, "q1")["by"] == "main"
    admit(run, "q1", ASKER_A, "1-abcdef")
    assert asks.admitted_questions(run)[0]["q"] == "q1"
    assert asks.open_questions(run, ASKER_A) == []    # answered: not open
    asks.release_marker(run, "q1")                    # now the takeover branch,
    write_raw_marker(run, "q1", {"state": "claimed", "by": "main",
                                 "t": time.time() - 2 * asks.MARKER_STALE,
                                 "note": None})      # lock file and all
    assert asks.take_marker(run, "q1", "page") is True
    assert asks.read_marker(run, "q1")["by"] == "page"
    assert sorted(os.listdir(os.path.join(run, asks.ASKS_DIR,
                                          asks.ANSWERED_DIR))) == [
        asks.TAKEOVER_LOCK_FILE, "q1"]


def test_deeply_nested_json_is_no_crash(tmp_path, monkeypatch):
    """A body the parser itself chokes on (RecursionError on deep nesting, the
    one JSON failure that is neither ValueError nor OSError) is "not JSON":
    read_marker answers None, the broken marker is still taken over, and a deep
    log line (unbounded by any reader-side cap) never raises out of the
    module. The recursion limit is dropped here so the pure-Python parser
    fallback -- and every build with a smaller budget -- crashes where this
    one might not: the refusal must not depend on the scanner's luck."""
    run = make_run(tmp_path, monkeypatch)
    deep = b"[" * 1500 + b"]" * 1500                  # 3000 bytes: under 4096
    assert len(deep) < 4096
    write_raw_marker(run, "q1", None)                 # placeholder, replaced below
    with open(asks.marker_path(run, "q1"), "wb") as fh:
        fh.write(deep)
    deeper = b"[" * 6000 + b"]" * 6000                 # a log line has no cap
    log = os.path.join(run, asks.ASKS_DIR, asks.LOG_FILE)
    with open(log, "ab") as fh:
        fh.write(deeper + b"\n")
    saved = sys.getrecursionlimit()
    sys.setrecursionlimit(600)                        # a deep body now IS a crash
    try:
        assert asks.read_marker(run, "q1") is None    # not a crash
        assert asks.take_marker(run, "q1", "page") is True   # corpse: taken over
        assert asks.admitted_questions(run) == []     # deep line: not an admission
        assert asks.open_questions(run, ASKER_A) == []
    finally:
        sys.setrecursionlimit(saved)


def test_take_marker_answered_is_a_regular_file(tmp_path, monkeypatch):
    """answered/ as a plain file is an OSError on the way, not a raise."""
    run = make_run(tmp_path, monkeypatch)
    answered = os.path.join(run, asks.ASKS_DIR, asks.ANSWERED_DIR)
    with open(answered, "wb") as fh:
        fh.write(b"not a folder\n")
    assert asks.take_marker(run, "q1", "main") is False
    assert asks.read_marker(run, "q1") is None
    with open(answered, "rb") as fh:
        assert fh.read() == b"not a folder\n"             # the file is untouched


def test_finish_marker_missing_defaults_to_main(tmp_path, monkeypatch):
    """finish_marker with no live marker to read keeps by "main" -- and
    release_marker on a BAD q suppresses marker_path's ValueError too."""
    run = make_run(tmp_path, monkeypatch)
    assert asks.take_marker(run, "q1", "page") is True
    asks.release_marker(run, "q1")                        # folder stays, marker gone
    asks.finish_marker(run, "q1", "1-abcdef")
    rec = asks.read_marker(run, "q1")
    assert rec["state"] == "sent" and rec["by"] == "main"
    assert rec["note"] == "1-abcdef"
    asks.release_marker(run, "q/../x")                    # ValueError: no raise


def test_claim_oldest_stale_marker_does_not_block_the_claim(tmp_path, monkeypatch):
    """A dead holder's stale claim must not mute the question: read_marker says
    None, so --next-ask still hands the (oldest) question out."""
    run = make_run(tmp_path, monkeypatch)
    new_dir = os.path.join(run, asks.ASKS_DIR, asks.NEW)
    asks.safe_write(os.path.join(new_dir, "q1.md"), b"one\n")
    asks.safe_write(os.path.join(new_dir, "q2.md"), b"two\n")
    old = time.time() - 100
    os.utime(os.path.join(new_dir, "q1.md"), (old, old))  # q1 would claim first
    write_raw_marker(run, "q1", {"state": "claimed", "by": "main",
                                 "t": time.time() - 120, "note": None})
    got = asks.claim_oldest(run)
    assert got == os.path.abspath(os.path.join(run, asks.ASKS_DIR,
                                               asks.CLAIMED, "q1.md"))


def test_claim_oldest_round_ask_unaffected_by_markers(tmp_path, monkeypatch):
    """The skip touches only the questions queue: a round ask claims normally
    while a marked question waits in new/ (and the marked head, not the round
    ask, is the one skipped)."""
    run = make_run(tmp_path, monkeypatch)
    new_dir = os.path.join(run, asks.ASKS_DIR, asks.NEW)
    asks.safe_write(os.path.join(new_dir, "1.md"), b"round\n")
    asks.safe_write(os.path.join(new_dir, "q1.md"), b"question\n")
    now = time.time()
    os.utime(os.path.join(new_dir, "q1.md"), (now - 100, now - 100))
    os.utime(os.path.join(new_dir, "1.md"), (now, now))   # the round ask is newer
    assert asks.take_marker(run, "q1", "page") is True
    got = asks.claim_oldest(run)
    assert got == os.path.abspath(os.path.join(run, asks.ASKS_DIR,
                                               asks.CLAIMED, "1.md"))
    assert os.path.lexists(os.path.join(new_dir, "q1.md"))


def test_admitted_questions_skips_malformed_lines(tmp_path, monkeypatch):
    """Blank, non-dict, bad-q, asker-less and non-UTF-8 lines are all simply
    not admissions; a missing id/t rides through as None."""
    run = make_run(tmp_path, monkeypatch)
    log = os.path.join(run, asks.ASKS_DIR, asks.LOG_FILE)
    with open(log, "wb") as fh:
        fh.write(json.dumps({"t": 1.0, "ev": "question_admitted", "q": "q1",
                             "asker": ASKER_A, "id": "1-abcdef"}).encode() + b"\n")
        fh.write(b"\n")
        fh.write(b"[1, 2]\n")                              # parses, not a dict
        fh.write(json.dumps({"t": 2.0, "ev": "question_admitted",
                             "q": "q0", "asker": ASKER_A}).encode() + b"\n")
        fh.write(json.dumps({"t": 3.0, "ev": "question_admitted",
                             "q": "q2"}).encode() + b"\n")  # asker missing
        fh.write(json.dumps({"t": 4.0, "ev": "question_admitted",
                             "q": "q3", "asker": ASKER_B}).encode() + b"\n")
        fh.write(b"\xff\xfe\n")                            # not UTF-8 at all
    recs = asks.admitted_questions(run)
    assert [r["q"] for r in recs] == ["q1", "q3"]
    assert recs[1]["id"] is None and recs[1]["t"] == 4.0
    assert asks.open_questions(run, ASKER_B) == ["q3"]     # id-less still open


def test_admitted_questions_missing_log(tmp_path, monkeypatch):
    """No asks/ at all, and no log line yet, both read as no admissions."""
    run = make_run(tmp_path, monkeypatch)
    assert asks.admitted_questions(run) == []              # no log written yet
    assert asks.open_questions(run, ASKER_A) == []
    never = str(tmp_path / "no-run")                       # no run folder either
    assert asks.admitted_questions(never) == []


@posix_only
def test_admitted_questions_symlinked_log(tmp_path, monkeypatch):
    """A planted link for the log (or for asks/ itself) is refused: nothing is
    read through it, and that reads as no admissions."""
    run = make_run(tmp_path, monkeypatch)
    admit(run, "q1", ASKER_A, "1-abcdef")
    log = os.path.join(run, asks.ASKS_DIR, asks.LOG_FILE)
    real = tmp_path / "elsewhere.jsonl"
    with open(log, "rb") as fh:
        data = fh.read()
    with open(real, "wb") as fh:
        fh.write(data)
    os.unlink(log)
    os.symlink(str(real), log)
    assert asks.admitted_questions(run) == []              # the log is a link
    assert asks.open_questions(run, ASKER_A) == []
