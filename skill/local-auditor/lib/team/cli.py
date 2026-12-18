"""The build team's command: qwen-agent --team PLAN, --team --goal TEXT, --team-clean RUN.

The wiring around the loop, and nothing else: the argument grammar, the knob table
(flag > config > default, the config being the QWEN_TEAM_* names the launcher exports),
the run root under the cache, the same repository lock --until-done takes (blocked
signals around the mkdir), the preflight clone that says whether the plan can run at
all, the planner draft, the dead-run notice, the watch pointer, the events log, the
stop signals and the exit-code table. Prompts, ownership and merging are loop.Run and
finish's business; this module starts them and reports how they ended.

Exit codes: 0 pass; 2 usage, plan, preflight or config error; 8 a harness error (an
agent job raised, or build/finish raised: an outcome starting "error"); 11 round cap,
budget or wall time; 12 no progress; 13 dirty tree; 14 locked; 15 integration stop;
130 interrupted. "setup failed <part>" reads as 2, its scratch twin as 15. A stop that
kept its work prints "partial ref: <ref> (unverified)" where a pass prints "ref: ...";
the exit code is its stop's own.
"""
from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time

from lib import supervisor, testrun, watch
from lib.swarm_engine import events as swarm_events, runlock, sandbox
from lib.team import agents, finish, gitops, loop
from lib.team import plan as plan_rules
from lib.team import relay as relay_mod

USAGE = ("usage: qwen-agent --team PLAN [options] | qwen-agent --team --goal TEXT "
         "[-C DIR] | qwen-agent --team-clean RUN")
DIRTY_MSG = "until-done: the working tree has uncommitted changes; commit them"
_LOCK_MSG = ("team: another run holds %s (if no run is active -- a previous one was "
             "killed with SIGKILL or the machine went down -- remove that directory)")
_CHECK_TIMEOUT_DEFAULT = 600      # knobs.check_timeout when QWEN_TEST_TIMEOUT is unset
_TURN_DEFAULT = 1800              # the launcher's shallow default for a child's timeout

# Switches the team owns or refuses outright: named in the refusal, exit 2.
_REFUSED = ("--allow-dirty", "-t", "--toolset", "-w", "--test", "--until-done")
_INT_OPTS = ("--max-rounds", "--repair-cap", "--budget-tokens", "--seats",
             "--judge-candidates", "--context-ceiling", "--audit-cap", "--stuck-after",
             "--debug-episodes", "--rescue-cap")
_DUR_OPTS = ("--wall-time", "--judge-timeout", "--turn-timeout", "--budget-seconds")

_DURATION = re.compile(r"^([0-9]+)([smh]?)$")
_DURATION_UNIT = {"": 1, "s": 1, "m": 60, "h": 3600}

# outcome prefixes that mean the integration stopped -- exit 15
_STOP_15 = ("merge conflict", "integration failure", "repair cap",
            "checks modified the source", "final verify failed", "setup failed scratch")


class CliError(Exception):
    """A refusal carrying the exit code main() returns; the message goes to stderr."""

    def __init__(self, message: str, code: int = 2):
        super().__init__(message)
        self.code = code


@dataclasses.dataclass
class Args:
    """The parsed command line. Every knob is None when the flag was not given, so
    resolve_knobs can tell "typed" from "fall back to the config"."""
    mode: str = "team"              # "team" or "clean"
    plan: "str | None" = None
    goal: "str | None" = None
    repo_dir: str = "."
    run: "str | None" = None
    max_rounds: "int | None" = None
    repair_cap: "int | None" = None
    budget_tokens: "int | None" = None
    wall_time: "int | None" = None
    seats: "int | None" = None
    judge_timeout: "int | None" = None
    judge_candidates: "int | None" = None
    turn_timeout: "int | None" = None
    reuse: "bool | None" = None
    context_ceiling: "int | None" = None
    roles: bool = False
    rescue: "str | None" = None
    audit_cap: "int | None" = None
    stuck_after: "int | None" = None
    debug_episodes: "int | None" = None
    budget_seconds: "int | None" = None
    rescue_cap: "int | None" = None


