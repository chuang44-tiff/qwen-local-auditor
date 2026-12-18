"""--confined: the launcher mode for a build-team child agent, and the env pins a
config file cannot override.

End to end and offline, on the tests/test_cli.py harness: the fake `claude` records the
argv it got and the environment it was started with, the fake /v1/models answers the
preflight. Runs are shallow (QWEN_DEPTH=shallow) unless a test names a depth: default
depth implies Task and QWEN_WEB=1 implies WebFetch, and both are appended to the grant
list AFTER the --confined setup has validated it -- what the wideners test and the last
gate are for.

QWEN_TEST_CMD is set in a CONFIG file, never in the environment, wherever a test
asserts on what the child was given: the launcher inherits the environment it is
started with, so only a name the config knows can tell "the launcher put it there"
apart from "it was already there".
"""
import http.server
import os
import pathlib
import shutil
import subprocess
import threading

import pytest

from test_cli import (BASH, FAKE_CLAUDE, _Models, _git_repo, flag, posix, record,
                      rule_path, run, same_path)

ROOT = pathlib.Path(__file__).resolve().parents[1]
QWEN_TEST_SH = ROOT / "skill" / "local-auditor" / "qwen-test.sh"


@pytest.fixture
def server():
    """The fake /v1/models server serving exactly one model (test_cli.py's)."""
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Models)
    httpd.models = [{"id": "local-model", "object": "model", "max_model_len": 262144}]
    httpd.payload = None
    httpd.key = None
    threading.Thread(target=lambda: httpd.serve_forever(poll_interval=0.02),
                     daemon=True).start()
    yield httpd
    httpd.shutdown()
    httpd.server_close()


@pytest.fixture
def fake(tmp_path):
    """The fake `claude`: records its argv and its environment to $FAKE_RECORD."""
    p = tmp_path / "fake-claude"
    p.write_text(FAKE_CLAUDE, encoding="utf-8", newline="\n")
    p.chmod(0o755)
    return p


# The widest toolset a confined run may be handed: the read tools plus Bash, which the
# grant list then narrows to qwen-test. --toolset itself is the parent's choice and is
# not validated; the pins test adds Edit, because a config-named plan model is dropped
# ("read-only run") from a run that could not write and must not be dropped there.
TOOLSET = "Read,Glob,Grep,Bash"
WRITING_TOOLSET = "Read,Glob,Grep,Bash,Edit"


def env_for(**kw):
    """The launcher environment every confined run wants: shallow depth (see the
    module docstring). Nothing QWEN_TEST_* -- those belong to the config file."""
    e = {"QWEN_DEPTH": "shallow"}
    e.update(kw)
    return e


def _test_cfg(tmp_path, cmd):
    """A config file naming one test command: the value the child must be given."""
    cfg = tmp_path / "config"
    cfg.write_text("QWEN_TEST_CMD='%s'\n" % cmd, encoding="utf-8", newline="\n")
    return cfg


def confined_argv(repo, grants, toolset=TOOLSET):
    return ["--confined", "-C", posix(repo), "--toolset", toolset, "-t", grants, "hi"]


# ------------------------------------------------------------------ the fence

def test_confined_passes_restricted_and_grants(tmp_path, server, fake):
    repo = _git_repo(tmp_path / "repo")
    grants = "Read,Glob,Grep,Edit(%s/**),Bash(qwen-test:*)" % rule_path(repo)
    r = run(tmp_path, confined_argv(repo, grants), server, fake, extra=env_for())
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    # the fence never depends on the user's or the repo's Claude settings
    assert "--restricted" in argv
    assert flag(argv, "--permission-mode") == "dontAsk"
    # what was typed is what claude is handed: no default grant list rides along
    assert flag(argv, "--allowed-tools") == grants
    assert flag(argv, "--tools") == TOOLSET


def test_confined_requires_toolset(tmp_path, server, fake):
    r = run(tmp_path, ["--confined", "-t", "Read,Glob,Grep", "hi"], server, fake,
            extra=env_for())
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--confined needs --toolset" in r.stderr
    assert not (tmp_path / "record.txt").exists()          # claude never ran


@pytest.mark.parametrize("entry", [
    "Edit",             # Edit anywhere, not Edit inside one path
    "Write",            # not a rule at all
    "MultiEdit",
    "Bash",             # a whole shell
    "Bash(ls:*)",       # a second shell command beside qwen-test
    "Edit(src/**)",     # a relative rule: // is what names an absolute one
])
def test_confined_refuses_grant(tmp_path, server, fake, entry):
    repo = _git_repo(tmp_path / "repo")
    grants = "Read,Glob,Grep,%s" % entry
    r = run(tmp_path, confined_argv(repo, grants), server, fake, extra=env_for())
    assert r.returncode == 2, r.stdout + r.stderr
    assert entry in r.stderr                                 # the message names it
    assert not (tmp_path / "record.txt").exists()


