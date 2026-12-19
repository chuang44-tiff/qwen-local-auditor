"""qwen-agent end to end, offline: a fake /v1/models server and a fake `claude`.

These run the real shell script under the bash named by $TEST_BASH (default: the
first `bash` on PATH), which is how CI exercises macOS's stock bash 3.2 and Git
Bash on Windows as well as Linux.
"""
import http.server
import json
import re
import os
import pathlib
import shutil
import subprocess
import threading
import time

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
AGENT = ROOT / "skill" / "local-auditor" / "qwen-agent.sh"
BASH = os.environ.get("TEST_BASH") or shutil.which("bash")

FAKE_CLAUDE = r'''#!/usr/bin/env bash
# Records how it was invoked, then behaves as $FAKE_MODE says.
# `--help` is the capability probe: answer it without recording, like a real
# claude that has --restricted (FAKE_NO_RESTRICTED=1: an older one that does not).
if [ "${1:-}" = --help ]; then
  echo "  --permission-mode <mode>  Permission mode to use for the session"
  [ -n "${FAKE_NO_RESTRICTED:-}" ] || echo "  --restricted              Restricted mode"
  exit 0
fi
{
  for a in "$@"; do printf 'ARG:%s\n' "$a"; done
  env | grep -E '^(ANTHROPIC_|CLAUDE_|AWS_BEARER|QWEN_TEST_)' | sort
} > "$FAKE_RECORD"
# FAKE_STDIN: keep what arrived on stdin (a long prompt is fed there, not on argv).
[ -z "${FAKE_STDIN:-}" ] || cat > "$FAKE_STDIN"
ok='{"type":"result","subtype":"success","is_error":false,"num_turns":1,"duration_ms":5,"result":"fake answer","session_id":"fake-session-1","usage":{"input_tokens":10,"output_tokens":2},"permission_denials":[]}'
case "${FAKE_MODE:-ok}" in
  ok)      printf '%s\n' "$ok" ;;
  unicode) printf '%s\n' '{"type":"result","subtype":"success","is_error":false,"num_turns":1,"result":"“quoted” → ❌ 完了"}' ;;
  error)   printf '%s\n' '{"type":"result","subtype":"error_max_turns","is_error":true,"terminal_reason":"max_turns","result":"gave up"}' ;;
  apierr)  printf '%s\n' '{"type":"result","is_error":true,"api_error_status":400,"result":"API Error: 400"}' ;;
  empty)   printf '%s\n' '{"type":"result","subtype":"success","is_error":false,"num_turns":1,"result":"","session_id":"fake-session-1"}' ;;
  denied)  printf '%s\n' '{"type":"result","subtype":"success","is_error":false,"num_turns":2,"result":"partial","permission_denials":[{"tool_name":"Bash"}]}' ;;
  garbage) printf 'this is not json\n' ;;
  # Survives SIGTERM (trap '' TERM is inherited by the exec'd sleep, so even a
  # GNU timeout that signals the whole group cannot cut this short) and prints
  # a valid answer after every test deadline has passed.
  ignoreterm) trap '' TERM; sleep 6; printf '%s\n' "$ok" ;;
  repro)   wt="$QWEN_TEST_WORKTREE"; command -v cygpath >/dev/null 2>&1 && wt="$(cygpath -u "$wt")"
           printf 'def test_repro():\n    assert False\n' > "$wt/test_repro.py"; printf '%s\n' "$ok" ;;
  # Long enough that no clock perturbation lets it answer before a deadline. The
  # job is always killed at the --timeout deadline (GNU timeout or the built-in
  # watchdog), so the sleep length is irrelevant to the tests' duration -- it
  # only has to sit past every deadline the suite cuts a run at.
  sleep)   sleep 600; printf '%s\n' "$ok" ;;
esac
'''


class _Models(http.server.BaseHTTPRequestHandler):
    def _send(self, code, body):
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802 (http.server naming)
        srv = self.server
        if srv.key and self.headers.get("Authorization") != "Bearer " + srv.key:
            return self._send(401, b'{"error": "unauthorized"}')
        if self.path.rstrip("/") != "/v1/models":
            return self._send(404, b'{"error": "not found"}')
        payload = srv.payload if srv.payload is not None else {"object": "list", "data": srv.models}
        return self._send(200, json.dumps(payload).encode())

    def log_message(self, *args):
        pass


def posix(p):
    """Forward slashes work for Git Bash on Windows and change nothing elsewhere."""
    return str(p).replace("\\", "/")


def same_path(p):
    """One spelling for a path whatever produced it: Python on Windows says C:\\x\\y,
    Git Bash says /c/x/y, cygpath -m says C:/x/y. Compare these, not the raw strings."""
    s = str(p).replace("\\", "/")
    m = re.match(r"^/([A-Za-z])/(.*)$", s)
    if m and os.name == "nt":
        s = "%s:/%s" % (m.group(1), m.group(2))
    if re.match(r"^[A-Za-z]:/", s):
        s = s[0].upper() + s[1:]
    return s


@pytest.fixture
def server():
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Models)
    httpd.models = [{"id": "local-model", "object": "model", "max_model_len": 262144}]
    httpd.payload = None
    httpd.key = None
    # poll_interval keeps shutdown() snappy: the default 0.5 s idle select
    # would make every teardown wait out up to half a second.
    threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02),
                     daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


def base_url(server):
    return "http://127.0.0.1:%d" % server.server_address[1]


@pytest.fixture
def fake(tmp_path):
    p = tmp_path / "fake-claude"
    p.write_text(FAKE_CLAUDE, encoding="utf-8", newline="\n")
    p.chmod(0o755)
    return p


def run(tmp_path, args, server=None, fake=None, extra=None, timeout=90, cwd=None, proc=None):
    """The launcher as a caller's child. `proc`, when a test hands over a dict, is filled
    with the pid of the process it started -- the launcher's own, which is what a watch
    pointer records as `pid` (subprocess.run would keep that number out of reach)."""
    env = {k: v for k, v in os.environ.items()
           if not k.startswith(("QWEN_", "CLAUDE_", "ANTHROPIC_"))}
    env["QWEN_CONFIG"] = posix(tmp_path / "no-such-config")   # never read the dev's own
    env["QWEN_NO_NOTICE"] = "1"       # the one-time what-changed notice has its own tests
    env["FAKE_RECORD"] = posix(tmp_path / "record.txt")
    if server is not None:
        env["QWEN_BASE_URL"] = base_url(server)
    if fake is not None:
        env["QWEN_CLAUDE_BIN"] = posix(fake)
    env.update(extra or {})
    argv = [BASH, posix(AGENT), *args]
    p = subprocess.Popen(argv, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                         encoding="utf-8", errors="replace", cwd=str(cwd or tmp_path))
    if proc is not None:
        proc["pid"] = p.pid
    try:
        out, err = p.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:                      # what subprocess.run does: kill,
        p.kill()                                           # drain, and let the caller see
        p.communicate()                                    # the timeout it asked for
        raise
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


def record(tmp_path):
    lines = (tmp_path / "record.txt").read_text(encoding="utf-8").splitlines()
    argv = [ln[4:] for ln in lines if ln.startswith("ARG:")]
    env = dict(ln.split("=", 1) for ln in lines if not ln.startswith("ARG:") and "=" in ln)
    return argv, env


def rule_path(p):
    """What a permission rule for absolute path p must look like: //POSIX-form.

    Claude Code matches rules against POSIX-form paths and turns a Windows drive
    path C:\\x\\y into /c/x/y, so on Windows (Git Bash) the native worktree path
    the harness reports is expected in that form.
    """
    p = posix(p)
    if len(p) > 2 and p[1] == ":" and p[2] == "/":
        p = "/" + p[0].lower() + p[2:]
    return "//" + p.lstrip("/")