# knob: (loop.Knobs attribute, config variable, kind, low, high); a None bound is a
# range the grammar does not police.
_KNOBS = (("max_rounds", "QWEN_TEAM_MAX_ROUNDS", "int", None, None),
          ("repair_cap", "QWEN_TEAM_REPAIR_CAP", "int", None, None),
          ("budget_tokens", "QWEN_TEAM_BUDGET_TOKENS", "int", None, None),
          ("wall_time", "QWEN_TEAM_WALL_TIME", "dur", None, None),
          ("seats", "QWEN_TEAM_SEATS", "int", 2, 5),
          ("judge_timeout", "QWEN_TEAM_JUDGE_TIMEOUT", "dur", 1, None),
          ("judge_candidates", "QWEN_TEAM_JUDGE_CANDIDATES", "int", 1, None),
          ("turn_timeout", "QWEN_TEAM_TURN_TIMEOUT", "dur", None, None),
          ("reuse", "QWEN_TEAM_REUSE", "bool", None, None),
          ("context_ceiling", "QWEN_TEAM_CONTEXT_CEILING", "int", None, None),
          ("audit_cap", "QWEN_TEAM_AUDIT_CAP", "int", 0, None),
          ("stuck_after", "QWEN_TEAM_STUCK_AFTER", "int", 1, None),
          ("debug_episodes", "QWEN_TEAM_DEBUG_EPISODES", "int", 0, None),
          ("budget_seconds", "QWEN_TEAM_BUDGET_SECONDS", "dur", None, None),
          ("rescue_cap", "QWEN_TEAM_RESCUE_CAP", "int", 0, None))


def parse_duration(text: str) -> int:
    """A duration as seconds: an integer, or <n>s, <n>m, <n>h. 0 is allowed (it
    disables the limit it names); anything else -- a sign, a fraction, a word -- is a
    ValueError, so the caller decides whether that is a usage error."""
    m = _DURATION.match(text)
    if not m:
        raise ValueError("not a duration: %r (expected an integer, or <n>s, <n>m, <n>h)"
                         % (text,))
    return int(m.group(1)) * _DURATION_UNIT[m.group(2)]


def team_root() -> str:
    """<cache>/qwen-agent/team, the cache being $XDG_CACHE_HOME or ~/.cache. Read at
    call time: a test (or a caller) that moves the cache moves the team with it."""
    cache = os.environ.get("XDG_CACHE_HOME") or os.path.join(os.path.expanduser("~"),
                                                              ".cache")
    return os.path.join(cache, "qwen-agent", "team")


def _range_check(source: str, name: str, value, low, high) -> None:
    if low is not None and value < low:
        raise CliError("%s: %s must be at least %d (got %s)" % (source, name, low, value))
    if high is not None and value > high:
        raise CliError("%s: %s must be at most %d (got %s)" % (source, name, high, value))


def resolve_knobs(args, env) -> loop.Knobs:
    """Every knob is flag > config > default: the flag value (already parsed) wins,
    then the QWEN_TEAM_* name in env, then loop.Knobs' own default. A config value
    that does not read -- not an integer, not a duration, not on/off, out of range --
    is a refusal that names the variable; check_timeout comes from QWEN_TEST_TIMEOUT
    (600 when unset). Pure: it reads args and env and nothing else."""
    knobs = loop.Knobs()
    for name, var, kind, low, high in _KNOBS:
        flag = getattr(args, name, None)         # args carries every knob field (Args does)
        if flag is not None:
            value, source = flag, "--" + name.replace("_", "-")
        else:
            raw = env.get(var)
            if raw is None:
                continue                       # the name is unset: the Knobs default
            source = var
            try:
                if kind == "int":
                    value = int(raw)
                elif kind == "dur":
                    value = parse_duration(raw)
                elif raw == "on":
                    value = True
                elif raw == "off":
                    value = False
                else:
                    raise ValueError(raw)
            except ValueError:
                want = {"int": "an integer", "dur": "a duration",
                        "bool": "'on' or 'off'"}[kind]
                raise CliError("%s must be %s (got %r)" % (var, want, raw)) from None
        if kind != "bool":
            _range_check(source, name, value, low, high)
        setattr(knobs, name, value)
    knobs.roles = bool(getattr(args, "roles", False))
    knobs.rescue = getattr(args, "rescue", None) or ""
    raw = env.get("QWEN_TEST_TIMEOUT")
    try:
        knobs.check_timeout = int(raw) if raw else _CHECK_TIMEOUT_DEFAULT
    except ValueError:
        raise CliError("QWEN_TEST_TIMEOUT must be an integer (got %r)" % (raw,)) from None
    return knobs