def test_confined_refuses_the_grants_it_was_not_given(tmp_path, server, fake):
    # No -t at all: the run would go out with the launcher's DEFAULT grant list --
    # a read-only Bash, which is not confined -- so the same check applies to it.
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--confined", "-C", posix(repo), "--toolset", TOOLSET, "hi"],
            server, fake, extra=env_for())
    assert r.returncode == 2, r.stdout + r.stderr
    assert "Bash(ls:*)" in r.stderr
    assert not (tmp_path / "record.txt").exists()


@pytest.mark.parametrize("entry", [" Glob", "Edit(//)", "Edit(//tmp", "edit(//tmp/**)"])
def test_confined_refuses_a_grant_that_is_only_almost_right(tmp_path, server, fake, entry):
    # Taken exactly as typed: no trimming (the first is "Glob" with a space before it),
    # an empty rule path, a rule that never closes, and a tool name that is not
    # spelled like a tool.
    repo = _git_repo(tmp_path / "repo")
    grants = "Read,%s" % entry
    r = run(tmp_path, confined_argv(repo, grants), server, fake, extra=env_for())
    assert r.returncode == 2, r.stdout + r.stderr
    assert entry in r.stderr
    assert not (tmp_path / "record.txt").exists()


@pytest.mark.parametrize("given", ["", "   "], ids=["empty", "blank"])
def test_confined_refuses_a_blank_toolset(tmp_path, server, fake, given):
    # A typed-but-empty --toolset emits no --tools at all, which leaves claude's whole
    # default built-in set in play with only the grants fenced: "requires --toolset"
    # has to mean a toolset, not the flag's presence. ('none' is the restricted one.)
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--confined", "-C", posix(repo), "--toolset", given,
                       "-t", "Read", "hi"], server, fake, extra=env_for())
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--confined needs --toolset" in r.stderr
    assert not (tmp_path / "record.txt").exists()


def test_confined_refuses_the_probe_full_shell_grant(tmp_path, server, fake):
    # A typed --probe rewrites the grant list to a whole shell after the --confined
    # setup has run. The rule that --probe owns the toolset refuses the combination
    # first, so the gate never has to; the gate's own refusal of a late 'Bash' is
    # covered by the --browser case below.
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--confined", "--probe", "-C", posix(repo), "--toolset", TOOLSET,
                       "-t", "Read", "hi"], server, fake, extra=env_for())
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--probe" in r.stderr
    assert not (tmp_path / "record.txt").exists()


def test_confined_refused_with_until_done(tmp_path, server, fake):
    # Every --until-done round runs --test, which owns the tool policy: that loop
    # refuses -t/--toolset, so a confined loop can only be a mistake -- and it must
    # never reach a round that runs unconfined.
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--confined", "--until-done", "task.md", "-C", posix(repo),
                       "--toolset", TOOLSET, "-t", "Read"], server, fake, extra=env_for())
    assert r.returncode == 2, r.stdout + r.stderr
    assert "until-done" in r.stderr
    assert not (tmp_path / "record.txt").exists()


def test_confined_stays_dont_ask_when_the_run_can_write(tmp_path, server, fake):
    # --write would put the run in acceptEdits, which auto-accepts edits the fence never
    # granted. The confined branch of the permission-mode chain has to come first.
    repo = _git_repo(tmp_path / "repo")
    grants = "Read,Glob,Grep,Edit(%s/**)" % rule_path(repo)
    args = ["--confined", "--write", "-C", posix(repo), "--toolset", WRITING_TOOLSET,
            "-t", grants, "hi"]
    r = run(tmp_path, args, server, fake, extra=env_for())
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert flag(argv, "--permission-mode") == "dontAsk"
    assert "--restricted" in argv


def test_confined_refused_with_desktop(tmp_path, server, fake):
    # --desktop appends Bash to the toolset and its own one-command grant; it refuses
    # any run that brought its own --toolset, which --confined always has.
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--confined", "--desktop", "gedit", "-C", posix(repo),
                       "--toolset", TOOLSET, "-t", "Read", "hi"], server, fake,
            extra=env_for())
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--desktop" in r.stderr
    assert not (tmp_path / "record.txt").exists()