def flag(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


def wait_for_status(path, seconds=60):
    deadline = time.time() + seconds
    while time.time() < deadline:
        if path.exists() and "exit=" in path.read_text(encoding="utf-8"):
            return path.read_text(encoding="utf-8")
        time.sleep(0.2)
    raise AssertionError("no finished status in %s" % path)


# ------------------------------------------------------------------ preflight

def test_preflight_uses_the_only_served_model(tmp_path, server, fake):
    r = run(tmp_path, ["--preflight-only"], server, fake)
    assert r.returncode == 0, r.stderr
    assert "local-model" in r.stderr and "context 262144" in r.stderr


def test_several_served_models_require_a_choice(tmp_path, server, fake):
    server.models = [{"id": "alpha"}, {"id": "beta"}]
    r = run(tmp_path, ["--preflight-only"], server, fake)
    assert r.returncode == 3
    assert "several models" in r.stderr and "alpha" in r.stderr and "beta" in r.stderr
    assert run(tmp_path, ["-m", "beta", "--preflight-only"], server, fake).returncode == 0


def test_embedding_models_do_not_count_as_a_choice(tmp_path, server, fake):
    server.models = [{"id": "text-embedding-small"}, {"id": "chat-model"}]
    r = run(tmp_path, ["--preflight-only"], server, fake)
    assert r.returncode == 0, r.stderr
    assert "chat-model" in r.stderr


def test_a_named_model_must_be_served_unless_auto_model(tmp_path, server, fake):
    assert run(tmp_path, ["-m", "other", "--preflight-only"], server, fake).returncode == 3
    r = run(tmp_path, ["-m", "other", "--auto-model", "--preflight-only"], server, fake)
    assert r.returncode == 0, r.stderr
    r = run(tmp_path, ["-m", "other", "--preflight-only"], server, fake,
            extra={"QWEN_AUTO_MODEL": "1"})
    assert r.returncode == 0, r.stderr


def test_an_unreachable_server_is_a_preflight_failure(tmp_path, fake):
    r = run(tmp_path, ["--preflight-only"], fake=fake,
            extra={"QWEN_BASE_URL": "http://127.0.0.1:9"})
    assert r.returncode == 3
    assert "cannot reach" in r.stderr


def test_a_server_that_wants_a_key_gets_one_and_says_so(tmp_path, server, fake):
    server.key = "sekrit"
    r = run(tmp_path, ["--preflight-only"], server, fake)
    assert r.returncode == 3 and "QWEN_API_KEY" in r.stderr
    assert "Set QWEN_API_KEY" in r.stderr  # no key sent: still says to set one
    r = run(tmp_path, ["--preflight-only"], server, fake, extra={"QWEN_API_KEY": "sekrit"})
    assert r.returncode == 0, r.stderr
    # A key WAS sent and the server refused it: name the key, the URL that
    # refused it, and do not tell the user to set a key they already set.
    r = run(tmp_path, ["--preflight-only"], server, fake, extra={"QWEN_API_KEY": "wrong-key"})
    assert r.returncode == 3, r.stderr
    assert "the key in QWEN_API_KEY was refused. Replace it." in r.stderr
    assert "%s/v1/models" % base_url(server) in r.stderr
    assert "Set QWEN_API_KEY" not in r.stderr


def test_preflight_does_not_put_the_key_on_an_argv(tmp_path, server, fake):
    # A curl shim first on PATH logs every argv it is called with, then execs
    # the real curl unchanged, so the preflight still reaches the server.
    real_curl = shutil.which("curl")
    if real_curl is None:
        pytest.skip("no curl on PATH")
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    log = tmp_path / "curl-argv.log"
    shim = shim_dir / "curl"
    shim.write_text(
        "#!/usr/bin/env bash\n"
        "printf '%%s\\n' \"$*\" >> '%s'\n"
        "exec '%s' \"$@\"\n" % (posix(log), posix(real_curl)),
        encoding="utf-8", newline="\n")
    shim.chmod(0o755)
    server.key = "sekrit123"
    r = run(tmp_path, ["--preflight-only"], server, fake,
            extra={"QWEN_API_KEY": "sekrit123",
                   "PATH": posix(shim_dir) + os.pathsep + os.environ["PATH"]})
    assert r.returncode == 0, r.stderr
    logged = log.read_text(encoding="utf-8")
    assert "-H @-" in logged  # the headers really did go through the shim on stdin
    assert "sekrit123" not in logged


def test_a_v1_suffix_on_the_base_url_is_diagnosed(tmp_path, server, fake):
    r = run(tmp_path, ["--preflight-only"], fake=fake,
            extra={"QWEN_BASE_URL": base_url(server) + "/v1"})
    assert r.returncode == 3
    assert "404" in r.stderr and "/v1" in r.stderr


def test_preflight_can_be_skipped_from_the_environment(tmp_path, fake):
    extra = {"QWEN_BASE_URL": "http://127.0.0.1:9", "QWEN_PREFLIGHT": "0"}
    r = run(tmp_path, ["hi"], fake=fake, extra=extra)
    assert r.returncode == 2 and "no model" in r.stderr
    r = run(tmp_path, ["hi"], fake=fake, extra=dict(extra, QWEN_MODEL="m"))
    assert r.returncode == 0, r.stderr


@pytest.mark.parametrize("payload", [
    [{"id": "local-model", "context_length": "32768"}],
    {"models": [{"name": "local-model", "max_context_length": 32768}]},
], ids=["bare-list", "models-key"])
def test_other_model_listing_shapes_are_understood(tmp_path, server, fake, payload):
    server.payload = payload
    r = run(tmp_path, ["--preflight-only"], server, fake)
    assert r.returncode == 0, r.stderr
    assert "local-model" in r.stderr and "context 32768" in r.stderr


def test_a_config_saved_with_crlf_still_works(tmp_path, server, fake):
    cfg = tmp_path / "config"
    cfg.write_bytes(('QWEN_BASE_URL="%s"\r\nQWEN_MODEL="local-model"\r\n' % base_url(server)).encode())
    r = run(tmp_path, ["--preflight-only"], fake=fake, extra={"QWEN_CONFIG": posix(cfg)})
    assert r.returncode == 0, r.stderr


# ------------------------------------------------------------------ the run

def test_a_run_returns_the_text_and_is_read_only_by_default(tmp_path, server, fake):
    r = run(tmp_path, ["say", "hi"], server, fake)
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "fake answer"
    argv, env = record(tmp_path)
    assert flag(argv, "--tools") == "Read,Glob,Grep"
    assert "--strict-mcp-config" in argv
    assert flag(argv, "--model") == "local-model"
    assert flag(argv, "--effort") == "medium"
    assert argv[-2:] == ["--", "say hi"]
    assert env["ANTHROPIC_BASE_URL"] == base_url(server)


def test_the_parent_sessions_provider_and_credentials_do_not_leak(tmp_path, server, fake):
    parent = {"CLAUDE_EFFORT": "high", "CLAUDE_CODE_USE_BEDROCK": "1",
              "ANTHROPIC_API_KEY": "sk-real-key", "ANTHROPIC_DEFAULT_HAIKU_MODEL": "cloud-haiku",
              "AWS_BEARER_TOKEN_BEDROCK": "aws-token"}
    assert run(tmp_path, ["hi"], server, fake, extra=parent).returncode == 0
    _, env = record(tmp_path)
    for k in ("CLAUDE_EFFORT", "CLAUDE_CODE_USE_BEDROCK", "ANTHROPIC_API_KEY",
              "AWS_BEARER_TOKEN_BEDROCK"):
        assert k not in env, k
    for k in ("ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
              "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
              "CLAUDE_CODE_SUBAGENT_MODEL"):
        assert env[k] == "local-model", k


def test_the_context_window_is_read_from_the_server(tmp_path, server, fake):
    assert run(tmp_path, ["hi"], server, fake).returncode == 0
    argv, env = record(tmp_path)
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "262144"
    assert flag(argv, "--autocompact") == str(262144 * 3 // 4)


def test_an_unknown_window_leaves_claude_defaults_alone_and_says_so(tmp_path, server, fake):
    server.models = [{"id": "local-model"}]
    r = run(tmp_path, ["hi"], server, fake)
    assert r.returncode == 0
    assert "QWEN_CTX" in r.stderr
    argv, env = record(tmp_path)
    assert "CLAUDE_CODE_MAX_CONTEXT_TOKENS" not in env
    assert "--autocompact" not in argv


def test_an_explicit_ctx_wins(tmp_path, server, fake):
    assert run(tmp_path, ["--ctx", "150000", "hi"], server, fake).returncode == 0
    argv, env = record(tmp_path)
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "150000"
    assert flag(argv, "--autocompact") == "112500"


def test_autocompact_must_stay_below_the_window(tmp_path, server, fake):
    r = run(tmp_path, ["--ctx", "150000", "--autocompact", "200000", "hi"], server, fake)
    assert r.returncode == 2


def test_effort_passes_through_unless_an_allow_list_refuses_it(tmp_path, server, fake):
    assert run(tmp_path, ["-e", "high", "hi"], server, fake).returncode == 0
    assert flag(record(tmp_path)[0], "--effort") == "high"
    r = run(tmp_path, ["-e", "high", "hi"], server, fake,
            extra={"QWEN_EFFORT_ALLOWED": "low medium xhigh"})
    assert r.returncode == 2
    assert "not accepted" in r.stderr


def test_effort_default_omits_the_flag(tmp_path, server, fake):
    assert run(tmp_path, ["hi"], server, fake, extra={"QWEN_EFFORT": "default"}).returncode == 0
    assert "--effort" not in record(tmp_path)[0]


def test_effort_reaches_child_env(tmp_path, server, fake):
    # Claude Code's internal model calls (WebFetch summarises pages with its own
    # request) ignore --effort and send "high", which Qwen chat templates reject
    # with a 400. The level must therefore also reach the child environment.
    assert run(tmp_path, ["-e", "xhigh", "hi"], server, fake).returncode == 0
    _, env = record(tmp_path)
    assert env["CLAUDE_CODE_EFFORT_LEVEL"] == "xhigh"


def test_default_effort_sets_no_env(tmp_path, server, fake):
    # QWEN_EFFORT=default omits --effort; qwen-agent must not set the env var
    # either, or the omitted flag would be contradicted by the child's value.
    assert run(tmp_path, ["hi"], server, fake, extra={"QWEN_EFFORT": "default"}).returncode == 0
    _, env = record(tmp_path)
    assert "CLAUDE_CODE_EFFORT_LEVEL" not in env


def test_setting_sources_are_passed_through(tmp_path, server, fake):
    r = run(tmp_path, ["hi"], server, fake, extra={"QWEN_SETTING_SOURCES": "project,local"})
    assert r.returncode == 0
    assert flag(record(tmp_path)[0], "--setting-sources") == "project,local"


def test_a_prompt_starting_with_a_slash_arrives_verbatim(tmp_path, server, fake):
    assert run(tmp_path, ["/review this"], server, fake).returncode == 0
    assert record(tmp_path)[0][-1] == "/review this"


@pytest.mark.parametrize("mode,code", [
    ("error", 8), ("apierr", 4), ("empty", 6), ("denied", 7), ("garbage", 8)])
def test_failure_modes_have_distinct_exit_codes(tmp_path, server, fake, mode, code):
    r = run(tmp_path, ["hi"], server, fake, extra={"FAKE_MODE": mode})
    assert r.returncode == code, r.stderr


def test_empty_result_with_json_still_emits_the_record(tmp_path, server, fake):
    r = run(tmp_path, ["--json", "hi"], server, fake, extra={"FAKE_MODE": "empty"})
    assert r.returncode == 6, r.stderr
    assert json.loads(r.stdout)["session_id"] == "fake-session-1"
    r = run(tmp_path, ["hi"], server, fake, extra={"FAKE_MODE": "empty"})
    assert r.returncode == 6 and r.stdout == ""


def test_non_ascii_output_survives_text_and_json(tmp_path, server, fake):
    r = run(tmp_path, ["hi"], server, fake, extra={"FAKE_MODE": "unicode"})
    assert r.returncode == 0, r.stderr
    assert r.stdout.strip() == "“quoted” → ❌ 完了"
    r = run(tmp_path, ["--json", "hi"], server, fake, extra={"FAKE_MODE": "unicode"})
    assert r.returncode == 0, r.stderr
    assert json.loads(r.stdout)["result"] == "“quoted” → ❌ 完了"


@pytest.mark.parametrize("timeout_bin", ["", "none"], ids=["gnu-timeout-if-present", "watchdog"])
def test_the_wall_clock_timeout_fires(tmp_path, server, fake, timeout_bin):
    extra = {"FAKE_MODE": "sleep"}
    if timeout_bin:
        extra["QWEN_TIMEOUT_BIN"] = timeout_bin
    t0 = time.time()
    r = run(tmp_path, ["--timeout", "2", "hi"], server, fake, extra=extra)
    assert r.returncode == 5, r.stderr
    assert time.time() - t0 < 18, "the timeout did not cut the run short"


@pytest.mark.parametrize("timeout_bin", ["", "none"], ids=["gnu-timeout-if-present", "watchdog"])
@pytest.mark.parametrize("detached", [False, True], ids=["foreground", "detached"])
def test_a_timed_out_run_is_never_a_success(tmp_path, server, fake, timeout_bin, detached):
    # A claude that ignores SIGTERM and prints a valid answer after the deadline:
    # classify checks rc 124/137 before any JSON is parsed, so even that answer
    # arriving whole can never turn a timed-out run into a success.
    extra = {"FAKE_MODE": "ignoreterm"}
    if timeout_bin:
        extra["QWEN_TIMEOUT_BIN"] = timeout_bin
    if not detached:
        r = run(tmp_path, ["--timeout", "3", "hi"], server, fake, extra=extra)
        assert r.returncode == 5, r.stderr
        assert r.stdout == ""
        assert "TIMEOUT" in r.stderr
    else:
        out = tmp_path / "late.md"
        r = run(tmp_path, ["-w", "--timeout", "3", "-o", posix(out), "hi"], server, fake, extra=extra)
        assert r.returncode == 0, r.stderr
        st = wait_for_status(pathlib.Path(str(out) + ".status"))
        assert "exit=5" in st and "reason=timeout" in st, st
        assert "fake answer" not in (out.read_text(encoding="utf-8") if out.exists() else "")


# ------------------------------------------------------------------ output

def test_out_writes_the_result_to_a_file(tmp_path, server, fake):
    out = tmp_path / "result.md"
    assert run(tmp_path, ["-o", posix(out), "hi"], server, fake).returncode == 0
    assert out.read_text(encoding="utf-8").strip() == "fake answer"


def test_a_relative_out_is_relative_to_the_caller_not_to_cd(tmp_path, server, fake):
    audited = tmp_path / "audited"
    audited.mkdir()
    r = run(tmp_path, ["-C", posix(audited), "-o", "findings.md", "hi"], server, fake)
    assert r.returncode == 0, r.stderr
    assert (tmp_path / "findings.md").exists()
    assert not (audited / "findings.md").exists()


def test_detach_writes_a_status_sidecar(tmp_path, server, fake):
    out = tmp_path / "job.md"
    r = run(tmp_path, ["-w", "-o", posix(out), "hi"], server, fake)
    assert r.returncode == 0, r.stderr
    assert "exit=0" in wait_for_status(pathlib.Path(str(out) + ".status"))
    assert out.read_text(encoding="utf-8").strip() == "fake answer"


def test_detach_returns_before_the_job_finishes(tmp_path, server, fake):
    out = tmp_path / "slow.md"
    t0 = time.time()
    r = run(tmp_path, ["-w", "--timeout", "8", "-o", posix(out), "hi"], server, fake,
            extra={"FAKE_MODE": "sleep"})
    assert r.returncode == 0, r.stderr
    assert time.time() - t0 < 6, "-w must not hold the caller's output open until the job ends"
    assert "exit=5" in wait_for_status(pathlib.Path(str(out) + ".status"))


def test_detach_without_out_creates_a_unique_file(tmp_path, server, fake):
    r = run(tmp_path, ["-w", "hi"], server, fake, extra={"QWEN_OUTDIR": posix(tmp_path)})
    assert r.returncode == 0, r.stderr
    outs = list(tmp_path.glob("qwen-agent-*.out"))
    assert len(outs) == 1
    assert "exit=0" in wait_for_status(pathlib.Path(str(outs[0]) + ".status"))


# ------------------------------------------------------------------ resume

def test_resume_is_passed_through(tmp_path, server, fake):
    r = run(tmp_path, ["--resume", "abc-123", "hi"], server, fake)
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert flag(argv, "--resume") == "abc-123"
    # the prompt still comes last, after the '--' guard
    assert argv[-2:] == ["--", "hi"]


def test_a_long_prompt_goes_to_claude_on_stdin_not_argv(tmp_path, server, fake):
    # Windows caps a command line at 32767 characters (Linux one argument at 128 KiB):
    # a ~35 KB deviation-audit prompt on argv failed to exec ("Argument list too long").
    prompt = "audit this\n" + "x" * 40000 + "\nend"
    (tmp_path / "p.md").write_text(prompt, encoding="utf-8", newline="\n")
    stdin_file = tmp_path / "stdin.txt"
    r = run(tmp_path, ["--resume", "abc-123", "-f", posix(tmp_path / "p.md")], server, fake,
            extra={"FAKE_STDIN": posix(stdin_file)})
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert flag(argv, "--resume") == "abc-123"
    assert "--" not in argv and not any("x" * 1000 in a for a in argv)
    assert stdin_file.read_text(encoding="utf-8") == prompt


def test_a_short_prompt_stays_on_argv(tmp_path, server, fake):
    stdin_file = tmp_path / "stdin.txt"
    r = run(tmp_path, ["short question"], server, fake, extra={"FAKE_STDIN": posix(stdin_file)})
    assert r.returncode == 0, r.stderr
    assert record(tmp_path)[0][-2:] == ["--", "short question"]
    assert stdin_file.read_text(encoding="utf-8") == ""


def test_resume_needs_a_value(tmp_path, server, fake):
    r = run(tmp_path, ["--resume"], server, fake)
    assert r.returncode == 2


@pytest.mark.parametrize("args", [
    ["--resume", "-x"],
    ["--resume=-x"],
    ["--resume", "--model"],
    ["--resume", ""],
    ["--resume="],
], ids=["dash", "dash-eq", "double-dash", "empty", "empty-eq"])
def test_resume_refuses_option_like_values(tmp_path, server, fake, args):
    # A value that reads like an option makes claude treat the argument that
    # follows as the session id and the real one as spare; an empty id resumes
    # nothing while looking like a resume. Neither is a session id, so refuse
    # before anything runs -- on every run, not just --test.
    r = run(tmp_path, [*args, "hi"], server, fake)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--resume" in r.stderr
    assert not (tmp_path / "record.txt").exists()       # claude never ran
    # a real id still passes straight through
    assert run(tmp_path, ["--resume", "abc-123", "hi"], server, fake).returncode == 0


def test_status_line_reports_the_session(tmp_path, server, fake):
    r = run(tmp_path, ["hi"], server, fake)
    assert r.returncode == 0
    assert "session=fake-session-1" in r.stderr


def test_prompt_with_dash_words_works(tmp_path, server, fake):
    r = run(tmp_path, ["hi", "-x", "--", "y"], server, fake)
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert argv[-1] == "hi -x -- y"


# ------------------------------------------------------------------ misc

def test_dry_run_never_prints_secrets(tmp_path, fake):
    r = run(tmp_path, ["--dry-run", "-m", "x", "hi"], fake=fake,
            extra={"QWEN_API_KEY": "sekrit-123", "QWEN_CUSTOM_HEADERS": "X-Token: hdr-456"})
    assert r.returncode == 0, r.stderr
    assert "sekrit-123" not in r.stdout and "hdr-456" not in r.stdout
    assert "<redacted>" in r.stdout


def test_watch_passcode_prints_the_passcode(tmp_path):
    """`--watch-passcode` is the Claude session's answer when the page asks for
    it: ONE line, the passcode, exit 0 -- and it is the watch dir's own key file,
    created on the spot and stable across calls. Extra arguments exit 2."""
    env = {"XDG_CACHE_HOME": posix(tmp_path / "cache")}
    r = run(tmp_path, ["--watch-passcode"], extra=env)
    assert r.returncode == 0, r.stderr
    out = r.stdout.splitlines()
    assert len(out) == 1, r.stdout
    assert re.fullmatch(r"[2-9a-hjkmnp-z]{4}(-[2-9a-hjkmnp-z]{4}){2}", out[0]), out
    key_file = tmp_path / "cache" / "qwen-agent" / "watch" / "send-key"
    assert key_file.read_text(encoding="utf-8").strip() == out[0]
    r = run(tmp_path, ["--watch-passcode"], extra=env)
    assert r.returncode == 0 and r.stdout.splitlines() == out   # the SAME passcode
    r = run(tmp_path, ["--watch-passcode", "extra"], extra=env)
    assert r.returncode == 2
    assert "--watch-passcode" in r.stderr                       # and it says which


def test_list_roles_reads_the_role_dir(tmp_path):
    roles = tmp_path / "roles"
    roles.mkdir()
    (roles / "reviewer.md").write_text("x", encoding="utf-8")
    (roles / "notes.txt").write_text("y", encoding="utf-8")
    r = run(tmp_path, ["--list-roles"], extra={"QWEN_ROLE_DIR": posix(roles)})
    assert r.returncode == 0, r.stderr
    assert "reviewer" in r.stdout and "notes" in r.stdout
    assert ".md" not in r.stdout.replace(posix(roles), "")


def test_help_names_the_command_and_its_environment(tmp_path):
    r = run(tmp_path, ["--help"])
    assert r.returncode == 0
    assert r.stdout.startswith("qwen-agent v")
    for var in ("QWEN_API_KEY", "QWEN_PREFLIGHT", "QWEN_CLAUDE_BIN", "QWEN_OUTDIR"):
        assert var in r.stdout, var


# ------------------------------------------------------------------ --test

def _git_repo(path):
    path.mkdir(exist_ok=True)
    for args in (["init", "-q"], ["config", "user.email", "t@example.com"],
                 ["config", "user.name", "t"]):
        subprocess.run(["git", "-C", str(path), *args], check=True, capture_output=True)
    (path / "a.txt").write_text("a\n")
    subprocess.run(["git", "-C", str(path), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(path), "commit", "-qm", "init"], check=True, capture_output=True)
    return path


def test_test_flag_grants_only_qwen_test(tmp_path, server, fake):
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--test", "-C", posix(repo), "hi"], server, fake,
            extra={"QWEN_TEST_CMD": "true", "QWEN_TEST_WORKTREES": posix(tmp_path / "wts")})
    assert r.returncode == 0, r.stderr
    argv, env = record(tmp_path)
    tools = flag(argv, "--tools").split(",")
    assert "Bash" in tools
    grants = flag(argv, "--allowed-tools").split(",")
    bash_grants = [g for g in grants if g.startswith("Bash")]
    assert bash_grants == ["Bash(qwen-test:*)"]
    assert "Edit" not in grants and "Write" not in grants
    assert "Edit" in tools and "Write" in tools
    wt = env["QWEN_TEST_WORKTREE"]
    assert "Write(%s/**)" % rule_path(wt) in grants
    assert "Edit(%s/**)" % rule_path(wt) in grants
    assert flag(argv, "--add-dir") is not None
    assert "--restricted" in argv and flag(argv, "--permission-mode") == "dontAsk"
    assert env["QWEN_TEST_CMD"] == "true"
    # the worktree is removed when the run ends
    assert not os.path.exists(wt)


def test_test_flag_with_write_grants_edits_everywhere(tmp_path, server, fake):
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--test", "-r", "coder", "-C", posix(repo), "hi"], server, fake,
            extra={"QWEN_TEST_CMD": "true", "QWEN_TEST_WORKTREES": posix(tmp_path / "wts")})
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    grants = flag(argv, "--allowed-tools").split(",")
    assert "Edit" in grants and "Write" in grants
    assert flag(argv, "--permission-mode") == "dontAsk"


