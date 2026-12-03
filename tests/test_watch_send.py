"""Phase 3 task 1: the send key and the POST gate of the watch viewer.

`watch.py url --send` hands out the link whose fragment carries the key, `watch.py key
--rotate` retires every link printed so far, `serve()` makes the key before the first
request, and one guarded POST route (/api/auth) answers "the key is good" -- every POST
passes the gate in the spec's order: rate, Origin, key, content type, length, body.

Same home as tests/test_watch.py: the watch dir and the config file live under each
test's tmp_path, so no test here can create a send key in the real watch dir, and none
ever starts a server through register().
"""
import http.client
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

import pytest

from lib import watch

SKILL_DIR = os.path.dirname(os.path.dirname(os.path.abspath(watch.__file__)))

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX file modes")


@pytest.fixture(autouse=True)
def _watch_home(tmp_path, monkeypatch):
    """watch_dir() lives under this test's tmp_path, and no real config file can
    change host/port defaults; a previous test's register() may have set the child
    switch, the owner pid and the run-id stamp into os.environ (register writes them
    directly), so they go -- before the test AND after it: a delenv of a variable
    that was not set records nothing to restore, so what THIS test's register()
    wrote would otherwise leak into the next test file. QWEN_WATCH_KEY goes too:
    a developer's own `always` must not decide what the localhost tests see (the
    tests that want it set it themselves, as the gate's key path)."""
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path))
    monkeypatch.setenv("QWEN_CONFIG", str(tmp_path / "no-such-config"))
    names = ("QWEN_WATCH_CHILD", "QWEN_WATCH_PARENT", "QWEN_WATCH_ID",
             "QWEN_WATCH_KEY")
    for name in names:
        monkeypatch.delenv(name, raising=False)
    yield
    for name in names:
        os.environ.pop(name, None)