def _value(rest: list, i: int, tok: str) -> str:
    if i + 1 >= len(rest):
        raise CliError("option %s needs a value" % tok)
    return rest[i + 1]


def parse_args(argv) -> Args:
    """The grammar: --team PLAN [options], --team --goal TEXT [-C DIR], --team-clean
    RUN. Exactly one of PLAN / --goal; the switches the team owns or refuses outright
    die naming the flag, and an unknown option dies naming that."""
    if not argv:
        raise CliError(USAGE)
    mode, rest = argv[0], list(argv[1:])
    if mode == "--team-clean":
        if len(rest) != 1:
            raise CliError("usage: qwen-agent --team-clean RUN")
        return Args(mode="clean", run=rest[0])
    if mode != "--team":
        raise CliError(USAGE)
    args = Args()
    positionals = []
    i = 0
    while i < len(rest):
        tok = rest[i]
        if tok in _REFUSED:
            raise CliError("%s is not a team option: the build team sets its own tool "
                           "policy and runs its own loop" % tok)
        if tok == "-C":
            args.repo_dir = _value(rest, i, tok)
            i += 2
            continue
        if tok == "--goal":
            if args.goal is not None:
                raise CliError("--goal given twice")
            args.goal = _value(rest, i, tok)
            i += 2
            continue
        if tok in _INT_OPTS:
            raw = _value(rest, i, tok)
            try:
                value = int(raw)
            except ValueError:
                raise CliError("%s needs an integer (got %r)" % (tok, raw)) from None
            _range_check(tok, tok[2:], value, *({"--seats": (2, 5),
                                                 "--judge-candidates": (1, None),
                                                 "--audit-cap": (0, None),
                                                 "--stuck-after": (1, None),
                                                 "--debug-episodes": (0, None),
                                                 "--rescue-cap": (0, None)}
                                                .get(tok, (None, None))))
            setattr(args, tok[2:].replace("-", "_"), value)
            i += 2
            continue
        if tok in _DUR_OPTS:
            raw = _value(rest, i, tok)
            try:
                value = parse_duration(raw)
            except ValueError as exc:
                raise CliError("%s: %s" % (tok, exc)) from None
            if tok == "--judge-timeout":
                # 0 is not "off" here: it reaches the judge child as --timeout 0,
                # which the child refuses, so the run loses every judge turn
                _range_check(tok, tok[2:], value, 1, None)
            setattr(args, tok[2:].replace("-", "_"), value)
            i += 2
            continue
        if tok == "--roles":
            args.roles = True
            i += 1
            continue
        if tok == "--rescue":
            args.rescue = _value(rest, i, tok)
            i += 2
            continue
        if tok == "--reuse":
            raw = _value(rest, i, tok)
            if raw not in ("on", "off"):
                raise CliError("--reuse takes on or off (got %r)" % (raw,))
            args.reuse = raw == "on"
            i += 2
            continue
        if tok.startswith("-"):
            raise CliError("unknown option %s" % tok)
        positionals.append(tok)
        i += 1
    if args.goal is not None:
        if positionals:
            raise CliError("--goal drafts a plan from the goal alone: drop the PLAN "
                           "argument (or --goal)")
        if args.roles or args.rescue is not None:
            raise CliError("--roles and --rescue build a plan: they do not combine "
                           "with --goal")
    elif len(positionals) != 1:
        raise CliError("expected exactly one PLAN file: " + USAGE)
    if args.rescue is not None and not args.roles:
        raise CliError("--rescue needs --roles: the rescue is a role of the role team")
    if positionals:
        args.plan = positionals[0]
    # The launcher hands this argv over verbatim (MSYS conversion off), so a path a
    # Git Bash user typed (/c/work/plan.md) arrives in its POSIX spelling.
    for name in ("plan", "repo_dir", "run"):
        val = getattr(args, name, None)
        if isinstance(val, str):
            setattr(args, name, native_path(val))
    return args