def test_coder_test_run_has_no_worktree_grants(tmp_path, server, fake):
    # A coder in write mode owns the repo; the worktree is the harness's scratch
    # space. Granting it as well blurs which tree the coder is supposed to edit.
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--test", "-r", "coder", "-C", posix(repo), "hi"], server, fake,
            extra={"QWEN_TEST_CMD": "true", "QWEN_TEST_WORKTREES": posix(tmp_path / "wts")})
    assert r.returncode == 0, r.stderr
    argv, env = record(tmp_path)
    grants = flag(argv, "--allowed-tools").split(",")
    assert "Edit" in grants and "Write" in grants
    assert not [g for g in grants if g.startswith(("Edit(//", "Write(//"))]
    assert "--add-dir" not in argv                     # the worktree is not even shared
    assert same_path(env["QWEN_TEST_WORKTREE"]).startswith(same_path(tmp_path / "wts"))  # still named in the env


def test_test_flag_sets_bash_timeouts(tmp_path, fake):
    # The Bash tool must not cut qwen-test off before the test timeout does.
    r = run(tmp_path, ["--dry-run", "--test", "hi"], fake=fake,
            extra={"QWEN_TEST_CMD": "true", "QWEN_TEST_TIMEOUT": "120"})
    assert r.returncode == 0, r.stderr
    assert "BASH_DEFAULT_TIMEOUT_MS=180000" in r.stdout      # (120 + 60) * 1000
    assert "BASH_MAX_TIMEOUT_MS=180000" in r.stdout
    r = run(tmp_path, ["--dry-run", "--test", "hi"], fake=fake, extra={"QWEN_TEST_CMD": "true"})
    assert r.returncode == 0, r.stderr
    assert "BASH_DEFAULT_TIMEOUT_MS=660000" in r.stdout      # the 600s default + 60
    assert "BASH_MAX_TIMEOUT_MS=660000" in r.stdout


def _dry_argv(r):
    """The argv lines of a --dry-run, without the brackets."""
    return [ln.strip()[1:-1] for ln in r.stdout.splitlines() if ln.startswith("  [")]


def test_test_flag_read_only_run_is_restricted_and_dont_ask(tmp_path, fake):
    # The fence must not depend on the user's or the repo's Claude settings.
    r = run(tmp_path, ["--dry-run", "-q", "--test", "hi"], fake=fake, extra={"QWEN_TEST_CMD": "true"})
    assert r.returncode == 0, r.stderr
    argv = _dry_argv(r)
    assert "--restricted" in argv
    assert flag(argv, "--permission-mode") == "dontAsk"
    # -q cannot hide that a read-only run now gains Bash and worktree writes
    assert "WARNING" in r.stderr and "gains Bash" in r.stderr


def test_test_flag_write_run_is_restricted_and_dont_ask(tmp_path, fake):
    r = run(tmp_path, ["--dry-run", "--test", "-r", "coder", "hi"], fake=fake,
            extra={"QWEN_TEST_CMD": "true"})
    assert r.returncode == 0, r.stderr
    argv = _dry_argv(r)
    assert "--restricted" in argv
    # dontAsk, not acceptEdits: edits happen because --allowed-tools grants them,
    # and acceptEdits would auto-accept edits the fence never granted.
    assert flag(argv, "--permission-mode") == "dontAsk"
    assert "gains Bash" not in r.stderr


def test_restricted_only_with_test(tmp_path, fake):
    r = run(tmp_path, ["--dry-run", "hi"], fake=fake)
    assert r.returncode == 0, r.stderr
    assert "--restricted" not in _dry_argv(r)


@pytest.mark.parametrize("args,needle", [
    (["--permission-mode", "bypassPermissions"], "bypassPermissions"),
    (["--permission-mode=bypassPermissions"], "bypassPermissions"),
    (["--toolset", "Read,Bash"], "--toolset"),
    (["--toolset=Read"], "--toolset"),
    (["--read-only"], "--read-only"),
], ids=["bypass", "bypass-eq", "toolset", "toolset-eq", "read-only"])
def test_test_flag_refuses_fence_overrides(tmp_path, fake, args, needle):
    r = run(tmp_path, ["--dry-run", "--test", *args, "hi"], fake=fake, extra={"QWEN_TEST_CMD": "true"})
    assert r.returncode == 2, r.stdout + r.stderr
    assert needle in r.stderr
    assert not (tmp_path / "record.txt").exists()       # claude never ran