def post(base, path, body=b"{}", headers=None):
    """One POST to the live viewer: (status, parsed json) -- None as the json when the
    body is not one (a bare 404 is the _missing text, not a gate answer). urllib
    raises HTTPError for 4xx/5xx -- the gate's answers ARE bodies, so the error is
    read as the answer."""
    hdrs = dict(headers or {})
    hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(base + path, data=body, headers=hdrs, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw, status = resp.read(), resp.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    try:
        return status, json.loads(raw.decode("utf-8"))
    except ValueError:
        return status, None


def get(base, path, headers=None):
    """One GET to the live viewer: the same (status, parsed json) as post() --
    an explicit Host rides through (urllib adds its own only when none is given),
    which is how the tests name the Host the gate reads."""
    req = urllib.request.Request(base + path, headers=dict(headers or {}),
                                 method="GET")
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw, status = resp.read(), resp.status
    except urllib.error.HTTPError as e:
        raw, status = e.read(), e.code
    try:
        return status, json.loads(raw.decode("utf-8"))
    except ValueError:
        return status, None


class _Live:
    """A real viewer the way tests/test_watch.py::test_server_health_and_api runs
    one: make_server on port 0, serve_forever in a daemon thread, shut down in the
    finally of the test that used it."""

    def __init__(self):
        self.httpd = watch.make_server("127.0.0.1", 0)
        self.base = "http://127.0.0.1:%d" % self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever,
                                       kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()


def _auth_headers(key):
    return {watch.KEY_HEADER: key}


@posix_only
def test_send_key_created_once_and_0600():
    assert watch.send_key() is None
    key = watch.send_key(create=True)
    assert isinstance(key, str) and watch.KEY_RE.fullmatch(key)
    assert watch.send_key() == key
    assert watch.send_key(create=True) == key        # created ONCE: no new key
    assert os.stat(watch.key_path()).st_mode & 0o777 == 0o600


def test_rotate_key_changes_it_and_old_key_fails():
    old = watch.send_key(create=True)
    new = watch.rotate_key()
    assert watch.KEY_RE.fullmatch(new)
    assert new != old
    assert watch.key_ok(old) is False
    assert watch.key_ok(new) is True


PASSCODE_SHAPE = r"[2-9a-hjkmnp-z]{4}(-[2-9a-hjkmnp-z]{4}){2}"


def test_passcode_shape_and_normalized_match():
    """The key is a PASSCODE a human reads off a screen and types: three groups of
    four from the no-0/1/i/l/o alphabet, its shape checked against the literal (not
    just the module's own regex). key_ok folds what a typed passcode survives of --
    case, padding, spaces around the dashes -- onto the key; the OLD 32-hex form
    keeps validating from the file (never folded) until a rotation replaces it with
    a passcode, and then it is gone."""
    key = watch.send_key(create=True)
    assert re.fullmatch(PASSCODE_SHAPE, key)
    assert watch.key_ok(key) is True
    assert watch.key_ok(key.upper()) is True                    # "K7M2-..." as read
    assert watch.key_ok("  %s  " % key) is True                 # pasted with padding
    assert watch.key_ok(key.upper().replace("-", " - ")) is True  # typed around dashes
    with open(watch.key_path(), "w", encoding="utf-8") as fh:
        fh.write("0123456789abcdef0123456789abcdef")            # the old form still
    assert watch.send_key() == "0123456789abcdef0123456789abcdef"    # keys an install
    assert watch.key_ok("0123456789abcdef0123456789abcdef") is True  # that never rotated
    assert watch.key_ok("0123456789ABCDEF0123456789ABCDEF") is False  # hex: never folded
    new = watch.rotate_key()
    assert re.fullmatch(PASSCODE_SHAPE, new)                    # rotation: a passcode
    assert watch.key_ok(new) is True
    assert watch.key_ok(new.upper()) is True
    assert watch.key_ok("0123456789abcdef0123456789abcdef") is False  # the hex one is dead


def test_key_ok_rejects_missing_file_and_junk():
    """Nothing that is not a key's shape and its bytes matches: no file answers False
    to everything, junk is False, and the passcode alphabet drops 0/1/i/l/o. The old
    hex form is matched byte-for-byte -- the case-and-space folding is the passcode's
    alone (test_watch.py's passcode test holds the OTHER direction: what it must take)."""
    assert watch.key_ok("0" * 32) is False           # no key file: nothing is the key
    key = watch.send_key(create=True)
    assert watch.key_ok(None) is False
    assert watch.key_ok("") is False
    assert watch.key_ok(key + "0") is False
    assert watch.key_ok("0000-0000-0000") is False   # dash-shaped, but 0 is no mark
    assert watch.key_ok("iiii-iiii-iiii") is False   # ... nor i, nor 1, nor l, nor o
    os.makedirs(watch.watch_dir(), exist_ok=True)
    with open(watch.key_path(), "w", encoding="utf-8") as fh:
        fh.write("a" * 32)                           # an old hex key still keys, ...
    assert watch.key_ok("a" * 32) is True
    assert watch.key_ok("A" * 32) is False           # ... folded NEVER: upper case,
    assert watch.key_ok(" " + "a" * 32 + " ") is False   # padding and a split are its
    assert watch.key_ok("a" * 16 + " " + "a" * 16) is False   # bytes, not its shape


@posix_only
def test_send_key_never_reads_a_symlink(tmp_path):
    """A symlink at key_path() is never read: its bytes are not the run's key whoever
    parked them, and a create on top of one wins nothing (O_EXCL on the link name)."""
    other = tmp_path / "somewhere-else"
    other.write_text("a" * 32)
    os.makedirs(watch.watch_dir(), exist_ok=True)
    os.symlink(str(other), watch.key_path())
    assert watch.send_key() is None
    assert watch.send_key(create=True) is None
    assert watch.key_ok("a" * 32) is False
    assert other.read_text() == "a" * 32              # the target is left alone


def test_key_ok_junk_file_reads_as_no_key():
    """A key file that is not 32 lower-case hex answers None and False: it is never
    a key and never a route to one (case, length and alphabet all fail closed)."""
    os.makedirs(watch.watch_dir(), exist_ok=True)
    with open(watch.key_path(), "w", encoding="utf-8") as fh:
        fh.write("hunter2\n")
    assert watch.send_key() is None
    assert watch.key_ok("hunter2") is False
    assert watch.key_ok("hunter2\n") is False


def test_post_bad_lengths_and_https_origin():
    """The length gate is the whole of it before the body: a length that is not a
    non-negative int is 400, and an Origin on any scheme but http is 403 origin."""
    live = _Live()
    try:
        key = watch.send_key(create=True)
        port = live.httpd.server_address[1]
        hdrs = _auth_headers(key)
        status, obj = post(live.base, "/api/auth", body=b"{}",
                           headers=dict(hdrs, Origin="https://127.0.0.1:%d" % port))
        assert status == 403
        assert obj == {"ok": False, "error": "origin"}
        for claimed in ("abc", "-5"):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            try:
                conn.putrequest("POST", "/api/auth")   # claimed length, no body sent
                conn.putheader(watch.KEY_HEADER, key)
                conn.putheader("Content-Type", "application/json")
                conn.putheader("Content-Length", claimed)
                conn.endheaders()
                resp = conn.getresponse()
                assert resp.status == 400, "%r -> %d" % (claimed, resp.status)
                assert json.loads(resp.read().decode("utf-8")) == \
                    {"ok": False, "error": "bad length"}
            finally:
                conn.close()
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()


def test_early_refusal_drains_the_body(monkeypatch):
    """An early refusal reads the small body out of the socket before it answers:
    Windows resets a connection whose socket is closed with bytes still unread in
    it, and CI saw the client take that reset instead of the 403. A raw-socket
    POST with a bad https Origin and a 10-byte body must therefore come back as a
    whole response -- and so must every other early answer that runs the drain:
    the read-only 403, the content-type 415, the rate 429. The other half of the
    rule is that only a drainable length is drained: a missing, unparsable or
    oversize one drains NOTHING, so the refusal never waits on body bytes that
    are not there -- and a claimed body that arrives only in part is waited for
    at most DRAIN_TIMEOUT seconds, never longer."""
    monkeypatch.setenv("QWEN_WATCH_KEY", "always")   # every case here runs the key
                                                     # path: under the localhost rule
                                                     # a keyless loopback POST (Host
                                                     # is hand-written loopback below)
                                                     # would pass the gate and the
                                                     # read-only drain could not be
                                                     # the answer it drains for
    live = _Live()
    try:
        key = watch.send_key(create=True)
        port = live.httpd.server_address[1]

        def raw_post(extra, body=b"", origin=None, key_ok=True,
                     ctype=b"application/json"):
            """One hand-written POST over a raw socket, the whole response back.
            origin defaults to the bad https one the gate refuses; origin=b"" (or
            key_ok=False, or a wrong ctype) keeps that gate step off the path."""
            lines = [b"POST /api/auth HTTP/1.1",
                     b"Host: 127.0.0.1:%d" % port]
            if key_ok:
                lines.append((watch.KEY_HEADER + ": " + key).encode("ascii"))
            if ctype:
                lines.append(b"Content-Type: " + ctype)
            if origin != b"":
                lines.append(origin if origin is not None
                             else b"Origin: https://127.0.0.1:%d" % port)
            lines += extra
            sock = socket.create_connection(("127.0.0.1", port), timeout=5)
            try:
                sock.sendall(b"\r\n".join(lines + [b""]) + b"\r\n" + body)
                data = b""
                while True:
                    chunk = sock.recv(4096)
                    if not chunk:
                        break
                    data += chunk
                return data
            finally:
                sock.close()

        def answered(data, code, needle):
            """The gate's answer, whole: on Windows a refused body left in the
            socket means the client reads a reset here instead of this."""
            assert (b" %d " % code) in data.split(b"\r\n", 1)[0], data
            assert needle in data

        ten = [b"Content-Length: 10"]
        answered(raw_post(ten, body=b'{"n": 123}'),          # exactly 10 bytes: the
                 403, b'"origin"')                           # spec's own case
        started = time.time()
        answered(raw_post([b"Content-Length: 70000"]),       # oversize: nothing is
                 403, b'"origin"')                           # drained, nothing
        assert time.time() - started < 3.0                   # waits
        answered(raw_post([]), 403, b'"origin"')             # no length at all ...
        answered(raw_post([b"Content-Length: abc"]),         # ... and an unparsable
                 403, b'"origin"')                           # one
        monkeypatch.setattr(watch, "DRAIN_TIMEOUT", 0.3)     # read at call time
        started = time.time()
        answered(raw_post([b"Content-Length: 500"],          # a body that never
                 body=b"abc"), 403, b'"origin"')             # fully lands: one short
        assert 0.25 <= time.time() - started < 2.0           # timeout, then the
                                                             # refusal rides back
        answered(raw_post(ten, body=b'{"n": 123}',            # the read-only 403
                 origin=b"", key_ok=False), 403,             # drains the same way
                 b'"read-only"')
        answered(raw_post(ten, body=b'{"n": 123}',            # and the 415 does
                 origin=b"", ctype=b"text/plain"), 415,       # too
                 b"content type")
        monkeypatch.setattr(watch, "RATE_MAX", 1)             # and the 429: the
        answered(raw_post(ten, body=b'{"n": 123}',            # window is full, the
                 origin=b""), 429, b"too many")               # body still drains
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()


@posix_only
def test_send_key_never_follows_a_symlink_even_if_the_check_is_beaten(tmp_path,
                                                                       monkeypatch):
    """The islink() check is not the guard, the KERNEL is: with the check lying (the
    symlink's race window made visible), the O_NOFOLLOW open still answers ELOOP --
    the target's bytes never read as the key, and create-on-link still None."""
    other = tmp_path / "not-the-key"
    other.write_text("b" * 32)
    os.makedirs(watch.watch_dir(), exist_ok=True)
    os.symlink(str(other), watch.key_path())
    monkeypatch.setattr(os.path, "islink", lambda p: False)
    assert watch.send_key() is None
    assert watch.send_key(create=True) is None
    assert watch.key_ok("b" * 32) is False
    assert other.read_text() == "b" * 32


def test_post_body_edge_cases():
    """The length gate is > not >=: exactly POST_MAX bytes answer, one over is 413
    with the bytes fully sent (the server still never reads them); an empty body and
    non-UTF-8 bytes are the same 400 as a non-dict, never a 500."""
    live = _Live()
    try:
        key = watch.send_key(create=True)
        hdrs = _auth_headers(key)
        big = b"{" + b" " * (watch.POST_MAX - 2) + b"}"
        assert len(big) == watch.POST_MAX
        assert post(live.base, "/api/auth", body=big, headers=hdrs) == \
            (200, {"ok": True, "local": True})   # loopback socket, loopback Host:
                                                 # the `local` the page reads
        over = b"{" + b" " * (watch.POST_MAX - 1) + b"}"
        assert len(over) == watch.POST_MAX + 1
        assert post(live.base, "/api/auth", body=over, headers=hdrs) == \
            (413, {"ok": False, "error": "body too large"})
        assert post(live.base, "/api/auth", body=b"", headers=hdrs) == \
            (400, {"ok": False, "error": "body must be a JSON object"})
        assert post(live.base, "/api/auth", body=b"\xff\xfe{", headers=hdrs) == \
            (400, {"ok": False, "error": "body must be a JSON object"})
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()


def test_post_rate_window_prunes_old_stamps(monkeypatch):
    """The 429 EXPIRES: the stamps older than RATE_WINDOW are dropped before the
    count, so the window slides instead of the server locking a page out forever."""
    monkeypatch.setattr(watch, "RATE_MAX", 3)
    monkeypatch.setattr(watch, "RATE_WINDOW", 0.2)
    live = _Live()
    try:
        key = watch.send_key(create=True)
        hdrs = _auth_headers(key)
        for _ in range(3):
            assert post(live.base, "/api/auth", headers=hdrs) == \
                (200, {"ok": True, "local": True})
        assert post(live.base, "/api/auth", headers=hdrs)[0] == 429
        time.sleep(0.25)
        assert post(live.base, "/api/auth", headers=hdrs) == \
            (200, {"ok": True, "local": True})
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()


def test_url_send_fragment_forms(monkeypatch):
    monkeypatch.setenv("QWEN_WATCH_HOST", "127.0.0.1")
    monkeypatch.setenv("QWEN_WATCH_PORT", "8790")
    key = watch.send_url().rsplit("key=", 1)[1]
    assert watch.KEY_RE.fullmatch(key)
    assert watch.send_url() == "http://127.0.0.1:8790/#key=" + key
    assert watch.send_url("ab12cd34ef56") == \
        "http://127.0.0.1:8790/#ab12cd34ef56&key=" + key
    assert watch.url("ab12cd34ef56") == "http://127.0.0.1:8790/#ab12cd34ef56"


def test_cli_key_rotate_and_usage(capsys):
    """`key` with no flag is the page's passcode answer: ONE line, the passcode,
    nothing else, created on the spot and then stable. `--rotate` keeps its line and
    adds `watch: new passcode <P>`; `url --send` still carries the key."""
    assert watch.main(["key"]) == 0
    out = capsys.readouterr().out
    assert out == out.strip() + "\n"                 # the passcode alone on stdout
    assert watch.PASSCODE_RE.fullmatch(out.strip())
    assert watch.main(["key"]) == 0                  # no re-creating: the same passcode
    assert capsys.readouterr().out == out
    assert watch.main(["key", "--rotate"]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0] == "watch: send key rotated; old send links no longer work"
    assert lines[1].startswith("watch: new passcode ")
    new = lines[1].split()[-1]
    assert watch.PASSCODE_RE.fullmatch(new)
    assert new != out.strip()                        # the rotation really replaced it
    assert watch.main(["url", "--send"]) == 0
    assert "#key=" + new in capsys.readouterr().out  # the send link carries the passcode
    # a key file that does not READ as a key -- the 0-byte corpse of an
    # interrupted create, hand-written junk -- is "there is none": `key` writes
    # over it and prints a real passcode instead of wedging on a refusal
    with open(watch.key_path(), "w", encoding="utf-8") as fh:
        fh.write("hunter2\n")
    assert watch.main(["key"]) == 0
    out2 = capsys.readouterr().out
    assert out2 == out2.strip() + "\n" and watch.PASSCODE_RE.fullmatch(out2.strip())
    assert watch.send_key() == out2.strip()          # the file now holds what printed


def test_post_without_key_is_403(monkeypatch):
    """The key PATH keeps its whole refusal: with QWEN_WATCH_KEY=always the localhost
    exemption is off, so a keyless loopback POST -- and a well-shaped wrong key --
    both answer the read-only 403 exactly as they ever did."""
    monkeypatch.setenv("QWEN_WATCH_KEY", "always")
    live = _Live()
    try:
        watch.send_key(create=True)
        status, obj = post(live.base, "/api/auth", headers={"Content-Type": "application/json"})
        assert status == 403
        assert obj == {"ok": False, "error": "read-only"}
        status, obj = post(live.base, "/api/auth",
                           headers={watch.KEY_HEADER: "f" * 32})
        assert status == 403
        assert obj == {"ok": False, "error": "read-only"}
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()


def test_localhost_needs_no_key():
    """The whole point of the default QWEN_WATCH_KEY=local: open the page on
    127.0.0.1 and TYPE -- no key file even has to exist. A request whose own local
    address is loopback and whose Host names the loopback rides the gate keyless:
    /api/auth answers 200 `{"ok": true, "local": true}` (the `local` tells the page
    no passcode is in play) and the thread read is not the read-only 403."""
    live = _Live()
    try:
        assert watch.send_key() is None              # not a key file in the watch dir
        status, obj = post(live.base, "/api/auth",
                           headers={"Content-Type": "application/json"})
        assert status == 200
        assert obj == {"ok": True, "local": True}
        status, obj = get(live.base, "/api/thread/deadbeefdead")
        assert status != 403                         # the unknown run's 404 -- never
    finally:                                         # the keyless page's read-only
        live.httpd.shutdown()
        live.httpd.server_close()


def test_foreign_host_header_needs_the_key():
    """The Host half of the localhost rule is what turns a DNS-rebinding page away:
    it really does connect through the loopback (the socket is local), but its Host
    names its own domain -- `evil.example:PORT` -- so the keyless path is closed and
    both key-guarded routes answer the read-only 403 with no key in the headers."""
    live = _Live()
    try:
        watch.send_key(create=True)
        evil = "evil.example:%d" % live.httpd.server_address[1]
        status, obj = post(live.base, "/api/auth",
                           headers={"Content-Type": "application/json",
                                    "Host": evil})
        assert status == 403
        assert obj == {"ok": False, "error": "read-only"}
        status, obj = get(live.base, "/api/thread/deadbeefdead",
                          headers={"Host": evil})
        assert status == 403
        assert obj == {"ok": False, "error": "read-only"}
        # the folded-header smuggle: one Host line naming BOTH the loopback and the
        # evil domain rides no keyless path -- a single authority holds no comma
        status, obj = post(live.base, "/api/auth",
                           headers={"Content-Type": "application/json",
                                    "Host": "127.0.0.1:%d, evil.example"
                                            % live.httpd.server_address[1]})
        assert status == 403
        assert obj == {"ok": False, "error": "read-only"}
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()


def test_watch_key_always_requires_the_key(monkeypatch):
    """QWEN_WATCH_KEY=always closes the localhost path: the same loopback socket and
    loopback Host now needs the key, and /api/auth's 200 says `"local": false` so the
    page knows to ask for the passcode. Any other value than `local` reads the same
    way -- fail closed."""
    monkeypatch.setenv("QWEN_WATCH_KEY", "always")
    live = _Live()
    try:
        key = watch.send_key(create=True)
        status, obj = post(live.base, "/api/auth",
                           headers={"Content-Type": "application/json"})
        assert status == 403
        assert obj == {"ok": False, "error": "read-only"}
        status, obj = post(live.base, "/api/auth", headers=_auth_headers(key))
        assert status == 200
        assert obj == {"ok": True, "local": False}
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()
    monkeypatch.setenv("QWEN_WATCH_KEY", "not-local")    # junk reads as `always` too
    live = _Live()
    try:
        status, obj = post(live.base, "/api/auth",
                           headers={"Content-Type": "application/json"})
        assert status == 403
        assert obj == {"ok": False, "error": "read-only"}
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()


def test_cross_origin_post_still_refused_on_localhost():
    """The localhost rule sits BEHIND the Origin wall: a page at evil.example cannot
    POST into the loopback viewer just because the socket came in through lo -- the
    Origin check runs first and answers `origin`, keyless request or not."""
    live = _Live()
    try:
        watch.send_key(create=True)
        status, obj = post(live.base, "/api/auth",
                           headers={"Content-Type": "application/json",
                                    "Origin": "http://evil.example"})
        assert status == 403
        assert obj == {"ok": False, "error": "origin"}
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()


def test_localhost_rule_edge_forms():
    """The two halves of the localhost rule read on their own: the address side
    takes an IPv4-mapped IPv6 by its MAPPED address and everything that is not an
    IP as no; the Host side takes the hostname before the port, honors [::1]'s
    brackets, `localhost` exactly (case matters -- a rebinding site does not get
    to pick its own spelling) and nothing else -- and no header is no."""
    assert watch._ip_loopback("127.0.0.1") is True
    assert watch._ip_loopback("::1") is True
    assert watch._ip_loopback("::ffff:127.0.0.1") is True     # mapped: by its v4
    assert watch._ip_loopback("127.1.2.3") is True            # all of 127/8
    assert watch._ip_loopback("192.0.2.1") is False            # TEST-NET, not loopback
    assert watch._ip_loopback("::") is False                  # unspecified: no
    assert watch._ip_loopback("localhost") is False           # a name is no IP
    assert watch._ip_loopback("") is False
    assert watch._ip_loopback(None) is False                  # junk: no, not a raise
    assert watch._host_is_loopback("localhost") is True
    assert watch._host_is_loopback("localhost:8790") is True
    assert watch._host_is_loopback("127.0.0.1:8790") is True
    assert watch._host_is_loopback("[::1]:8790") is True
    assert watch._host_is_loopback("[::ffff:127.0.0.1]:8790") is True
    assert watch._host_is_loopback("[::1]") is True            # bracketed, no port
    assert watch._host_is_loopback("evil.example:8790") is False
    assert watch._host_is_loopback("127.0.0.2") is True        # all of 127/8 is
    assert watch._host_is_loopback("[127.0.0.2]") is True      # loopback by name,
    assert watch._host_is_loopback("0.0.0.0") is False         # brackets optional
    assert watch._host_is_loopback("LOCALHOST") is False       # exactly `localhost`
    assert watch._host_is_loopback("localhost.evil.example") is False
    assert watch._host_is_loopback("evil.example:8790, localhost") is False  # duped
    assert watch._host_is_loopback("127.0.0.1:8790, evil.example") is False  # folded
    assert watch._host_is_loopback("[::1]:8790, evil.example") is False      # two Host
    assert watch._host_is_loopback("localhost localhost") is False           # headers,
    assert watch._host_is_loopback("localhost\t") is True                    # tabs folded
    assert watch._host_is_loopback("") is False
    assert watch._host_is_loopback(None) is False              # missing Host: no


def test_post_auth_ok_with_key():
    live = _Live()
    try:
        key = watch.send_key(create=True)
        status, obj = post(live.base, "/api/auth", headers=_auth_headers(key))
        assert status == 200
        assert obj == {"ok": True, "local": True}  # the key answered AND the page is
    finally:                                       # on the keyless localhost path
        live.httpd.shutdown()
        live.httpd.server_close()


def test_post_origin_must_match_host():
    live = _Live()
    try:
        key = watch.send_key(create=True)
        port = live.httpd.server_address[1]
        good = dict(_auth_headers(key), Origin="http://127.0.0.1:%d" % port)
        assert post(live.base, "/api/auth", headers=good) == \
            (200, {"ok": True, "local": True})
        evil = dict(_auth_headers(key), Origin="http://evil.example")
        assert post(live.base, "/api/auth", headers=evil) == \
            (403, {"ok": False, "error": "origin"})
        nulled = dict(_auth_headers(key), Origin="null")
        assert post(live.base, "/api/auth", headers=nulled)[0] == 403
        assert post(live.base, "/api/auth", headers=_auth_headers(key)) == \
            (200, {"ok": True, "local": True})        # no Origin at all is allowed
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()


def test_post_content_type_and_length():
    live = _Live()
    try:
        key = watch.send_key(create=True)
        port = live.httpd.server_address[1]
        hdrs = _auth_headers(key)
        status, obj = post(live.base, "/api/auth", body=b"{}",
                           headers=dict(hdrs, **{"Content-Type": "text/plain"}))
        assert status == 415
        assert obj == {"ok": False,
                       "error": "content type must be application/json"}
        status, obj = post(live.base, "/api/auth",
                           headers=dict(hdrs, **{"Content-Type":
                                                 "application/json; charset=utf-8"}))
        assert status == 200
        assert obj == {"ok": True, "local": True}
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.putrequest("POST", "/api/auth")     # no Content-Length at all: the
            conn.putheader(watch.KEY_HEADER, key)    # reader cannot know where to stop
            conn.putheader("Content-Type", "application/json")
            conn.endheaders()
            resp = conn.getresponse()
            assert resp.status == 411
            assert json.loads(resp.read().decode("utf-8")) == \
                {"ok": False, "error": "length required"}
        finally:
            conn.close()
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        try:
            conn.putrequest("POST", "/api/auth")     # the header CLAIMS 65537 bytes;
            conn.putheader(watch.KEY_HEADER, key)    # no body bytes are EVER sent:
            conn.putheader("Content-Type", "application/json")
            conn.putheader("Content-Length", "65537")
            conn.endheaders()                        # the 413 must answer anyway
            resp = conn.getresponse()
            assert resp.status == 413
            assert json.loads(resp.read().decode("utf-8")) == \
                {"ok": False, "error": "body too large"}
        finally:
            conn.close()
        status, obj = post(live.base, "/api/auth", body=b"[]", headers=hdrs)
        assert status == 400
        assert obj == {"ok": False, "error": "body must be a JSON object"}
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()


def test_post_rate_limit_429(monkeypatch):
    monkeypatch.setattr(watch, "RATE_MAX", 3)
    live = _Live()
    try:
        key = watch.send_key(create=True)
        for _ in range(3):
            assert post(live.base, "/api/auth", headers=_auth_headers(key)) == \
                (200, {"ok": True, "local": True})
        status, obj = post(live.base, "/api/auth", headers=_auth_headers(key))
        assert status == 429
        assert obj == {"ok": False, "error": "too many requests"}
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()


def test_post_unknown_path_404_and_other_verbs_404():
    live = _Live()
    try:
        key = watch.send_key(create=True)
        hdrs = _auth_headers(key)
        assert post(live.base, "/api/nope", headers=hdrs)[0] == 404
        for verb in ("PUT", "DELETE"):
            req = urllib.request.Request(live.base + "/api/auth", data=b"{}",
                                         headers=hdrs, method=verb)
            try:
                with urllib.request.urlopen(req, timeout=5) as resp:
                    status = resp.status
            except urllib.error.HTTPError as e:
                status = e.code
            assert status == 404, "%s /api/auth -> %d" % (verb, status)
    finally:
        live.httpd.shutdown()
        live.httpd.server_close()


def test_serve_creates_key(monkeypatch):
    """serve() writes the key itself, BEFORE the record: the page a viewer serves may
    POST the moment it loads. Same Stub/fake_make_server as the idle tests: no real
    socket, serve_forever is the one line that runs."""
    calls = []

    class Stub:
        server_address = ("127.0.0.1", 8790)

        def serve_forever(self):
            calls.append(os.path.exists(watch.key_path()))
            return None

    def fake_make_server(host, port, idle_exit=1800):
        return Stub()

    monkeypatch.setattr(watch, "make_server", fake_make_server)
    assert watch.serve("127.0.0.1", 8790) == 0
    assert calls == [True]


def test_watch_py_still_stdlib_only():
    """Started as a script (python lib/watch.py serve), watch.py may only ever import
    the standard library at module load -- lib.watch_msg arrives on first USE, never
    at import, and lib.notes was never an import of this file at all."""
    code = ("import sys; sys.path.insert(0, %r); from lib import watch; "
            "print('lib.notes' in sys.modules, 'lib.watch_msg' in sys.modules)"
            % SKILL_DIR)
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True,
                          timeout=60, text=True)
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "False False"