def native_path(p: str) -> str:
    """Windows: a Git Bash path (/c/x, /tmp/x) as the native path Python can open --
    cygpath -w when it is there (it knows the MSYS mounts), else the /c/x drive form.
    Anything else, and every path off Windows, is returned unchanged."""
    if os.name != "nt" or not p.startswith("/") or p.startswith("//"):
        return p
    cyg = shutil.which("cygpath")
    if cyg:
        with contextlib.suppress(OSError, subprocess.SubprocessError):
            r = subprocess.run([cyg, "-w", p], capture_output=True, text=True,
                               stdin=subprocess.DEVNULL, timeout=10)
            out = r.stdout.strip()
            if r.returncode == 0 and out:
                return out
    m = re.match(r"^/([A-Za-z])(/.*)?$", p)
    if m:
        return m.group(1).upper() + ":" + (m.group(2) or "/")
    return p


def exit_code(outcome: str) -> int:
    """The outcome table: pass 0; an outcome starting "error" 8; round cap, budget or
    wall time 11; no progress 12; dirty tree 13; locked 14; every integration stop 15;
    interrupted 130; "setup failed <part>" and anything unrecognized 2 (the setup
    line's scratch variant belongs to the 15 prefixes, checked first)."""
    if outcome == "pass":
        return 0
    if outcome.startswith("error"):
        return 8
    if (outcome.startswith(("round cap", "re-cut needed", "reopen cap",
                            "debug episodes", "budget seconds", "parts stopped"))
            or outcome in ("budget", "wall time")):
        return 11
    if outcome.startswith("no progress"):
        return 12
    if outcome == "interrupted":
        return 130
    if outcome == "dirty tree":
        return 13
    if outcome == "locked":
        return 14
    if any(outcome.startswith(p) for p in _STOP_15):
        return 15
    return 2


def _new_run_root() -> str:
    """A fresh run directory under the team root: the UTC stamp, -2, -3 ... appended
    while the name is taken. exist_ok=False -- two runs never share a root."""
    base = team_root()
    os.makedirs(base, exist_ok=True)
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    n = 1
    while True:
        path = os.path.join(base, stamp if n == 1 else "%s-%d" % (stamp, n))
        try:
            os.makedirs(path, exist_ok=False)
            return path
        except FileExistsError:
            n += 1


def _agent_cmd() -> list:
    """The child agent's command: QA_TEAM_AGENT_CMD holds the JSON list the tests (and
    nothing else) point at the fake agent; QA_TEAM_AGENT -- the launcher's absolute
    path of qwen-agent.sh -- is the single-word fallback. Neither set is a harness
    error: there is no agent to run."""
    raw = os.environ.get("QA_TEAM_AGENT_CMD") or ""
    if raw.strip():
        try:
            cmd = json.loads(raw)
        except ValueError as exc:
            raise CliError("QA_TEAM_AGENT_CMD is not valid JSON: %s" % exc, 8) from None
        if (not isinstance(cmd, list) or not cmd
                or not all(isinstance(word, str) and word for word in cmd)):
            raise CliError("QA_TEAM_AGENT_CMD must be a JSON list of non-empty "
                           "strings (got %r)" % (raw,), 8)
        return list(cmd)
    single = (os.environ.get("QA_TEAM_AGENT") or "").strip()
    if single:
        if os.name == "nt" and single.lower().endswith(".sh"):
            # Windows cannot exec a script by its shebang: run it with the bash the
            # launcher itself runs under (QA_TEAM_BASH, a native path).
            bash = (os.environ.get("QA_TEAM_BASH") or "").strip()
            if not bash:
                raise CliError("QA_TEAM_BASH is unset: on Windows the launcher names "
                               "the bash that runs %s" % single, 8)
            return [bash, single]
        return [single]
    raise CliError("no agent command: QA_TEAM_AGENT_CMD (a JSON list) and "
                   "QA_TEAM_AGENT (the qwen-agent script) are both unset", 8)