def test_test_runs_always_use_dont_ask(tmp_path, server, fake):
    # dontAsk asks nothing: whatever was not granted is refused, on write runs
    # too -- their edits arrive already granted through --allowed-tools.
    repo = _git_repo(tmp_path / "repo")
    extra = {"QWEN_TEST_CMD": "true", "QWEN_TEST_WORKTREES": posix(tmp_path / "wts")}
    r = run(tmp_path, ["--test", "-C", posix(repo), "hi"], server, fake, extra=extra)
    assert r.returncode == 0, r.stderr
    assert flag(record(tmp_path)[0], "--permission-mode") == "dontAsk"
    r = run(tmp_path, ["--test", "-r", "coder", "-C", posix(repo), "hi"], server, fake, extra=extra)
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert flag(argv, "--permission-mode") == "dontAsk"
    # and the coder still edits, through the grants -- not through acceptEdits
    grants = flag(argv, "--allowed-tools").split(",")
    assert "Edit" in grants and "Write" in grants and "MultiEdit" in grants


@pytest.mark.parametrize("args", [
    ["--permission-mode", "acceptEdits"],
    ["--permission-mode=dontAsk"],          # even the value --test itself uses
    ["--permission-mode", "bypassPermissions"],
], ids=["accept-edits", "own-value", "bypass"])
def test_test_refuses_explicit_permission_mode(tmp_path, fake, args):
    # Any hand-picked mode could skip the grants that fence qwen-test.
    r = run(tmp_path, ["--dry-run", "--test", *args, "hi"], fake=fake, extra={"QWEN_TEST_CMD": "true"})
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--permission-mode" in r.stderr
    assert not (tmp_path / "record.txt").exists()       # claude never ran
    # without --test the mode stays the caller's to choose
    r = run(tmp_path, ["--dry-run", "--permission-mode", "plan", "hi"], fake=fake)
    assert r.returncode == 0, r.stderr
    assert flag(_dry_argv(r), "--permission-mode") == "plan"


def test_test_drops_setting_sources(tmp_path, fake):
    # --restricted already ignores settings files; --setting-sources under
    # --test would only advertise the door the fence exists to shut.
    r = run(tmp_path, ["--dry-run", "--test", "hi"], fake=fake,
            extra={"QWEN_TEST_CMD": "true", "QWEN_SETTING_SOURCES": "project,local"})
    assert r.returncode == 0, r.stderr
    assert "--setting-sources" not in _dry_argv(r)
    # a run without --test still gets it
    r = run(tmp_path, ["--dry-run", "hi"], fake=fake, extra={"QWEN_SETTING_SOURCES": "project,local"})
    assert r.returncode == 0, r.stderr
    assert flag(_dry_argv(r), "--setting-sources") == "project,local"


FAKE_ARGV_NUL = r'''#!/usr/bin/env bash
# Records argv NUL-separated -- a multi-line --append-system-prompt does not
# survive the line-per-arg record.txt format -- and answers with a plain result.
if [ "${1:-}" = --help ]; then echo "  --restricted  Restricted mode"; exit 0; fi
printf '%s\0' "$@" > "$FAKE_ARGV_FILE"
printf '%s\n' '{"type":"result","subtype":"success","is_error":false,"num_turns":1,"result":"ok","session_id":"fake-s"}'
'''


def _sys_prompt(tmp_path, server, args):
    """The --append-system-prompt value the run passes to claude (None if absent)."""
    f = tmp_path / "fake-argv"
    f.write_text(FAKE_ARGV_NUL, encoding="utf-8", newline="\n")
    f.chmod(0o755)
    r = run(tmp_path, args, server, f,
            extra={"QWEN_TEST_CMD": "true", "QWEN_TEST_WORKTREES": posix(tmp_path / "wts"),
                   "FAKE_ARGV_FILE": posix(tmp_path / "argv.bin")})
    assert r.returncode == 0, r.stderr
    argv = [p.decode("utf-8", "replace") for p in (tmp_path / "argv.bin").read_bytes().split(b"\0") if p]
    return flag(argv, "--append-system-prompt")


def test_test_appends_fence_note(tmp_path, server):
    # The first sentence names the TOOL the model must use: in a benchmark run it
    # called a tool literally named `qwen-test` three times, because "your only
    # shell command" reads like a tool name.
    fence = ("Your only shell command is `qwen-test [SELECTOR]`, run with the Bash tool "
             "(it is a command, not a tool).")
    repo = _git_repo(tmp_path / "repo")
    p = _sys_prompt(tmp_path, server,
                    ["--test", "-r", "coder", "-s", "EXTRA-SYS-TEXT", "-C", posix(repo), "hi"])
    assert fence in p
    assert "Every other Bash command is denied and wastes a turn." in p
    assert "Instead of cat/head/tail use Read; instead of grep/rg use Grep; " \
           "instead of find/ls use Glob." in p
    assert "You cannot run git, python, pip, env or which. " \
           "To check a change, run its test with qwen-test." in p
    # after the role text and the -s text, not before them
    assert 0 <= p.index("CODER") < p.index("EXTRA-SYS-TEXT") < p.index(fence)
    # every role gets it -- a read-only auditor run too
    p = _sys_prompt(tmp_path, server, ["--test", "-r", "auditor", "-C", posix(repo), "hi"])
    assert fence in p and "CODE AUDITOR" in p
    # without --test the system prompt is untouched
    p = _sys_prompt(tmp_path, server, ["-r", "coder", "hi"])
    assert "Your only shell command" not in (p or "")


def test_coder_role_has_spec_and_leniency_rules(tmp_path, server):
    # Benchmark finding: the coder stopped at "it works" instead of "it matches
    # the spec". The role carries the two rules verbatim.
    p = _sys_prompt(tmp_path, server, ["-r", "coder", "hi"])
    flat = " ".join(p.split())
    assert ("- Before you stop, compare your actual output with every explicit requirement in the spec "
            "(names, headers, exact messages, output shape). Read the files you wrote.") in flat
    assert ("- Do not add leniency the spec did not ask for (trimming, normalising, accepting malformed "
            "input), and do not special-case the examples.") in flat


def test_test_flag_needs_a_claude_with_restricted(tmp_path, fake):
    r = run(tmp_path, ["--dry-run", "--test", "hi"], fake=fake,
            extra={"QWEN_TEST_CMD": "true", "FAKE_NO_RESTRICTED": "1"})
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--restricted" in r.stderr and "upgrade claude" in r.stderr
    # without --test an older claude is still fine
    assert run(tmp_path, ["--dry-run", "hi"], fake=fake,
               extra={"FAKE_NO_RESTRICTED": "1"}).returncode == 0


def test_test_flag_outside_a_repo_is_a_usage_error(tmp_path, server, fake):
    r = run(tmp_path, ["--test", "-C", posix(tmp_path), "hi"], server, fake,
            extra={"QWEN_TEST_CMD": "true"})
    assert r.returncode == 2
    assert "git repository" in r.stderr


def test_test_flag_refuses_detach(tmp_path, server, fake):
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--test", "-w", "-C", posix(repo), "hi"], server, fake,
            extra={"QWEN_TEST_CMD": "true"})
    assert r.returncode == 2


def test_test_flag_needs_a_test_command(tmp_path, server, fake):
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--test", "-C", posix(repo), "hi"], server, fake)
    assert r.returncode == 2
    assert "QWEN_TEST_CMD" in r.stderr


@pytest.mark.parametrize("cmd", ["", " ", "\t ", " \n "], ids=["empty", "space", "tab", "newline"])
def test_test_refuses_whitespace_test_cmd(tmp_path, fake, cmd):
    # Whitespace-only survives a bare -n test but splits into nothing, so every
    # qwen-test in the run would die; qwen-agent must read it as unset, the way
    # qwen-sweep's guard already does.
    r = run(tmp_path, ["--dry-run", "--test", "hi"], fake=fake, extra={"QWEN_TEST_CMD": cmd})
    assert r.returncode == 2, r.stdout + r.stderr
    assert "QWEN_TEST_CMD" in r.stderr
    # a real command is still accepted
    r = run(tmp_path, ["--dry-run", "--test", "hi"], fake=fake, extra={"QWEN_TEST_CMD": "true"})
    assert r.returncode == 0, r.stderr


def test_coder_role_implies_write(tmp_path, server, fake):
    r = run(tmp_path, ["-r", "coder", "hi"], server, fake)
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert "Edit" in flag(argv, "--tools")


def test_test_flag_refuses_all_tools(tmp_path, server, fake):
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--test", "--all-tools", "-C", posix(repo), "hi"], server, fake,
            extra={"QWEN_TEST_CMD": "true"})
    assert r.returncode == 2
    assert "--all-tools" in r.stderr


@pytest.mark.parametrize("args", [
    ["-t", "Bash(qwen-test:*)"],
    ["--tools", "Bash(ls:*)"],
    ["--tools=Bash(ls:*)"],
], ids=["short", "long", "equals"])
def test_test_refuses_explicit_tool_grants(tmp_path, fake, args):
    # An explicit --allowed-tools list REPLACES the qwen-test-only grants, so
    # `--test -t 'Bash(*)'` would hand an unrestricted shell to a dontAsk run.
    # The fence cannot be widened from the command line.
    r = run(tmp_path, ["--dry-run", "--test", *args, "hi"], fake=fake, extra={"QWEN_TEST_CMD": "true"})
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--tools" in r.stderr                      # the message names the flag
    assert not (tmp_path / "record.txt").exists()     # claude never ran
    # without --test, the grant list is still the caller's to choose
    assert run(tmp_path, ["--dry-run", *args, "hi"], fake=fake).returncode == 0


# ------------------------------------------------------------------ --web

def test_no_web_tools_by_default(tmp_path, server, fake):
    # Benchmark finding turned into policy: no run gets the web unless --web
    # asks for it. Every role, plain and --write runs, with and without --test.
    repo = _git_repo(tmp_path / "repo")
    extra = {"QWEN_TEST_CMD": "true", "QWEN_TEST_WORKTREES": posix(tmp_path / "wts")}
    for role in ([], ["-r", "auditor"], ["-r", "coder"], ["-r", "mechanic"],
                 ["-r", "plain"], ["--write"]):
        for args in (role, ["--test", *role]):
            r = run(tmp_path, [*args, "-C", posix(repo), "hi"], server, fake, extra=extra)
            assert r.returncode == 0, "%s: %s" % (args, r.stderr)
            argv, _ = record(tmp_path)
            assert not [a for a in argv if "WebFetch" in a or "WebSearch" in a], args


def test_web_adds_only_webfetch(tmp_path, server, fake):
    repo = _git_repo(tmp_path / "repo")
    extra = {"QWEN_TEST_CMD": "true", "QWEN_TEST_WORKTREES": posix(tmp_path / "wts")}
    for args in (["--web"], ["--web", "--write"], ["--web", "-r", "coder"],
                 ["--web", "--test"], ["--test", "-r", "coder", "--web"]):
        r = run(tmp_path, [*args, "-C", posix(repo), "hi"], server, fake, extra=extra)
        assert r.returncode == 0, "%s: %s" % (args, r.stderr)
        argv, _ = record(tmp_path)
        assert "WebFetch" in flag(argv, "--tools").split(","), args
        assert "WebFetch" in flag(argv, "--allowed-tools").split(","), args
        # never WebSearch: Claude Code sends it as a server-side tool and vLLM
        # rejects the request outright (body.tools.0.input_schema Field required)
        assert not [a for a in argv if "WebSearch" in a], args
    # the env form does the same
    assert run(tmp_path, ["-C", posix(repo), "hi"], server, fake,
               extra=dict(extra, QWEN_WEB="1")).returncode == 0
    argv, _ = record(tmp_path)
    assert "WebFetch" in flag(argv, "--tools").split(",")
    # --web does not widen the fixed --test grants beyond WebFetch
    assert run(tmp_path, ["--test", "--web", "-C", posix(repo), "hi"], server, fake,
               extra=extra).returncode == 0
    grants = flag(record(tmp_path)[0], "--allowed-tools").split(",")
    assert "Bash(qwen-test:*)" in grants and "WebFetch" in grants
    # --all-tools keeps today's behaviour: already unrestricted, no --tools at all
    assert run(tmp_path, ["--web", "--all-tools", "-C", posix(repo), "hi"], server, fake,
               extra=extra).returncode == 0
    assert flag(record(tmp_path)[0], "--tools") is None