def test_confined_requires_a_typed_toolset(tmp_path, server, fake):
    # --read-only sets TOOLSET_EXPLICIT too (it is the explicit form of the DEFAULT
    # toolset), but the parent's decision has to be the parent's own --toolset.
    r = run(tmp_path, ["--confined", "--read-only", "-t", "Read", "hi"], server, fake,
            extra=env_for())
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--confined needs --toolset" in r.stderr
    assert not (tmp_path / "record.txt").exists()


@pytest.mark.parametrize("extra_env", [{}, {"QWEN_WEB": "1", "QWEN_SUBAGENTS": "1"}],
                         ids=["depth-only", "config-too"])
def test_confined_grants_survive_the_wideners_above_the_argv(tmp_path, server, fake, extra_env):
    # The list claude is handed is the list that was checked. --web / QWEN_WEB=1 append
    # WebFetch and --subagents / default depth append Task, both AFTER the --confined
    # setup validates the grants: neither may reach claude, and the run must go on
    # rather than die -- an implied switch is never the reason a run fails.
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--confined", "-C", posix(repo), "--toolset", TOOLSET,
                       "-t", "Read", "hi"], server, fake,
            extra=dict(env_for(QWEN_DEPTH="deep"), **extra_env))
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert flag(argv, "--allowed-tools") == "Read"
    assert "Task" not in flag(argv, "--tools").split(",")
    assert "WebFetch" not in flag(argv, "--tools").split(",")
    assert "--restricted" in argv


@pytest.mark.parametrize("wider", ["--subagents", "--web"])
def test_confined_drops_a_typed_widener_loudly(tmp_path, server, fake, wider):
    # A confined run is never widened -- and never quietly: the switch the caller typed
    # is named on stderr, and the grant list stays the one that was validated.
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--confined", wider, "-C", posix(repo), "--toolset", TOOLSET,
                       "-t", "Read", "hi"], server, fake, extra=env_for())
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert flag(argv, "--allowed-tools") == "Read"
    assert "--confined drops %s" % wider in r.stderr


def test_confined_keeps_the_messaging_tool_the_launcher_wires_in(tmp_path, server, fake):
    # A build-team child answers its parent through the launcher's OWN qla_msg MCP
    # server, whose tools join the one grant list after the --confined setup ran. The
    # last gate refuses every other late arrival -- it cannot refuse this one, or the
    # confined child would be a child nobody can talk to. Typing the same tool as a
    # grant stays refused: it is the caller's list that is whitelisted, not the name.
    repo = _git_repo(tmp_path / "repo")
    inbox = tmp_path / "run.inbox"
    r = run(tmp_path, confined_argv(repo, "Read"), server, fake,
            extra=env_for(QWEN_INBOX=posix(inbox), QWEN_MSG_TOOLS="reply"))
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert "mcp__qla_msg__reply" in flag(argv, "--allowed-tools").split(",")
    assert "--mcp-config" in argv
    r2 = run(tmp_path, confined_argv(repo, "Read,mcp__qla_msg__reply"), server, fake,
             extra=env_for())
    assert r2.returncode == 2, r2.stdout + r2.stderr
    assert "mcp__qla_msg__reply" in r2.stderr


@pytest.mark.skipif(os.name == "nt",
                    reason="Git Bash splits a 19 KB grant list into single "
                           "characters (\"grant 'R' is not allowed\")")
def test_confined_accepts_a_huge_grant_list(tmp_path, server, fake):
    # 3000 entries, and one rule with a 4 KB path: the split loop must terminate, keep
    # the order, and hand claude the string unchanged -- nothing truncates or rewrites.
    grants = ",".join(["Read"] * 3000) + ",Edit(//%s/**),Glob" % ("a" * 4096)
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, confined_argv(repo, grants), server, fake, extra=env_for())
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert flag(argv, "--allowed-tools") == grants


@pytest.mark.skipif(os.name == "nt",
                    reason="Windows cannot decode the byte b'\\xff' into argv")
def test_confined_refuses_a_grant_that_is_not_text(tmp_path, server, fake):
    # Bytes that are not a tool name: refused by the same rule, and the run must die on
    # the grant rather than on an encoding error somewhere downstream.
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, confined_argv(repo, os.fsdecode(b"Read,\xff\xfe")), server, fake,
            extra=env_for())
    assert r.returncode == 2, r.stdout + r.stderr
    assert "is not allowed" in r.stderr
    assert not (tmp_path / "record.txt").exists()


def test_confined_refuses_a_grant_appended_later(tmp_path, server, fake):
    # The last gate is not decoration: --browser joins the Playwright tools to the ONE
    # --allowed-tools list after the --confined setup has run, and a confined child has
    # the grants it was given -- nothing else, named or not.
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, ["--confined", "--browser", "-C", posix(repo), "--toolset", TOOLSET,
                       "-t", "Read", "hi"], server, fake, extra=env_for())
    assert r.returncode == 2, r.stdout + r.stderr
    assert "mcp__playwright" in r.stderr
    assert not (tmp_path / "record.txt").exists()