def _load(args):
    """The plan as text, parsed, and the repository as its toplevel -- with the
    repo-side rules (gitlinks) applied. Every failure is a usage-class refusal."""
    try:
        with open(args.plan, "rb") as fh:
            text = fh.read().decode("utf-8", "replace")
    except OSError as exc:
        raise CliError("cannot read the plan file %s: %s" % (args.plan, exc)) from None
    try:
        plan_obj = plan_rules.parse_plan(text)
    except plan_rules.PlanError as exc:
        raise CliError(str(exc)) from None
    try:
        repo = testrun.toplevel(args.repo_dir)
    except RuntimeError as exc:
        raise CliError(str(exc)) from None
    try:
        plan_rules.validate(plan_obj, repo, "HEAD")
    except plan_rules.PlanError as exc:
        raise CliError(str(exc)) from None
    return plan_obj, repo


def _porcelain(repo: str) -> str:
    p = subprocess.run(["git", "-C", str(repo), "status", "--porcelain"],
                       capture_output=True, encoding="utf-8", errors="replace",
                       stdin=subprocess.DEVNULL)
    return p.stdout or ""


def _report_says_pass(run_dir: str) -> bool:
    try:
        with open(os.path.join(run_dir, "report.md"), encoding="utf-8",
                  errors="replace") as fh:
            for line in fh:
                if line.strip() == "stop: pass":
                    return True
    except OSError:
        pass
    return False


def _dead_run_notice() -> None:
    """Every kept run dir -- no live runlock, never drafted, never passed -- says how
    to take it away. stderr only: a kept run never stops a new one."""
    base = team_root()
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return
    for name in names:
        d = os.path.join(base, name)
        if not os.path.isdir(d) or runlock.is_live(d):
            continue
        if os.path.exists(os.path.join(d, "drafted")) or _report_says_pass(d):
            continue
        print("team: kept run %s; remove it with qwen-agent --team-clean %s"
              % (d, name), file=sys.stderr)


def _mkdir_lock(lock: str) -> bool:
    """The until-done lock, taken the same way: the stop signals wait in the kernel
    across the mkdir, so a signal cannot land between creating the lock and owning it.
    True when the lock is ours."""
    mask = supervisor._block_stop_signals()
    try:
        os.mkdir(lock)
        return True
    except FileExistsError:
        return False
    finally:
        supervisor._unblock_stop_signals(mask)


def _preflight(plan_obj, repo: str, root: str, knobs) -> None:
    """Can this plan run at all? One throwaway clone: the setup must exit 0 and the
    test command must be RUNNABLE -- an rc that is not None, 126 or 127 (a missing
    program reads as 127). A green suite is not asked for; a command that cannot
    start is, and it ends the run before any agent is called. On success the clone
    and its .base file come back out."""
    dest = os.path.join(root, "preflight")
    git = gitops.Git(os.path.join(root, ".no-hooks"))
    try:
        gitops.make_clone(git, repo, dest)
    except (gitops.GitError, OSError) as exc:
        raise CliError("preflight: the clone failed: %s" % exc) from None
    if plan_obj.setup:
        rc, out = testrun._run(testrun.split_command(plan_obj.setup), dest,
                               knobs.check_timeout, "setup")
        if rc != 0:
            raise CliError("preflight: setup failed (exit %s)" % (rc,))
    try:
        argv = testrun.build_argv(plan_obj.test_cmd, [])
    except ValueError as exc:
        raise CliError("preflight: %s" % exc) from None
    rc, _out = testrun._run(argv, dest, knobs.check_timeout, "preflight")
    if rc is None or rc in (126, 127):
        raise CliError("preflight: the test command cannot run: %s (%s)"
                       % (plan_obj.test_cmd,
                          "no result before the timeout" if rc is None
                          else "exit %d" % rc))
    with contextlib.suppress(OSError):
        sandbox._rmtree(dest)      # read-only git objects on Windows
    with contextlib.suppress(OSError):
        os.remove(dest + ".base")