def test_web_with_test_warns(tmp_path, server, fake):
    # Tests and checks can be gamed by fetching upstream answers -- the run
    # proceeds, but it says so, and -q must not hide it.
    repo = _git_repo(tmp_path / "repo")
    extra = {"QWEN_TEST_CMD": "true", "QWEN_TEST_WORKTREES": posix(tmp_path / "wts"),
             "QWEN_WEB": "1"}
    r = run(tmp_path, ["--test", "-C", posix(repo), "hi"], server, fake, extra=extra)
    assert r.returncode == 0, r.stderr
    # the LINE starts with the flag pair, not "qwen-agent: WARNING: ..."
    assert any(ln.startswith("WARNING: --web with --test") for ln in r.stderr.splitlines())
    assert "gamed" in r.stderr and "upstream" in r.stderr
    # without --test there is no warning (nothing to game), web still on
    r = run(tmp_path, ["-C", posix(repo), "hi"], server, fake, extra=extra)
    assert r.returncode == 0 and "--web with --test" not in r.stderr
    assert "WebFetch" in flag(record(tmp_path)[0], "--tools").split(",")


def _repro_run(tmp_path, server, fake, args):
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--test", *args, "-C", posix(repo), "hi"], server, fake,
            extra={"QWEN_TEST_CMD": "true", "FAKE_MODE": "repro",
                   "QWEN_TEST_WORKTREES": posix(tmp_path / "wts")})
    return repo, r


def test_repro_files_listed_for_read_only_run(tmp_path, server, fake):
    repo, r = _repro_run(tmp_path, server, fake, [])
    assert r.returncode == 0, r.stderr
    assert "## REPRO FILES" in r.stdout, r.stdout + r.stderr
    assert "### test_repro.py" in r.stdout
    assert "assert False" in r.stdout
    st = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                        check=True, capture_output=True, text=True)
    assert st.stdout.strip() == ""


def test_repro_files_absent_with_json(tmp_path, server, fake):
    _, r = _repro_run(tmp_path, server, fake, ["--json"])
    assert r.returncode == 0, r.stderr
    assert "REPRO FILES" not in r.stdout
    json.loads(r.stdout)


def test_repro_files_absent_in_write_mode(tmp_path, server, fake):
    _, r = _repro_run(tmp_path, server, fake, ["-r", "coder"])
    assert r.returncode == 0, r.stderr
    assert "REPRO FILES" not in r.stdout


FAKE_SCRIPTED = r'''#!/usr/bin/env bash
# Each call: record argv, then print the next scripted JSON result.
if [ "${1:-}" = --help ]; then echo "  --restricted  Restricted mode"; exit 0; fi
for a in "$@"; do printf 'ARG:%s\n' "$a"; done >> "$FAKE_RECORD"
printf -- '---\n' >> "$FAKE_RECORD"
n=$(cat "$FAKE_RECORD.n" 2>/dev/null || echo 0); echo $((n + 1)) > "$FAKE_RECORD.n"
if [ "$n" -ge 1 ]; then printf good > "$PWD/value.txt"; fi
printf '%s\n' '{"type":"result","subtype":"success","is_error":false,"num_turns":1,"result":"worked","session_id":"sess-9","usage":{"input_tokens":5,"output_tokens":1},"permission_denials":[]}'
'''