@pytest.mark.parametrize("other", ["--test", "--test-no-cmd", "-w", "--all-tools",
                                   "--unrestricted"])
def test_confined_refuses_combination(tmp_path, server, fake, other):
    repo = _git_repo(tmp_path / "repo")
    args = ["--confined", other, "-C", posix(repo), "--toolset", TOOLSET,
            "-t", "Read,Bash(qwen-test:*)", "hi"]
    r = run(tmp_path, args, server, fake, extra=env_for())
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--confined" in r.stderr
    assert not (tmp_path / "record.txt").exists()            # claude never ran


# ------------------------------------------------------- qwen-test, in place

def test_confined_accepts_an_empty_grant_list(tmp_path, server, fake):
    # -t given and empty: nothing is granted, which is confined by construction (the
    # loop sees no entry) -- what must NOT happen is the default grant list sliding in.
    repo = _git_repo(tmp_path / "repo")
    r = run(tmp_path, confined_argv(repo, ""), server, fake, extra=env_for())
    assert r.returncode == 0, r.stderr
    argv, _ = record(tmp_path)
    assert flag(argv, "--allowed-tools") == ""
    assert "Bash(ls:*)" not in " ".join(argv)


def test_confined_in_place_copies_a_path_with_spaces(tmp_path, server, fake):
    # A -C directory with spaces in it: the value is one argv element and one env
    # assignment all the way down, and it must still come out realpath'd (never split,
    # never glob-expanded, not by the launcher and not by the child's env).
    parent = tmp_path / "a dir with spaces"
    parent.mkdir()
    repo = _git_repo(parent / "the repo")
    cfg = _test_cfg(tmp_path, "python3 -c \"pass\"")
    r = run(tmp_path, confined_argv(repo, "Read,Bash(qwen-test:*)"), server, fake,
            extra=env_for(QWEN_CONFIG=posix(cfg)))
    assert r.returncode == 0, r.stderr
    _, env = record(tmp_path)
    want = same_path(os.path.realpath(str(repo)))
    assert same_path(env["QWEN_TEST_SOURCE"]) == want
    assert same_path(env["QWEN_TEST_WORKTREE"]) == want


@pytest.mark.skipif(os.name != "posix", reason="non-ASCII argv under Git Bash")
def test_confined_in_place_copies_a_nonascii_path(tmp_path, server, fake):
    # The same, with bytes in the name that no shell quoting can hide.
    parent = tmp_path / "a dir"
    parent.mkdir()
    repo = _git_repo(parent / "répo ✓")
    cfg = _test_cfg(tmp_path, "python3 -c \"pass\"")
    r = run(tmp_path, confined_argv(repo, "Read,Bash(qwen-test:*)"), server, fake,
            extra=env_for(QWEN_CONFIG=posix(cfg)))
    assert r.returncode == 0, r.stderr
    _, env = record(tmp_path)
    want = same_path(os.path.realpath(str(repo)))
    assert same_path(env["QWEN_TEST_SOURCE"]) == want
    assert same_path(env["QWEN_TEST_WORKTREE"]) == want