def _event_writer(root: str):
    """The events callback: the loop's events land in <root>/events.jsonl through
    the engine's own writer, swarm-shaped so the watch page folds a team run like
    a swarm one -- a coder or judge turn is a unit that starts and finishes, every
    other kind rides through with its fields. The engine's writer serializes the
    appends from the workers' threads; a log that cannot be written costs nothing:
    the run continues."""

    def emit_event(kind, **fields):
        try:
            if kind == "turn_start":
                swarm_events.emit(root, "unit_start",
                                  unit="%s-%s" % (fields["part"], fields["role"]),
                                  role=fields["role"])
            elif kind == "turn":
                swarm_events.emit(root, "unit_done",
                                  unit="%s-%s" % (fields["part"], fields["role"]),
                                  role=fields["role"], round=fields["round"],
                                  rc=fields["rc"], ok=fields["rc"] == 0)
            elif kind == "judge":
                swarm_events.emit(root, "unit_done",
                                  unit="%s-judge" % fields["part"], role="judge",
                                  n=fields["n"], rc=fields["rc"],
                                  admitted=fields["admitted"],
                                  ok=fields["rc"] == 0)
            else:
                swarm_events.emit(root, kind, **fields)
        except OSError:
            pass
    return emit_event


def _install_stop_handlers(run, saved: dict) -> None:
    """SIGINT/SIGTERM call run.interrupt() once: the handler first ignores both
    signals, so a second one while the first is being handled changes nothing (and
    cannot raise inside the cleanup); the original dispositions come back in finally."""
    def handler(signum, frame):
        for sig in list(saved):
            with contextlib.suppress(ValueError):
                signal.signal(sig, signal.SIG_IGN)
        run.interrupt()
    for name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            saved[sig] = signal.signal(sig, handler)
        except ValueError:                # not the main thread: keep dispositions
            saved.pop(sig, None)


def _restore_stop_handlers(saved: dict) -> None:
    for sig, old in saved.items():
        with contextlib.suppress(ValueError):
            signal.signal(sig, old)