def test_until_done_without_audit_is_done(tmp_path, server):
    fake2 = tmp_path / "fake2"
    fake2.write_text(FAKE_SCRIPTED, encoding="utf-8", newline="\n"); fake2.chmod(0o755)
    repo = _git_repo(tmp_path / "repo")
    (repo / "value.txt").write_text("bad")
    (repo / "check.py").write_text("import sys\nsys.exit(0 if open('value.txt').read()=='good' else 1)\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "v"], check=True, capture_output=True)
    task = tmp_path / "task.md"
    task.write_text("- [ ] value good -- check: test ALL\n")
    py = shutil.which("python3") or shutil.which("python")
    r = run(tmp_path, ["--until-done", posix(task), "-C", posix(repo), "--no-deviation-audit"], server, fake2,
            extra={"QWEN_TEST_CMD": "%s check.py" % posix(py),
                   "QWEN_AGENT_STATE": posix(tmp_path / "state"),
                   "QWEN_TEST_WORKTREES": posix(tmp_path / "wts"),
                   "QWEN_SUPERVISOR_BACKOFF": "0"}, timeout=180)
    assert r.returncode == 0, r.stdout + r.stderr
    rec = (tmp_path / "record.txt").read_text()
    assert "ARG:--resume\nARG:sess-9" in rec        # round 2 resumed round 1's session


def test_until_done_reads_test_cmd_from_config(tmp_path, server, fake):
    # The supervisor is exec'd, so it only sees what qwen-agent.sh EXPORTED.
    # With QWEN_TEST_CMD set only in the config file and absent from the
    # environment, an un-exported value makes the run refuse ("not set").
    py = posix(shutil.which("python3") or shutil.which("python"))
    cfg = tmp_path / "config"
    cfg.write_text('QWEN_TEST_CMD=\'%s -c "pass"\'\n' % py, encoding="utf-8", newline="\n")
    repo = _git_repo(tmp_path / "repo")
    task = tmp_path / "task.md"
    task.write_text("- [ ] value good -- check: test ALL\n")
    r = run(tmp_path, ["--until-done", posix(task), "-C", posix(repo), "--no-deviation-audit"],
            server, fake,
            extra={"QWEN_CONFIG": posix(cfg), "QWEN_AGENT_STATE": posix(tmp_path / "state"),
                   "QWEN_TEST_WORKTREES": posix(tmp_path / "wts")})
    assert r.returncode == 0, r.stdout + r.stderr


def _ud(tmp_path, args, extra=None):
    return run(tmp_path, ["--until-done", "t.md", *args], None, None,
               extra=dict({"QWEN_PREFLIGHT": "0"}, **(extra or {})))


@pytest.mark.parametrize("args,needle", [
    (["fix it"], "prompt"),
    (["--", "fix it"], "prompt"),
    (["-f", "x.md"], "-f"),
    (["--prompt-file=x.md"], "--prompt-file"),
    (["--json"], "--json"),
    (["--resume", "abc"], "--resume"),
    (["-o", "out.md"], "-o"),
    (["-r", "auditor"], "coder"),
    (["--role=auditor"], "coder"),
])
def test_until_done_refuses_round_owned_options(tmp_path, args, needle):
    r = _ud(tmp_path, args)
    assert r.returncode == 2, r.stdout + r.stderr
    assert needle in r.stderr


@pytest.mark.parametrize("args,needle", [
    (["--toolset", "Read,Bash"], "--toolset"),
    (["--toolset=Read,Bash"], "--toolset"),
    (["--read-only"], "--read-only"),
    (["--all-tools"], "--all-tools"),
    (["--permission-mode", "acceptEdits"], "--permission-mode"),
    (["--permission-mode=acceptEdits"], "--permission-mode"),
])
def test_until_done_refuses_fence_flags(tmp_path, args, needle):
    # Every round runs --test, and --test owns the tool policy; these collide
    # with the fence, so they must die here, not at each round's qwen-agent.
    r = _ud(tmp_path, args)
    assert r.returncode == 2, r.stdout + r.stderr
    assert needle in r.stderr
    assert not (tmp_path / "record.txt").exists()       # nothing ran


@pytest.mark.parametrize("args,needle", [
    (["-t", "Bash(*)"], "-t"),
    (["--tools", "Bash(*)"], "--tools"),
    (["--tools=Bash(*)"], "--tools"),
    (["--unrestricted"], "--unrestricted"),
    (["-D", "/"], "-D"),
    (["--add-dir", "/"], "--add-dir"),
    (["--add-dir=/"], "--add-dir"),
], ids=["t", "tools", "tools-eq", "unrestricted", "D", "add-dir", "add-dir-eq"])
def test_until_done_refuses_grant_and_dir_flags(tmp_path, args, needle):
    # -t/--tools and --unrestricted collide with every round's --test fence, and
    # -D/--add-dir would widen the coder's file access past its own tree --
    # -D / reaches the whole disk. Refuse them all before the first round.
    r = _ud(tmp_path, args)
    assert r.returncode == 2, r.stdout + r.stderr
    assert needle in r.stderr
    assert not (tmp_path / "record.txt").exists()       # nothing ran


@pytest.mark.parametrize("args", [
    ["--role-file", "role.md"],
    ["--role-file=role.md"],
])
def test_until_done_refuses_role_file(tmp_path, args):
    # --role-file replaces the coder role every round runs with; a custom file
    # carries no coder instructions, so the rounds silently turn read-only and
    # the loop "codes" without ever writing. Refuse it up front.
    r = _ud(tmp_path, args)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--role-file" in r.stderr
    assert not (tmp_path / "record.txt").exists()       # nothing ran


def test_until_done_forwards_filtered_options(tmp_path):
    fakepy = tmp_path / "fakepy"
    fakepy.write_text('#!/usr/bin/env bash\n[ "$1" = -c ] && exit 0\n'
                      'for a in "$@"; do printf "ARG:%s\\n" "$a"; done > "$FAKE_RECORD"\n',
                      encoding="utf-8", newline="\n")
    fakepy.chmod(0o755)
    (tmp_path / "sub").mkdir()
    r = run(tmp_path, ["--until-done", "t.md", "-C", "sub", "--max-rounds=3", "--model", "a b",
                       "--test", "-r", "coder"], None, None,
            extra={"QWEN_PYTHON": posix(fakepy)})
    assert r.returncode == 0, r.stdout + r.stderr
    argv, _ = record(tmp_path)
    assert same_path(flag(argv, "--repo")) == same_path(tmp_path / "sub")
    assert argv.count("--max-rounds") + sum(a.startswith("--max-rounds=") for a in argv) == 1
    assert argv[argv.index("--") + 1:] == ["--model", "a b"]


def test_no_subagents_by_default(tmp_path, server, fake):
    # Subagents are opt-in: on a small GPU every subagent is one more concurrent request.
    repo = _git_repo(tmp_path / "repo")
    extra = {"QWEN_TEST_CMD": "true", "QWEN_TEST_WORKTREES": posix(tmp_path / "wts")}
    for args in ([], ["--write"], ["-r", "coder"], ["-r", "auditor"], ["--test"], ["--test", "-r", "coder"]):
        r = run(tmp_path, [*args, "-C", posix(repo), "hi"], server, fake, extra=extra)
        assert r.returncode == 0, "%s: %s" % (args, r.stderr)
        argv, _ = record(tmp_path)
        assert "Task" not in (flag(argv, "--tools") or "").split(","), args
        assert "Task" not in (flag(argv, "--allowed-tools") or "").split(","), args


def test_subagents_flag_adds_task_and_keeps_the_fence(tmp_path, server, fake):
    repo = _git_repo(tmp_path / "repo")
    extra = {"QWEN_TEST_CMD": "true", "QWEN_TEST_WORKTREES": posix(tmp_path / "wts")}
    for args in (["--subagents"], ["--subagents", "-r", "coder"], ["--test", "-r", "coder", "--subagents"]):
        r = run(tmp_path, [*args, "-C", posix(repo), "hi"], server, fake, extra=extra)
        assert r.returncode == 0, "%s: %s" % (args, r.stderr)
        argv, _ = record(tmp_path)
        assert "Task" in flag(argv, "--tools").split(","), args
        assert "Task" in flag(argv, "--allowed-tools").split(","), args
    # under --test the shell grant is still qwen-test only, and no web tool rides along
    grants = flag(argv, "--allowed-tools").split(",")
    assert [g for g in grants if g.startswith("Bash")] == ["Bash(qwen-test:*)"]
    assert "WebFetch" not in grants
    # the env form does the same
    assert run(tmp_path, ["-C", posix(repo), "hi"], server, fake,
               extra=dict(extra, QWEN_SUBAGENTS="1")).returncode == 0
    assert "Task" in flag(record(tmp_path)[0], "--tools").split(",")


def test_subagents_note_only_when_enabled(tmp_path, server):
    note = "delegate broad reading and searching"
    assert note in (_sys_prompt(tmp_path, server, ["--subagents", "-r", "coder", "hi"]) or "")
    assert note not in (_sys_prompt(tmp_path, server, ["-r", "coder", "hi"]) or "")


# ------------------------------------------------- --no-subagents / --no-web (the pins)
# The hole the pins close: a QWEN_SUBAGENTS=1 or QWEN_WEB=1 line in the env or the
# config file reached every session -- the launcher reads them right after sourcing
# the config (lines ~141/143) -- and no flag could turn them back off. Each pin
# forces its capability off whatever its source, and contradicts a typed request.

def test_no_subagents_beats_config_qwen_subagents(tmp_path, server, fake):
    cfg = tmp_path / "config"
    cfg.write_text("QWEN_SUBAGENTS=1\n", encoding="utf-8")
    extra = {"QWEN_CONFIG": posix(cfg)}
    # --shallow keeps depth out of the way: the config line is the only thing here
    # that can add Task -- and it really does (so it is the pin that removes it)
    r = run(tmp_path, ["--shallow", "hi"], server, fake, extra=extra)
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert "Task" in flag(argv, "--tools").split(",")
    assert "Task" in flag(argv, "--allowed-tools").split(",")
    r = run(tmp_path, ["--no-subagents", "--shallow", "hi"], server, fake, extra=extra)
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert "Task" not in (flag(argv, "--tools") or "").split(",")
    assert "Task" not in (flag(argv, "--allowed-tools") or "").split(",")


def test_no_web_beats_env_qwen_web(tmp_path, server, fake):
    # the env form this time: QWEN_WEB=1 exports in, WebFetch is in, the pin kicks it out
    extra = {"QWEN_WEB": "1"}
    r = run(tmp_path, ["--shallow", "hi"], server, fake, extra=extra)
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert "WebFetch" in flag(argv, "--allowed-tools").split(",")
    r = run(tmp_path, ["--no-web", "--shallow", "hi"], server, fake, extra=extra)
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert "WebFetch" not in (flag(argv, "--tools") or "").split(",")
    assert "WebFetch" not in (flag(argv, "--allowed-tools") or "").split(",")


def test_no_subagents_beats_default_depth(tmp_path, server, fake):
    # default depth (no --shallow) implies SUBAGENTS=1; the pin wins over that too.
    # --dry-run prints the FIRST call's argv, so the assertion sees the call the
    # depth block acts on, not the review round's resume of it.
    r = run(tmp_path, ["--dry-run", "-r", "coder", "hi"], None, fake,
            extra={"QWEN_DEPTH": ""})
    assert r.returncode == 0, r.stderr
    argv = _dry_argv(r)
    assert "Task" in flag(argv, "--allowed-tools").split(",")
    r = run(tmp_path, ["--no-subagents", "--dry-run", "-r", "coder", "hi"], None, fake,
            extra={"QWEN_DEPTH": ""})
    assert r.returncode == 0, r.stderr
    argv = _dry_argv(r)
    assert "Task" not in (flag(argv, "--tools") or "").split(",")
    assert "Task" not in (flag(argv, "--allowed-tools") or "").split(",")


@pytest.mark.parametrize("other", ["--subagents", "--subagents-nudge",
                                   "--subagents-push", "--deep"])
def test_no_subagents_refuses_typed_subagents_flags(tmp_path, server, fake, other):
    # a typed request for Task contradicts the pin that forces it off -- the env and
    # the config file are no contradiction (beating them is the pin's job)
    r = run(tmp_path, ["--no-subagents", other, "hi"], server, fake)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--no-subagents" in r.stderr and other in r.stderr
    assert not (tmp_path / "record.txt").exists()       # nothing ran


def test_no_web_refuses_web(tmp_path, server, fake):
    r = run(tmp_path, ["--no-web", "--web", "hi"], server, fake)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--no-web" in r.stderr and "--web" in r.stderr
    assert not (tmp_path / "record.txt").exists()       # nothing ran


def test_no_subagents_until_done_rounds_get_the_pin_not_the_push(tmp_path):
    # The loop's own default-depth decomposition implies --subagents-push for the
    # rounds; a typed pin outranks an implied part (and a round handed both flags
    # would refuse the pair and die), exactly as the delegation tokens already do.
    fakepy = tmp_path / "fakepy"
    fakepy.write_text('#!/usr/bin/env bash\n[ "$1" = -c ] && exit 0\n'
                      'for a in "$@"; do printf "ARG:%s\\n" "$a"; done > "$FAKE_RECORD"\n',
                      encoding="utf-8", newline="\n")
    fakepy.chmod(0o755)
    r = run(tmp_path, ["--until-done", "t.md", "--no-subagents"], None, None,
            extra={"QWEN_PYTHON": posix(fakepy), "QWEN_PREFLIGHT": "0", "QWEN_DEPTH": ""})
    assert r.returncode == 0, r.stdout + r.stderr
    argv, _ = record(tmp_path)
    sep = argv.index("--")
    assert "--no-subagents" in argv[sep + 1:]                # forwarded: every round is pinned
    assert "--subagents-push" not in argv[sep + 1:]          # the implied push stepped aside
    assert "--role-variant" in argv[sep + 1:]                # the rest of the decomposition stands


@pytest.mark.parametrize("arg", ["--no-web=1", "--no-subagents=1"])
def test_no_web_and_no_subagents_refuse_values(tmp_path, server, fake, arg):
    # valueless switches: an '=value' would split into the switch plus an orphan
    # value that reads like the prompt -- refused where the message names the flag
    r = run(tmp_path, [arg, "hi"], server, fake)
    assert r.returncode == 2, r.stdout + r.stderr
    assert arg.split("=")[0] in r.stderr and "takes no value" in r.stderr
    assert not (tmp_path / "record.txt").exists()       # nothing ran


# ------------------------------------------------------------ --mcp-config / --toolset none

def test_mcp_config_passes_file_and_strict(tmp_path, server, fake):
    cfg = tmp_path / "mcp.json"
    cfg.write_text('{"mcpServers": {}}', encoding="utf-8")
    r = run(tmp_path, ["--mcp-config", posix(cfg), "hi"], server, fake)
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert flag(argv, "--mcp-config").endswith("mcp.json")
    assert "--strict-mcp-config" in argv


def test_mcp_config_missing_file_is_usage(tmp_path, server, fake):
    r = run(tmp_path, ["--mcp-config", posix(tmp_path / "nope.json"), "hi"], server, fake)
    assert r.returncode == 2
    assert "--mcp-config" in r.stderr
    assert not (tmp_path / "record.txt").exists()


def test_toolset_none_passes_empty_tools(tmp_path, server, fake):
    r = run(tmp_path, ["--toolset", "none", "hi"], server, fake)
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert flag(argv, "--tools") == ""


def test_toolset_none_with_web_and_subagents(tmp_path, server, fake):
    assert run(tmp_path, ["--toolset", "none", "--web", "hi"], server, fake).returncode == 0
    assert flag(record(tmp_path)[0], "--tools") == "WebFetch"
    assert run(tmp_path, ["--toolset", "none", "--subagents", "hi"], server, fake).returncode == 0
    assert flag(record(tmp_path)[0], "--tools") == "Task"


def test_interactive_refuses_mcp_config(tmp_path, server, fake):
    r = run(tmp_path, ["--interactive", "--mcp-config", "x.json"], server, fake)
    assert r.returncode == 2
    assert "--mcp-config" in r.stderr


def test_until_done_refuses_mcp_config(tmp_path, server, fake):
    task = tmp_path / "t.md"
    task.write_text("# Checklist\n- [ ] a -- check: none\n", encoding="utf-8")
    r = run(tmp_path, ["--until-done", posix(task), "--mcp-config", "x.json"], server, fake)
    assert r.returncode == 2
    assert "--mcp-config" in r.stderr


def test_mcp_config_relative_path_is_the_callers(tmp_path, server, fake):
    # run() executes with cwd=tmp_path, so tmp_path IS the caller's directory.
    # The audited wd/ holds a DIFFERENT mcp.json: claude resolves a relative
    # string inside -C, so handing it the bare name would let the directory
    # under audit choose which MCP servers (arbitrary commands) start.
    caller_cfg = tmp_path / "mcp.json"
    caller_cfg.write_text('{"mcpServers": {"caller": {}}}', encoding="utf-8")
    wd = tmp_path / "wd"
    wd.mkdir()
    (wd / "mcp.json").write_text('{"mcpServers": {"auditee": {}}}', encoding="utf-8")
    r = run(tmp_path, ["-C", "wd", "--mcp-config", "mcp.json", "hi"], server, fake)
    assert r.returncode == 0, r.stderr
    got = flag(record(tmp_path)[0], "--mcp-config")
    assert got is not None and got != "mcp.json"               # absolutized
    assert same_path(got) == same_path(caller_cfg)            # the caller's file


def test_mcp_config_relative_path_only_in_workdir_is_refused(tmp_path, server, fake):
    # Only wd/mcp.json exists: --mcp-config names the CALLER's file, so this is
    # a usage error, never a silent hand-off of the auditee's server list.
    wd = tmp_path / "wd"
    wd.mkdir()
    (wd / "mcp.json").write_text('{"mcpServers": {}}', encoding="utf-8")
    r = run(tmp_path, ["-C", "wd", "--mcp-config", "mcp.json", "hi"], server, fake)
    assert r.returncode == 2
    assert "--mcp-config" in r.stderr
    assert not (tmp_path / "record.txt").exists()       # claude never ran


def test_mcp_config_strict_even_with_all_tools(tmp_path, server, fake):
    # --all-tools drops the strict default for CONFIGURED servers, but when the
    # caller names the file only that file may load, on every setting.
    cfg = tmp_path / "mcp.json"
    cfg.write_text('{"mcpServers": {}}', encoding="utf-8")
    r = run(tmp_path, ["--all-tools", "--mcp-config", posix(cfg), "hi"], server, fake)
    assert r.returncode == 0, r.stderr
    assert "--strict-mcp-config" in record(tmp_path)[0]


@pytest.mark.parametrize("args", [["--mcp-config", ""], ["--mcp-config="]], ids=["empty", "empty-eq"])
def test_mcp_config_empty_is_usage(tmp_path, server, fake, args):
    # An empty value is dropped by every later [ -n ] test: the run would look
    # like an MCP run and load nothing. That is a typo, not "no MCP config".
    r = run(tmp_path, [*args, "hi"], server, fake)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--mcp-config" in r.stderr
    assert not (tmp_path / "record.txt").exists()       # claude never ran


@pytest.mark.parametrize("toolset", ["none,Read", "Read,none"], ids=["leading", "trailing"])
def test_toolset_none_must_stand_alone(tmp_path, server, fake, toolset):
    # 'none' MEANS the empty toolset; in a list it would be silently dropped
    # (or read as a tool literally named 'none'), hiding what the caller asked.
    r = run(tmp_path, ["--toolset", toolset, "hi"], server, fake)
    assert r.returncode == 2, r.stderr
    assert "--toolset: 'none' must stand alone" in r.stderr
    assert not (tmp_path / "record.txt").exists()       # claude never ran


def test_all_tools_with_toolset_none_does_not_claim_every_tool(tmp_path, server, fake):
    # An explicit --toolset overrides --all-tools, so the all-tools warning
    # would describe a run this is not: --toolset none leaves nothing available.
    r = run(tmp_path, ["--all-tools", "--toolset", "none", "hi"], server, fake)
    assert r.returncode == 0, r.stderr
    assert "every built-in tool is available" not in r.stderr


def test_toolset_none_with_web_and_subagents_together(tmp_path, server, fake):
    assert run(tmp_path, ["--toolset", "none", "--web", "--subagents", "hi"],
               server, fake).returncode == 0
    assert flag(record(tmp_path)[0], "--tools") == "WebFetch,Task"


def test_toolset_none_has_no_default_grants(tmp_path, server, fake):
    # --toolset none leaves no built-in tool to grant, so the --allowed-tools grant
    # must be empty: default grants for tools the run cannot have are stray grants.
    # --web/--subagents still append what they were explicitly asked for.
    assert run(tmp_path, ["--toolset", "none", "hi"], server, fake).returncode == 0
    assert flag(record(tmp_path)[0], "--allowed-tools") == ""
    assert run(tmp_path, ["--toolset", "none", "--web", "hi"], server, fake).returncode == 0
    assert flag(record(tmp_path)[0], "--allowed-tools") == "WebFetch"
    assert run(tmp_path, ["--toolset", "none", "--subagents", "hi"], server, fake).returncode == 0
    assert flag(record(tmp_path)[0], "--allowed-tools") == "Task"
    # an explicit -t is still the caller's own list, none or not
    assert run(tmp_path, ["--toolset", "none", "-t", "mcp__x__y", "hi"], server,
               fake).returncode == 0
    assert flag(record(tmp_path)[0], "--allowed-tools") == "mcp__x__y"


# ------------------------------------------------------------- --interactive

def test_interactive_runs_claude_without_print(tmp_path, server, fake):
    parent = {"CLAUDE_EFFORT": "high", "CLAUDE_CODE_USE_BEDROCK": "1",
              "ANTHROPIC_API_KEY": "sk-real-key", "AWS_BEARER_TOKEN_BEDROCK": "aws-token"}
    r = run(tmp_path, ["--interactive"], server, fake, extra=parent)
    assert r.returncode == 0, r.stdout + r.stderr
    argv, env = record(tmp_path)
    assert "-p" not in argv and "--print" not in argv
    assert flag(argv, "--model") == "local-model"
    assert flag(argv, "--effort") == "medium"
    # the same child environment a headless run gets: this server, every tier
    assert env["ANTHROPIC_BASE_URL"] == base_url(server)
    assert env["ANTHROPIC_AUTH_TOKEN"] == "dummy"
    for k in ("ANTHROPIC_MODEL", "ANTHROPIC_SMALL_FAST_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL",
              "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
              "CLAUDE_CODE_SUBAGENT_MODEL"):
        assert env[k] == "local-model", k
    assert env["CLAUDE_CODE_MAX_CONTEXT_TOKENS"] == "262144"
    assert env["CLAUDE_CODE_EFFORT_LEVEL"] == "medium"
    # ...and still without the parent session's credentials or provider routing
    for k in ("ANTHROPIC_API_KEY", "CLAUDE_EFFORT", "CLAUDE_CODE_USE_BEDROCK",
              "AWS_BEARER_TOKEN_BEDROCK"):
        assert k not in env, k
    # the child's own output is the session: nothing parsed or re-emitted it
    assert "fake answer" in r.stdout
    # --effort is passed the same way a headless run passes it
    assert run(tmp_path, ["-e", "xhigh", "--interactive"], server, fake).returncode == 0
    argv, env = record(tmp_path)
    assert flag(argv, "--effort") == "xhigh" and env["CLAUDE_CODE_EFFORT_LEVEL"] == "xhigh"


def test_interactive_passes_no_fence_flags(tmp_path, server, fake):
    # The person at the keyboard answers Claude Code's normal permission prompts,
    # so an interactive claude must be a plain one: no tool list, no permission
    # mode, no JSON output format, no appended system prompt, no --restricted.
    fence = ("--tools", "--allowed-tools", "--restricted", "--permission-mode",
             "--output-format", "--append-system-prompt", "--strict-mcp-config")
    for extra in ({}, {"QWEN_SETTING_SOURCES": "project,local"}):
        r = run(tmp_path, ["--interactive"], server, fake, extra=extra)
        assert r.returncode == 0, r.stdout + r.stderr
        argv, _ = record(tmp_path)
        for f in fence:
            assert f not in argv, f
    # a headless run keeps the whole fence; the modes must not drift together
    assert run(tmp_path, ["-r", "auditor", "hi"], server, fake).returncode == 0
    argv, _ = record(tmp_path)
    for f in ("--tools", "--allowed-tools", "--output-format", "--strict-mcp-config",
              "--append-system-prompt"):
        assert f in argv, f


@pytest.mark.parametrize("args,needle", [
    (["hi"], "prompt"),
    (["--", "hi"], "prompt"),
    (["-f", "task.md"], "-f"),
    (["--prompt-file=task.md"], "--prompt-file"),
    (["--stdin"], "--stdin"),
    (["--until-done", "task.md"], "--until-done"),
    (["--test"], "--test"),
    (["--write"], "--write"),
    (["--all-tools"], "--all-tools"),
    (["--unrestricted"], "--unrestricted"),
    (["--toolset", "Read,Bash"], "--toolset"),
    (["--toolset=Read"], "--toolset"),
    (["-t", "Bash(ls:*)"], "-t"),
    (["--tools", "Bash(ls:*)"], "--tools"),
    (["--tools=Bash(ls:*)"], "--tools"),
    (["--web"], "--web"),
    (["--subagents"], "--subagents"),
    (["--json"], "--json"),
    (["-o", "out.md"], "-o"),
    (["--out=out.md"], "--out"),
    (["-w"], "-w"),
    (["--detach"], "--detach"),
    (["--bg"], "--bg"),
    (["--resume", "abc"], "--resume"),
    (["-r", "coder"], "-r"),
    (["--role=coder"], "--role"),
    (["--role-file", "role.md"], "--role-file"),
    (["-s", "extra text"], "-s"),
    (["--read-only"], "--read-only"),
    (["--strict-mcp"], "--strict-mcp"),
    (["--mcp-config", "x.json"], "--mcp-config"),
    (["--permission-mode", "plan"], "--permission-mode"),
    (["--permission-mode=plan"], "--permission-mode"),
    (["--test-repo", "."], "--test-repo"),
    (["--max-rounds", "3"], "--max-rounds"),
    (["--budget-seconds=60"], "--budget-seconds"),
    (["--allow-dirty"], "--allow-dirty"),
    (["--warn-denials"], "--warn-denials"),
], ids=["prompt", "prompt-after-dash", "f", "prompt-file-eq", "stdin", "until-done", "test",
        "write", "all-tools", "unrestricted", "toolset", "toolset-eq", "t", "tools", "tools-eq",
        "web", "subagents", "json", "o", "out-eq", "w", "detach", "bg", "resume", "r", "role-eq",
        "role-file", "s", "read-only", "strict-mcp", "mcp-config", "permission-mode", "permission-mode-eq",
        "test-repo", "max-rounds", "budget-seconds-eq", "allow-dirty", "warn-denials"])
def test_interactive_refuses_incompatible_flags(tmp_path, server, fake, args, needle):
    # Every one of these shapes a HEADLESS run: a tool fence, a fixed permission
    # mode, a role prompt, one result file, a background job. In an interactive
    # session there is nothing to pass them to, so say so instead of ignoring.
    r = run(tmp_path, ["--interactive", *args], server, fake)
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--interactive" in r.stderr
    assert needle in r.stderr
    assert not (tmp_path / "record.txt").exists()       # claude never ran


def test_interactive_dry_run(tmp_path, fake):
    work = tmp_path / "work"
    work.mkdir()
    r = run(tmp_path, ["--interactive", "--dry-run", "-m", "svc-model", "-e", "xhigh",
                       "-C", posix(work)], fake=fake,
            extra={"QWEN_API_KEY": "sekrit-123", "QWEN_CUSTOM_HEADERS": "X-Token: hdr-456"})
    assert r.returncode == 0, r.stdout + r.stderr
    argv = _dry_argv(r)
    assert argv[1:] == ["--model", "svc-model", "--effort", "xhigh"]      # no -p, nothing else
    assert "-p" not in argv and "--print" not in argv
    for f in ("--tools", "--allowed-tools", "--restricted", "--permission-mode",
              "--output-format", "--append-system-prompt", "--strict-mcp-config"):
        assert f not in argv, f
    # the child environment is shown, with the secret redacted
    assert "# env" in r.stdout
    assert "  ANTHROPIC_BASE_URL=" in r.stdout
    assert "  ANTHROPIC_MODEL=svc-model" in r.stdout
    assert "  CLAUDE_CODE_EFFORT_LEVEL=xhigh" in r.stdout
    assert "  ANTHROPIC_AUTH_TOKEN=<redacted>" in r.stdout
    assert "sekrit-123" not in r.stdout and "hdr-456" not in r.stdout
    assert "# unset for the child:" in r.stdout
    # -C is the directory the session runs in
    printed = [ln for ln in r.stdout.splitlines() if ln.startswith("# cwd: ")][0][len("# cwd: "):]
    assert printed.rstrip("/").endswith("work"), printed
    assert posix(printed).rstrip("/") != posix(tmp_path).rstrip("/")
    assert "# timeout: not applied" in r.stdout
    assert not (tmp_path / "record.txt").exists()       # nothing was run


# ------------------------------------------------------------------ claude replaced mid-run

FAKE_FLAKY = r'''#!/usr/bin/env bash
# claude while an update is replacing it: the first $FAKE_FLAKY_N real calls exit
# $FAKE_FLAKY_RC with no output (what exec failing looks like from outside), then the
# ordinary fake answers. --help is the capability probe and is never counted.
if [ "${1:-}" = --help ]; then exec "$FAKE_REAL" "$@"; fi
n=$(cat "$FAKE_FLAKY_COUNT" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$FAKE_FLAKY_COUNT"
if [ "$n" -le "${FAKE_FLAKY_N:-1}" ]; then
  # FAKE_FLAKY_OUT: a claude that DID run and printed something before exiting 126/127
  [ -n "${FAKE_FLAKY_OUT:-}" ] && printf '%s\n' "$FAKE_FLAKY_OUT"
  echo "flaky: cannot execute" >&2; exit "${FAKE_FLAKY_RC:-126}"
fi
exec "$FAKE_REAL" "$@"
'''


def _flaky(tmp_path, fake, name="fake-flaky"):
    p = tmp_path / name
    p.write_text(FAKE_FLAKY, encoding="utf-8", newline="\n")
    p.chmod(0o755)
    return p


def _flaky_env(tmp_path, fake, n, rc, **more):
    env = {"FAKE_REAL": posix(fake), "FAKE_FLAKY_COUNT": posix(tmp_path / "flaky.n"),
           "FAKE_FLAKY_N": str(n), "FAKE_FLAKY_RC": str(rc), "QWEN_EXEC_RETRY_BACKOFF": "0 0"}
    env.update(more)
    return env


def _flaky_calls(tmp_path):
    return int((tmp_path / "flaky.n").read_text().strip())


@pytest.mark.parametrize("rc", [126, 127])
def test_claude_that_cannot_be_executed_is_retried(tmp_path, server, fake, rc):
    r = run(tmp_path, ["hi"], server, _flaky(tmp_path, fake), extra=_flaky_env(tmp_path, fake, 1, rc))
    assert r.returncode == 0, r.stderr
    assert "fake answer" in r.stdout
    assert r.stderr.count("claude could not be executed (exit %d); retrying in 0s" % rc) == 1
    assert _flaky_calls(tmp_path) == 2


def test_claude_that_never_becomes_executable_is_a_harness_failure(tmp_path, server, fake):
    r = run(tmp_path, ["hi"], server, _flaky(tmp_path, fake), extra=_flaky_env(tmp_path, fake, 3, 126))
    assert r.returncode == 8, r.stderr
    assert r.stderr.count("retrying in 0s") == 2                # two retries, then the verdict
    assert ("HARNESS FAILURE: claude binary could not be executed (exit 126) — it may have been "
            "replaced by an update; rerun (swarm: --resume RUN_DIR)") in r.stderr
    assert "could not parse claude output" not in r.stderr
    assert _flaky_calls(tmp_path) == 3


def test_other_exit_codes_are_not_retried(tmp_path, server, fake):
    # exit 1 with no output is claude's own failure, not a failed exec: asked once
    r = run(tmp_path, ["hi"], server, _flaky(tmp_path, fake), extra=_flaky_env(tmp_path, fake, 1, 1))
    assert r.returncode == 8, r.stderr
    assert "retrying" not in r.stderr and "could not parse claude output (empty)" in r.stderr
    assert _flaky_calls(tmp_path) == 1


@pytest.mark.parametrize("timeout_bin", ["", "none"], ids=["gnu-timeout", "watchdog"])
def test_retry_re_resolves_a_bare_claude_on_path(tmp_path, server, fake, timeout_bin):
    # QWEN_CLAUDE_BIN=claude is looked up on PATH again before the retry, and the
    # result lands on claude's own slot of the argv -- after `timeout -k 10 T` when
    # GNU timeout wraps it: a wrong slot would hand claude timeout's arguments.
    bindir = tmp_path / "bin"
    bindir.mkdir()
    _flaky(bindir, fake, name="claude")
    extra = _flaky_env(tmp_path, fake, 1, 127, QWEN_CLAUDE_BIN="claude",
                       PATH=str(bindir) + os.pathsep + os.environ["PATH"])
    if timeout_bin:
        extra["QWEN_TIMEOUT_BIN"] = timeout_bin
    r = run(tmp_path, ["hi"], server, extra=extra)
    assert r.returncode == 0, r.stderr
    assert r.stderr.count("claude could not be executed (exit 127); retrying in 0s") == 1
    argv, _ = record(tmp_path)
    assert argv[0] == "-p" and flag(argv, "--model") == "local-model"

# ------------------------------------------------------------------ claude missing at startup

FAKE_SLEEP = r'''#!/usr/bin/env bash
# Stands in for the backoff wait: the first call "finishes the update" by putting the
# claude-late shim where the name resolves, then really sleeps (0 seconds in these tests).
# It logs its argument: without GNU timeout (macOS) the built-in watchdog sleeps too,
# so the tests count only the backoff's "sleep 0" lines.
if [ ! -e "$FAKE_LATE_DIR/claude-late" ] && [ -z "${FAKE_NEVER:-}" ]; then
  cp "$FAKE_REAL" "$FAKE_LATE_DIR/claude-late" && chmod 755 "$FAKE_LATE_DIR/claude-late"
fi
echo "x $*" >> "$FAKE_SLEEP_LOG"
exec /bin/sleep "$@"
'''


def _late_claude(tmp_path, fake, never=False):
    # a name no machine has on PATH already (a real claude there would answer first)
    bindir = tmp_path / "late-bin"
    bindir.mkdir()
    sl = bindir / "sleep"
    sl.write_text(FAKE_SLEEP, encoding="utf-8", newline="\n")
    sl.chmod(0o755)
    extra = {"FAKE_REAL": posix(fake), "FAKE_LATE_DIR": posix(bindir),
             "FAKE_SLEEP_LOG": posix(tmp_path / "sleeps.log"), "QWEN_CLAUDE_BIN": "claude-late",
             "QWEN_EXEC_RETRY_BACKOFF": "0 0",
             "PATH": str(bindir) + os.pathsep + os.environ["PATH"]}
    if never:
        extra["FAKE_NEVER"] = "1"
    return extra


def test_claude_absent_at_startup_is_waited_for(tmp_path, server, fake):
    # an auto-update removes and recreates claude: absent at the first check, back after
    # the first backoff (the fake sleep puts it there, so no real timing is involved)
    r = run(tmp_path, ["hi"], server, extra=_late_claude(tmp_path, fake))
    assert r.returncode == 0, r.stderr
    assert "fake answer" in r.stdout
    assert r.stderr.count("claude not found: claude-late; retrying in 0s") == 1
    assert (tmp_path / "sleeps.log").read_text().splitlines().count("x 0") == 1   # one wait


def test_preflight_only_does_not_wait_for_a_missing_claude(tmp_path, server, fake):
    # install.sh and qwen-sweep call --preflight-only to ask "is this usable":
    # a person without claude gets the exit-8 verdict now, not after the real
    # 10s + 30s auto-update backoff (QWEN_EXEC_RETRY_BACKOFF left at its default).
    extra = _late_claude(tmp_path, fake, never=True)
    del extra["QWEN_EXEC_RETRY_BACKOFF"]                  # the default: 10 30
    start = time.monotonic()
    r = run(tmp_path, ["--preflight-only"], server, extra=extra)
    assert r.returncode == 8, r.stderr
    assert "retrying" not in r.stderr
    assert "claude binary not found: claude-late (set QWEN_CLAUDE_BIN)" in r.stderr
    assert time.monotonic() - start < 5                   # no backoff was slept


def test_claude_absent_at_startup_and_after_every_retry_is_exit_8(tmp_path, server, fake):
    r = run(tmp_path, ["hi"], server, extra=_late_claude(tmp_path, fake, never=True))
    assert r.returncode == 8, r.stderr
    assert r.stderr.count("retrying in 0s") == 2
    assert "claude binary not found: claude-late (set QWEN_CLAUDE_BIN)" in r.stderr
    assert (tmp_path / "sleeps.log").read_text().splitlines().count("x 0") == 2

# ------------------------------------------------------------------ --test-no-cmd

def test_test_no_cmd_keeps_the_fence_without_qwen_test(tmp_path, fake):
    # --until-done's rounds when the checklist has no `test` check: --test's fence
    # (--restricted, dontAsk) with no test command and no Bash
    r = run(tmp_path, ["--dry-run", "--test-no-cmd", "-r", "coder", "hi"], fake=fake)
    assert r.returncode == 0, r.stderr
    argv = _dry_argv(r)
    assert "--restricted" in argv and flag(argv, "--permission-mode") == "dontAsk"
    assert "Bash" not in flag(argv, "--tools").split(",")
    grants = flag(argv, "--allowed-tools").split(",")
    assert not [g for g in grants if g.startswith("Bash")]
    assert "Edit" in grants and "Write" in grants and "MultiEdit" in grants
    assert "QWEN_TEST_CMD=" not in r.stdout and "QWEN_TEST_WORKTREE=" not in r.stdout


def test_test_no_cmd_read_only_run_has_no_bash_warning(tmp_path, fake):
    r = run(tmp_path, ["--dry-run", "--test-no-cmd", "hi"], fake=fake)
    assert r.returncode == 0, r.stderr
    argv = _dry_argv(r)
    assert "--restricted" in argv and flag(argv, "--permission-mode") == "dontAsk"
    assert "Bash" not in flag(argv, "--tools").split(",")
    assert "gains Bash" not in r.stderr                  # it gains nothing


def test_test_no_cmd_says_there_is_no_shell(tmp_path, server):
    # the qwen-test fence note would promise a command the run does not have; under
    # --test-no-cmd the coder role drops its own qwen-test bullet too, so nothing the
    # model reads -- role text or note -- names a command this run does not have
    repo = _git_repo(tmp_path / "repo")
    p = _sys_prompt(tmp_path, server, ["--test-no-cmd", "-r", "coder", "-C", posix(repo), "hi"])
    assert "Your only shell command" not in p
    assert "This run has no shell and no test command" in p
    assert 0 <= p.index("CODER") < p.index("This run has no shell")
    assert "qwen-test" not in p


def test_coder_role_text_unchanged_with_a_test_command(tmp_path, server):
    # the qwen-test bullet is dropped only for --test-no-cmd: a plain --test coder
    # keeps the role text byte for byte, fence note included
    repo = _git_repo(tmp_path / "repo")
    p = _sys_prompt(tmp_path, server, ["--test", "-r", "coder", "-C", posix(repo), "hi"])
    assert "Run tests with `qwen-test" in p
    assert ("- Run tests with `qwen-test [SELECTOR]` (a test id/path or -k EXPR). It is the\n"
            "  only shell command you have. Read its first line: TEST <id> PASSED|FAILED|...\n") in p


def test_test_no_cmd_run_makes_no_worktree(tmp_path, server, fake):
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--test-no-cmd", "-r", "coder", "-C", posix(repo), "hi"], server, fake,
            extra={"QWEN_TEST_WORKTREES": posix(tmp_path / "wts")})
    assert r.returncode == 0, r.stderr
    argv, env = record(tmp_path)
    assert "--restricted" in argv and flag(argv, "--permission-mode") == "dontAsk"
    assert "QWEN_TEST_CMD" not in env and "QWEN_TEST_WORKTREE" not in env
    assert not (tmp_path / "wts").exists()               # --test makes its worktree root here