def test_confined_qwen_test_in_place(tmp_path, server, fake):
    repo = _git_repo(tmp_path / "repo")
    cfg = _test_cfg(tmp_path, "python3 -c \"pass\"")
    wts = tmp_path / "wts"
    args = confined_argv(repo, "Read,Bash(qwen-test:*)")
    r = run(tmp_path, args, server, fake,
            extra=env_for(QWEN_CONFIG=posix(cfg), QWEN_TEST_WORKTREES=posix(wts)))
    assert r.returncode == 0, r.stderr
    argv, env = record(tmp_path)
    src = os.path.realpath(str(repo))
    # one and the same tree, the -C directory: the child tests what it edited
    assert same_path(env["QWEN_TEST_SOURCE"]) == same_path(src)
    assert same_path(env["QWEN_TEST_WORKTREE"]) == same_path(src)
    assert env["QWEN_TEST_CMD"] == "python3 -c \"pass\""     # the config's, by the launcher
    # --test's fence note, word for word
    assert "Your only shell command is `qwen-test [SELECTOR]`" in \
        flag(argv, "--append-system-prompt")
    # and --test's own Bash timeouts (the fake records the QWEN_TEST_* names only,
    # so the timeouts are read off the --dry-run listing of the child env)
    d = run(tmp_path, ["--dry-run", *args], fake=fake,
            extra=env_for(QWEN_CONFIG=posix(cfg), QWEN_TEST_TIMEOUT="120"))
    assert d.returncode == 0, d.stderr
    assert "BASH_DEFAULT_TIMEOUT_MS=180000" in d.stdout      # (120 + 60) * 1000
    assert "BASH_MAX_TIMEOUT_MS=180000" in d.stdout
    # no worktree was ever made under the worktree root ...
    assert not wts.exists() or not list(wts.glob("wt-*"))
    # ... because no --prepare was asked for. Proof: --prepare makes its root first,
    # so a root that is a plain FILE kills any run that prepares and leaves this one
    # alone -- and the same run under --test, same root, does die there.
    blocked = tmp_path / "blocked"
    blocked.write_text("untouched\n", encoding="utf-8")
    r2 = run(tmp_path, args, server, fake,
             extra=env_for(QWEN_CONFIG=posix(cfg), QWEN_TEST_WORKTREES=posix(blocked)))
    assert r2.returncode == 0, r2.stderr
    assert blocked.read_text(encoding="utf-8") == "untouched\n"
    r3 = run(tmp_path, ["--test", "-C", posix(repo), "hi"], server, fake,
             extra=env_for(QWEN_CONFIG=posix(cfg), QWEN_TEST_WORKTREES=posix(blocked)))
    assert r3.returncode == 2, r3.stdout + r3.stderr
    assert "--test" in r3.stderr


def test_confined_in_place_resolves_a_relative_cd(tmp_path, server, fake):
    # -C as the caller typed it is not what the child is given: the name has to be
    # one absolute directory, or qwen-test could not find the tree it stands in.
    parent = tmp_path / "here"
    parent.mkdir()
    repo = _git_repo(parent / "repo")
    cfg = _test_cfg(tmp_path, "python3 -c \"pass\"")
    r = run(tmp_path, ["--confined", "-C", "repo", "--toolset", TOOLSET,
                       "-t", "Read,Bash(qwen-test:*)", "hi"], server, fake,
            extra=env_for(QWEN_CONFIG=posix(cfg)), cwd=parent)
    assert r.returncode == 0, r.stderr
    _, env = record(tmp_path)
    want = same_path(os.path.realpath(str(repo)))
    assert same_path(env["QWEN_TEST_SOURCE"]) == want
    assert same_path(env["QWEN_TEST_WORKTREE"]) == want
    assert os.path.isabs(env["QWEN_TEST_SOURCE"])


@pytest.mark.skipif(os.name != "posix", reason="needs symlink(2)")
def test_confined_in_place_resolves_a_symlinked_cd(tmp_path, server, fake):
    # A symlinked -C names the tree it points at: the permission rules the parent
    # wrote and the tree qwen-test runs in must be the one and the same path.
    repo = _git_repo(tmp_path / "real")
    link = tmp_path / "link"
    link.symlink_to(repo, target_is_directory=True)
    cfg = _test_cfg(tmp_path, "python3 -c \"pass\"")
    r = run(tmp_path, confined_argv(link, "Read,Bash(qwen-test:*)"), server, fake,
            extra=env_for(QWEN_CONFIG=posix(cfg)))
    assert r.returncode == 0, r.stderr
    _, env = record(tmp_path)
    want = same_path(os.path.realpath(str(repo)))
    assert same_path(env["QWEN_TEST_SOURCE"]) == want
    assert same_path(env["QWEN_TEST_WORKTREE"]) == want
    assert same_path(env["QWEN_TEST_SOURCE"]) != same_path(posix(link))


def test_confined_runs_where_there_is_no_git_repo(tmp_path, server, fake):
    # --test needs a repository to carve a worktree out of; a confined run tests where
    # it stands, so the directory it is handed does not have to be one, and the launcher
    # must not go near git to set it up. (qwen-test itself still refuses to run tests
    # outside a repository -- that is testrun's check, not this launcher's.)
    plain = tmp_path / "plain"
    plain.mkdir()
    cfg = _test_cfg(tmp_path, "python3 -c \"pass\"")
    r = run(tmp_path, confined_argv(plain, "Read,Bash(qwen-test:*)"), server, fake,
            extra=env_for(QWEN_CONFIG=posix(cfg)))
    assert r.returncode == 0, r.stderr
    _, env = record(tmp_path)
    assert same_path(env["QWEN_TEST_SOURCE"]) == same_path(os.path.realpath(str(plain)))
    assert same_path(env["QWEN_TEST_WORKTREE"]) == same_path(env["QWEN_TEST_SOURCE"])