def _run_team(args, knobs) -> int:
    """The full command: lock, run root, preflight, watch, manifest, the loop, the
    stop signals, finish, report -- with the runlock released and the repo lock
    removed in a finally that runs down every way out of the locked section."""
    plan_obj, repo = _load(args)
    if _porcelain(repo).strip():
        print(DIRTY_MSG, file=sys.stderr)
        return exit_code("dirty tree")
    _dead_run_notice()
    sd = supervisor.repo_state_dir(repo)
    os.makedirs(sd, exist_ok=True)
    lock = os.path.join(sd, "lock")
    if not _mkdir_lock(lock):
        print(_LOCK_MSG % lock, file=sys.stderr)
        return exit_code("locked")
    root = None
    held = False
    watch_id = None
    qrelay = None
    saved: dict = {}
    code: "int | None" = None
    try:
        root = _new_run_root()
        runlock.acquire(root)
        held = True
        shutil.copyfile(args.plan, os.path.join(root, "plan.md"))
        _preflight(plan_obj, repo, root, knobs)
        title = (plan_obj.goal or "").split("\n")[0].strip()
        try:
            # before any child is launched: they inherit the watch names it stamps
            watch_id = watch.register("team", title, run_path=root, pid=os.getpid())
        except OSError:                   # a watch that cannot be reached costs
            watch_id = None               # nothing: the run goes on without the page
        if watch_id:
            # the same bare `watch: <url>` the until-done loop prints; its own
            # guard, because a junk port makes url() raise once the pointer is
            # written -- the run is on the page all the same
            try:
                print("watch: %s" % watch.url(watch_id), file=sys.stderr)
            except Exception:
                watch._warn("the page link failed; the run is registered, id %s"
                            % watch_id)
        manifest = finish.Manifest(root)
        for part in plan_obj.parts:
            manifest.add(os.path.join(root, "clones", part.id), "clone")
        manifest.add(os.path.join(root, "tmp"), "tmp")
        manifest.add(os.path.join(root, ".no-hooks"), "hooks")
        os.makedirs(os.path.join(root, ".no-hooks"), exist_ok=True)
        git = gitops.Git(os.path.join(root, ".no-hooks"))
        launcher = agents.Launcher(_agent_cmd(), root, repo,
                                   knobs.turn_timeout or _TURN_DEFAULT,
                                   knobs.judge_timeout)
        qrelay = relay_mod.TeamRelay(root, watch_id or os.path.basename(root))
        run = loop.Run(plan_obj, root, repo, knobs, launcher, git,
                       events=_event_writer(root), relay=qrelay)
        _install_stop_handlers(run, saved)
        try:
            qrelay.start()
            swarm_events.emit_phase_start(
                root, "build", len(plan_obj.parts), knobs.seats,
                ["%s-%s" % (p.id, role) for p in plan_obj.parts
                 for role in ("coder", "judge")])
            result = run.build()
            if result == "ready":
                # finish merges only a ready build; a stopped one commits its parts
                # and writes the report (a partial build stop merges into scratch,
                # but no merge phase event ever begins for it)
                swarm_events.emit_phase_start(root, "merge", len(plan_obj.parts),
                                              1, [])
            outcome, ref, report = finish.finish(run, result, manifest)
        except Exception as exc:
            # An agent job or a step of build/finish that raised: the run reports it
            # as an error, keeps the clones for the human, and exits 8.
            outcome, ref = "error: %s" % (exc,), ""
            try:
                report = finish.write_report(run, outcome=outcome, ref="", errors=[])
            except Exception:
                report = None
        if ref:
            print("ref: %s" % ref)
        partial_ref = getattr(run, "partial_ref", "")
        if partial_ref:
            # the kept work of a stopped run -- shown as such, never as "ref: ..."
            print("partial ref: %s (unverified)" % partial_ref)
        if report:
            print("report: %s" % report)
        code = exit_code(outcome)
        return code
    except CliError as exc:
        code = exc.code                    # the watch pointer sees the real exit
        raise                              # main() maps it to its printed refusal
    except Exception as exc:               # the harness broke outside build/finish
        print("team: harness error: %s" % (exc,), file=sys.stderr)
        code = 8
        return 8
    finally:
        _restore_stop_handlers(saved)
        if qrelay is not None:
            qrelay.stop()
        if held:
            runlock.release(root)
        shutil.rmtree(lock, ignore_errors=True)
        if watch_id is not None:
            with contextlib.suppress(ValueError, OSError):
                watch.finish(watch_id, code)


def _first_fenced(text: str) -> str:
    """The contents of the first ``` fence, when there is one (both ends needed: an
    unterminated fence is not a block), else the whole text; stripped either way."""
    lines = text.splitlines()
    start = None
    for i, line in enumerate(lines):
        if line.strip().startswith("```"):
            start = i
            break
    if start is not None:
        for j in range(start + 1, len(lines)):
            if lines[j].strip().startswith("```"):
                return "\n".join(lines[start + 1:j]).strip()
    return text.strip()