@pytest.mark.parametrize("args,needle", [
    (["--all-tools"], "--all-tools"),
    (["--toolset", "Read"], "--toolset"),
    (["-t", "Bash(*)"], "--tools"),
    (["--permission-mode", "plan"], "--permission-mode"),
    (["--read-only"], "--read-only"),
], ids=["all-tools", "toolset", "tools", "permission-mode", "read-only"])
def test_test_no_cmd_keeps_the_test_refusals(tmp_path, fake, args, needle):
    r = run(tmp_path, ["--dry-run", "--test-no-cmd", *args, "hi"], fake=fake)
    assert r.returncode == 2, r.stdout + r.stderr
    assert needle in r.stderr


def test_test_no_cmd_is_listed_as_internal_and_refused_interactively(tmp_path, fake):
    h = run(tmp_path, ["--help"])
    assert re.search(r"^\s+--test-no-cmd\s+Internal: used by --until-done", h.stdout, re.M)
    r = run(tmp_path, ["--interactive", "--dry-run", "--test-no-cmd"], fake=fake)
    assert r.returncode == 2 and "--test-no-cmd" in r.stderr


def test_until_done_with_cmd_checks_only_needs_no_test_cmd(tmp_path, server):
    # Issue #1 item 4: a checklist of `cmd` checks runs with QWEN_TEST_CMD unset; every
    # round keeps the fence and gets no shell and no worktree
    fake2 = tmp_path / "fake2"
    fake2.write_text(FAKE_SCRIPTED, encoding="utf-8", newline="\n"); fake2.chmod(0o755)
    repo = _git_repo(tmp_path / "repo")
    (repo / "value.txt").write_text("bad")
    (repo / "check.py").write_text("import sys\nsys.exit(0 if open('value.txt').read()=='good' else 1)\n")
    subprocess.run(["git", "-C", str(repo), "add", "-A"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-qm", "v"], check=True, capture_output=True)
    py = posix(shutil.which("python3") or shutil.which("python"))
    task = tmp_path / "task.md"
    task.write_text("- [ ] value good -- check: cmd %s check.py\n" % py)
    r = run(tmp_path, ["--until-done", posix(task), "-C", posix(repo), "--no-deviation-audit"], server, fake2,
            extra={"QWEN_AGENT_STATE": posix(tmp_path / "state"),
                   "QWEN_TEST_WORKTREES": posix(tmp_path / "wts"),
                   "QWEN_SUPERVISOR_BACKOFF": "0"}, timeout=180)
    assert r.returncode == 0, r.stdout + r.stderr
    first = [ln[4:] for ln in (tmp_path / "record.txt").read_text().split("---\n")[0].splitlines()
             if ln.startswith("ARG:")]
    assert "--restricted" in first and flag(first, "--permission-mode") == "dontAsk"
    assert "Bash" not in flag(first, "--tools").split(",")


def test_empty_backoff_means_no_retry(tmp_path, server, fake):
    # set but empty is "no retries" (${VAR-...}), not "use the default"
    r = run(tmp_path, ["hi"], server, _flaky(tmp_path, fake),
            extra=_flaky_env(tmp_path, fake, 1, 126, QWEN_EXEC_RETRY_BACKOFF=""))
    assert r.returncode == 8, r.stderr
    assert "retrying" not in r.stderr
    assert "HARNESS FAILURE: claude binary could not be executed (exit 126)" in r.stderr
    assert _flaky_calls(tmp_path) == 1


def test_empty_backoff_does_not_wait_for_a_missing_claude(tmp_path, server):
    r = run(tmp_path, ["hi"], server, extra={"QWEN_CLAUDE_BIN": "no-such-claude-xyz",
                                             "QWEN_EXEC_RETRY_BACKOFF": ""})
    assert r.returncode == 8 and "retrying" not in r.stderr
    assert "claude binary not found: no-such-claude-xyz" in r.stderr


def test_exit_127_after_output_is_not_retried(tmp_path, server, fake):
    # output means claude ran: re-running it could repeat what it did, so no retry
    r = run(tmp_path, ["hi"], server, _flaky(tmp_path, fake),
            extra=_flaky_env(tmp_path, fake, 1, 127, FAKE_FLAKY_OUT="partial output"))
    assert "retrying" not in r.stderr
    assert _flaky_calls(tmp_path) == 1


def test_coder_role_has_scratch_and_visible_reply_rules(tmp_path, server):
    p = _sys_prompt(tmp_path, server, ["-r", "coder", "hi"])
    flat = " ".join(p.split())
    assert ("- Create no scratch, probe or test files you do not intend to keep (no tests/test_zz_*, "
            "no hidden scratch directories). Delete any you made before you stop.") in flat
    assert "the ADVICE RESPONSE block IF advice arrived this turn;" in flat
    assert "Never end a turn with thinking only." in flat
    assert "Finish with a terse list of the files you changed." not in flat