def test_confined_without_bash_sets_no_test_env(tmp_path, server, fake):
    # The test command lives in the config file, which the launcher does read: what
    # the child gets is the launcher's doing, and a run never granted the command is
    # given none of it.
    cfg = _test_cfg(tmp_path, "python3 -c \"pass\"")
    repo = _git_repo(tmp_path / "repo")
    args = confined_argv(repo, "Read,Glob,Grep", toolset="Read,Glob,Grep")
    extra = env_for(QWEN_CONFIG=posix(cfg))
    r = run(tmp_path, args, server, fake, extra=extra)
    assert r.returncode == 0, r.stderr
    argv, env = record(tmp_path)
    assert not [k for k in env if k.startswith("QWEN_TEST_")]
    assert "Your only shell command" not in (flag(argv, "--append-system-prompt") or "")
    # the Bash timeouts go with them: --dry-run prints the whole child env
    d = run(tmp_path, ["--dry-run", *args], fake=fake, extra=extra)
    assert d.returncode == 0, d.stderr
    assert "BASH_DEFAULT_TIMEOUT_MS" not in d.stdout
    assert "BASH_MAX_TIMEOUT_MS" not in d.stdout
    assert "QWEN_TEST_CMD" not in d.stdout


# ------------------------------------------------------------------ the pins

def test_confined_pins_beat_config(tmp_path, server, fake):
    repo = _git_repo(tmp_path / "repo")
    cfg = tmp_path / "config"
    cfg.write_text("QWEN_SUBAGENTS=1\nQWEN_WEB=1\nQWEN_TEST_CMD=other\n"
                   "QWEN_ADVISOR=sonnet\nQWEN_PLAN=sonnet\n", encoding="utf-8", newline="\n")
    grants = "Read,Glob,Grep,Bash(qwen-test:*)"
    args = confined_argv(repo, grants, toolset=WRITING_TOOLSET)
    plain = args[1:]                              # the same run without the mode

    # Control 1: --confined and NO pin, same config. Every line of that config is live,
    # and one of them (the advisor's ask tool, appended to the one grant list by the
    # qla_advisor MCP wiring) is a grant the parent never validated -- so the run is
    # refused at the last gate rather than handed to claude widened.
    c = run(tmp_path, args, server, fake, extra=env_for(QWEN_CONFIG=posix(cfg)))
    assert c.returncode == 2, c.stdout + c.stderr
    assert "mcp__qla_advisor__ask" in c.stderr
    assert not (tmp_path / "record.txt").exists()

    # Control 2: the same config, --confined dropped. All four lines reach claude -- so
    # what the pinned run asserts below is about the pins, not about the config.
    p = run(tmp_path, plain, server, fake, extra=env_for(QWEN_CONFIG=posix(cfg)))
    assert p.returncode == 0, p.stderr
    pargv, _ = record(tmp_path)
    assert "Task" in flag(pargv, "--tools").split(",")
    assert "WebFetch" in flag(pargv, "--allowed-tools").split(",")
    assert "--mcp-config" in pargv                   # the advisor's MCP server
    assert "--settings" in pargv                     # the plan hook's settings file

    r = run(tmp_path, args, server, fake,
            extra=env_for(QWEN_CONFIG=posix(cfg), QA_TEAM_CHILD="1",
                          QA_PIN_TEST_CMD="python3 check.py"))
    assert r.returncode == 0, r.stderr
    argv, env = record(tmp_path)
    for name in ("--tools", "--allowed-tools"):
        listed = flag(argv, name).split(",")
        assert "Task" not in listed, name
        assert "WebFetch" not in listed, name
    assert env["QWEN_TEST_CMD"] == "python3 check.py"      # QA_PIN_TEST_CMD won
    assert "--mcp-config" not in argv                      # no advisor call
    assert "--settings" not in argv                        # no plan hook
    assert "sonnet" not in argv                            # and not by another name
    assert "--restricted" in argv                          # the mode itself is intact