def _planner_prompt(goal: str) -> str:
    """The goal plus the plan file's own grammar: the sections, the part fields and
    the check grammar every checklist line has to read as."""
    return ("Draft a build-team plan file for this goal:\n\n"
            "Goal: %s\n\n"
            "Answer with the whole plan text inside ONE fenced block. It must read "
            "exactly in this grammar:\n\n"
            "# Goal\n<the goal>\n\n"
            "# Setup\n<optional: one command line run in each part clone first>\n\n"
            "# Test command\n<one command line that runs the suite>\n\n"
            "# Checklist\n<checklist lines>\n\n"
            "# Part: <id>\n"
            "Owns: <repo-relative path>, <path>\n"
            "Provides: <free text>   (optional)\n"
            "Consumes: <free text>   (optional)\n\n"
            "<what the part does>\n\n"
            "## Checks\n<checklist lines for this part>\n\n"
            "Every checklist line uses the task-file check grammar: "
            "'- [ ] text -- check: cmd <command>' or '- [ ] text -- check: test "
            "<selector>'; a line with no check is refused. Each path is owned by "
            "exactly one part.\n" % goal)


def _safe_text(text: str) -> str:
    """Writable text: argv can carry lone surrogates (bytes that are not valid
    UTF-8) and the prompt file is written as strict UTF-8 -- what cannot encode
    goes in as the replacement character, the same rule loop.Run applies to the
    prompts it writes. Text that encodes comes back untouched."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-8", "surrogatepass").decode("utf-8", "replace")
    return text


def _run_goal(args, knobs) -> int:
    """The planner only: no lock, no preflight, no clones, the dirty tree ignored.
    One run root with a drafted file (so the dead-run notice leaves it alone), the
    goal prompt, one planner call, and the answer's first fenced block becomes
    plan.md -- kept for a human to fix even when it does not parse."""
    try:
        repo = testrun.toplevel(args.repo_dir)
    except RuntimeError as exc:
        raise CliError(str(exc)) from None
    root = _new_run_root()
    with open(os.path.join(root, "drafted"), "w", encoding="utf-8") as fh:
        fh.write("%s\n" % os.path.basename(root))
    prompt_path = os.path.join(root, "goal.prompt.md")
    with open(prompt_path, "w", encoding="utf-8") as fh:
        fh.write(_safe_text(_planner_prompt(args.goal)))
    launcher = agents.Launcher(_agent_cmd(), root, repo,
                               knobs.turn_timeout or _TURN_DEFAULT,
                               knobs.judge_timeout)
    turn = launcher.run("planner", launcher.planner_argv(repo, prompt_path),
                        launcher.child_env("planner", ""))
    if not turn.result.strip():
        print("team: the planner answered with no plan", file=sys.stderr)
        return 2
    text = _first_fenced(turn.result)
    plan_path = os.path.join(root, "plan.md")
    with open(plan_path, "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    print("plan: %s" % plan_path)
    try:
        plan_rules.parse_plan(text)
    except plan_rules.PlanError as exc:
        print("team: %s" % exc, file=sys.stderr)
        return 2
    return 0


def _run_clean(args) -> int:
    """Take one dead run's directory away. RUN is a run id or a path, and it must
    resolve -- realpath, symlinks followed -- to a direct child of the team root; a
    run whose lock is live is refused."""
    base = team_root()
    real_base = os.path.realpath(base)
    given = args.run
    cand = given if os.path.isabs(given) else os.path.join(base, given)
    real = os.path.realpath(cand)
    if real == real_base or os.path.dirname(real) != real_base or not os.path.isdir(real):
        raise CliError("%s is not a run directory directly under the team root %s"
                       % (given, base))
    if runlock.is_live(real):
        raise CliError("%s: run is still live" % (os.path.basename(real),))
    gitops.rmtree(real)
    print("removed %s" % real)
    return 0


def main(argv=None) -> int:
    """The command. argv (after the launcher's exec) is [\"--team\", ...] or
    [\"--team-clean\", RUN]; the return value is the process exit code."""
    argv = list(sys.argv[1:] if argv is None else argv)
    try:
        args = parse_args(argv)
        if args.mode == "clean":
            return _run_clean(args)
        knobs = resolve_knobs(args, os.environ)
        if args.goal is not None:
            return _run_goal(args, knobs)
        return _run_team(args, knobs)
    except CliError as exc:
        print("team: %s" % exc, file=sys.stderr)
        return exc.code