def test_confined_pin_survives_a_config_that_denies_it(tmp_path, server, fake):
    # A config file is shell: the one that clears the pin names must not un-pin the
    # child. The environment is read before the file is eval'd, and the values are
    # applied after it, so naming them there does nothing.
    repo = _git_repo(tmp_path / "repo")
    cfg = tmp_path / "config"
    cfg.write_text("QA_TEAM_CHILD=0\nQA_PIN_TEST_CMD=\nQWEN_SUBAGENTS=1\nQWEN_WEB=1\n"
                   "QWEN_TEST_CMD=other\nQWEN_ADVISOR=sonnet\nQWEN_PLAN=sonnet\n",
                   encoding="utf-8", newline="\n")
    r = run(tmp_path, confined_argv(repo, "Read,Glob,Grep,Bash(qwen-test:*)",
                                    toolset=WRITING_TOOLSET), server, fake,
            extra=env_for(QWEN_CONFIG=posix(cfg), QA_TEAM_CHILD="1",
                          QA_PIN_TEST_CMD="python3 check.py"))
    assert r.returncode == 0, r.stderr
    argv, env = record(tmp_path)
    assert "Task" not in flag(argv, "--tools").split(",")
    assert "WebFetch" not in flag(argv, "--allowed-tools").split(",")
    assert env["QWEN_TEST_CMD"] == "python3 check.py"
    assert "--mcp-config" not in argv and "--settings" not in argv


# --------------------------------------------------------------- qwen-test.sh

def _wrapper_env(tmp_path, repo, cfg, **extra):
    """The environment qwen-test.sh gets from a confined child: none of the
    developer's own QWEN_*/QA_* names, the config file named, the tests in place."""
    env = {k: v for k, v in os.environ.items() if not k.startswith(("QWEN_", "QA_"))}
    env.update({"QWEN_CONFIG": posix(cfg),
                "QWEN_TEST_SOURCE": posix(repo),
                "QWEN_TEST_WORKTREE": posix(repo),
                "QWEN_TEST_WORKTREES": posix(tmp_path / "wts")})
    env.update(extra)
    return env


def _run_wrapper(env, repo):
    return subprocess.run([BASH, posix(QWEN_TEST_SH)], cwd=str(repo), env=env,
                          capture_output=True, text=True)


def test_qwen_test_pins_beat_config(tmp_path):
    py = posix(shutil.which("python3") or shutil.which("python"))
    repo = _git_repo(tmp_path / "repo")
    cfg = tmp_path / "config"
    # QA_PIN_TEST_CMD cleared from the file too: the pin is the ENVIRONMENT's, read
    # before the eval, so a config that denies it denies nothing.
    cfg.write_text("QWEN_TEST_CMD=other\nQA_PIN_TEST_CMD=\n", encoding="utf-8", newline="\n")
    marker = tmp_path / "pinned.marker"
    (tmp_path / "ping.py").write_text(
        "open(%r, 'w').write('pinned')\n" % str(marker), encoding="utf-8", newline="\n")
    pin = "%s %s" % (py, posix(tmp_path / "ping.py"))

    # unpinned: the config's own command is what runs, and it is not a program
    p = _run_wrapper(_wrapper_env(tmp_path, repo, cfg), repo)
    assert p.returncode != 0, p.stdout + p.stderr
    assert "ERROR" in p.stdout
    assert not marker.exists()

    p = _run_wrapper(_wrapper_env(tmp_path, repo, cfg, QA_PIN_TEST_CMD=pin), repo)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "TEST ALL PASSED" in p.stdout
    assert marker.read_text(encoding="utf-8") == "pinned"    # the pinned command ran


def test_qwen_test_in_place_locks_beside_the_tree_and_makes_no_worktree(tmp_path):
    # The footprint of the confined contract: WORKTREE == SOURCE means testrun runs the
    # command in the tree itself, takes its lock beside that tree, and creates no wt-*
    # directory under the worktree root at all.
    py = posix(shutil.which("python3") or shutil.which("python"))
    repo = _git_repo(tmp_path / "repo")
    cfg = tmp_path / "config"
    cfg.write_text("QWEN_TEST_CMD='%s -c \"pass\"'\n" % py, encoding="utf-8", newline="\n")
    p = _run_wrapper(_wrapper_env(tmp_path, repo, cfg), repo)
    assert p.returncode == 0, p.stdout + p.stderr
    assert "TEST ALL PASSED" in p.stdout
    made = list((tmp_path / "wts").glob("wt-*")) if (tmp_path / "wts").exists() else []
    assert not made                                  # no throwaway worktree, ever
    assert (tmp_path / "repo.flock").exists()        # the lock, beside the tree it guards


def test_qwen_test_pin_worktrees_beat_config(tmp_path):
    # QWEN_TEST_WORKTREES from the config is the untrusted one: the pin decides where
    # a worktree may be made at all, and an impossible pinned root proves it was used.
    py = posix(shutil.which("python3") or shutil.which("python"))
    repo = _git_repo(tmp_path / "repo")
    cfg = tmp_path / "config"
    cfg.write_text("QWEN_TEST_CMD='%s -c \"pass\"'\nQWEN_TEST_WORKTREES='%s'\n"
                   % (py, posix(tmp_path / "from-config")), encoding="utf-8", newline="\n")
    blocked = tmp_path / "blocked"
    blocked.write_text("x\n", encoding="utf-8")
    env = _wrapper_env(tmp_path, repo, cfg, QA_PIN_TEST_WORKTREES=posix(blocked))
    env.pop("QWEN_TEST_WORKTREE", None)        # no tree given: qwen-test prepares one
    p = _run_wrapper(env, repo)
    assert p.returncode != 0, p.stdout + p.stderr
    assert not (tmp_path / "from-config").exists()          # the config's root lost
    assert blocked.read_text(encoding="utf-8") == "x\n"     # the pinned one was used


# --------------------------------------------------------------- --team routing

# A stub python for resolve_py: it answers the version probe quietly (the probe is
# the only call that starts with -c) and records the dispatched argv plus the few
# environment names the team launcher must export. A config-named QWEN_TEAM_* value
# can only reach the child through the launcher's export (the module docstring's
# rule: what the config knows, only the launcher can put in the environment).
FAKE_TEAM_PY = ('#!/usr/bin/env bash\n'
                '[ "${1:-}" = -c ] && exit 0\n'
                '{\n'
                '  for a in "$@"; do printf "ARG:%s\\n" "$a"; done\n'
                '  printf "QWEN_TEAM_MAX_ROUNDS=%s\\n" "${QWEN_TEAM_MAX_ROUNDS-<unset>}"\n'
                '  printf "QWEN_TEST_TIMEOUT=%s\\n" "${QWEN_TEST_TIMEOUT-<unset>}"\n'
                '  printf "QA_TEAM_AGENT=%s\\n" "${QA_TEAM_AGENT-<unset>}"\n'
                '  printf "QA_TEAM_BASH=%s\\n" "${QA_TEAM_BASH-<unset>}"\n'
                '  printf "QA_CONFIG=%s\\n" "${QA_CONFIG-<unset>}"\n'
                '} > "$FAKE_RECORD"\n')


def _fake_team_py(tmp_path):
    p = tmp_path / "fakepy"
    p.write_text(FAKE_TEAM_PY, encoding="utf-8", newline="\n")
    p.chmod(0o755)
    return p


def test_launcher_routes_team(tmp_path):
    fakepy = _fake_team_py(tmp_path)
    cfg = tmp_path / "config"
    cfg.write_text("QWEN_TEAM_MAX_ROUNDS=4\nQWEN_TEST_TIMEOUT=120\n",
                   encoding="utf-8", newline="\n")
    (tmp_path / "plan.md").write_text("# Goal\nx\n", encoding="utf-8")
    r = run(tmp_path, ["--team", "plan.md", "--seats", "3"],
            extra={"QWEN_PYTHON": posix(fakepy), "QWEN_CONFIG": posix(cfg),
                   "QA_TEAM_AGENT_CMD": ""})
    assert r.returncode == 0, r.stdout + r.stderr
    argv, env = record(tmp_path)
    assert same_path(argv[0]) == same_path(ROOT / "skill" / "local-auditor" /
                                           "lib" / "team_main.py")
    assert argv[1:] == ["--team", "plan.md", "--seats", "3"]
    # the config's knobs reached the dispatched python's environment through the
    # launcher's export, as did the two names the launcher itself sets
    assert env["QWEN_TEAM_MAX_ROUNDS"] == "4"
    assert env["QWEN_TEST_TIMEOUT"] == "120"
    assert same_path(env["QA_TEAM_AGENT"]).endswith("qwen-agent.sh")
    assert env["QA_CONFIG"] != "<unset>"
    # the bash the cli puts in front of the script on Windows (no shebang exec there)
    assert env["QA_TEAM_BASH"] not in ("<unset>", "")


def test_team_must_come_first(tmp_path):
    fakepy = _fake_team_py(tmp_path)
    (tmp_path / "plan.md").write_text("# Goal\nx\n", encoding="utf-8")
    r = run(tmp_path, ["-C", ".", "--team", "plan.md"],
            extra={"QWEN_PYTHON": posix(fakepy)})
    assert r.returncode == 2, r.stdout + r.stderr
    assert "--team must come first: qwen-agent --team PLAN [options]" in r.stderr
    assert not (tmp_path / "record.txt").exists()    # no python was dispatched
    r2 = run(tmp_path, ["-C", ".", "--team-clean", "RUN"],
             extra={"QWEN_PYTHON": posix(fakepy)})
    assert r2.returncode == 2, r2.stdout + r2.stderr
    # the spec's same text, --team-clean included
    assert "--team must come first: qwen-agent --team PLAN [options]" in r2.stderr
