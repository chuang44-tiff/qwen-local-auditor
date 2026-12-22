"""The `ask` tool for qwen-agent --advisor: a stdlib MCP server (stdio, JSON-RPC 2.0).

The local model asks a stronger Claude model one question and gets advice back as a
tool result. Each call is one `claude -p` run on the user's own claude login, with no
tools, no settings and one turn, so one call is one request to the advisor model.
Every failure is a tool result that says so: the session never breaks on the advisor.

The environment comes from the MCP config qwen-agent writes:
  QA_ADVISOR_MODEL      the advisor model (opus, sonnet, or a model id)
  QA_ADVISOR_STATE      the run's private directory: call counter, lock, calls.jsonl
  QA_ADVISOR_MAX_CALLS  calls per run (default 4; 0 = none), shared by every session of the run
  QA_ADVISOR_TIMEOUT    seconds per call (default 600)
  QA_ADVISOR_LOG        markdown file each question and answer is appended to
  QA_ADVISOR_CLAUDE     the claude binary (default: claude on PATH)
  QA_ROLE               the -r role that asked (qwen-agent.sh exports it): recorded with the
                        call in the watch usage ledger, lib/watch.py's claude_ledger_path()
  QA_ADVISOR_TOOLS      "1": the call may read the agent's working directory (Read, Grep,
                        Glob; up to TOOL_TURNS turns). Set by qwen-agent for the plan hook,
                        the ask server and the rescue unless QWEN_CLAUDE_TOOLS=0 turns the
                        read tools off. The bench-only QWEN_ADVISOR_TOOLS is a comma list
                        of scopes that narrows it: 1 (plan and rescue), plan, rescue
                        (alias fail), ask.

  advisor_mcp.py                                  serve MCP on stdin/stdout
  advisor_mcp.py --ask Q [--context C] [--path P]  one call; the answer on stdout (exit 3 if unavailable)
"""
import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time

MAX_CONTEXT = 12000
MAX_PATHS = 5
MAX_FILE = 40000
MAX_FILES_TOTAL = 120000
TOOL_TURNS = 12
READ_TOOLS = "Read,Grep,Glob"
TOOLS_NOTE = (
    "\n\nYOU CAN READ THE CODE. Your working directory is the agent's repository. Use Read, "
    "Grep and Glob (read-only) to check the agent's claims and plan against the actual "
    "files before you advise: a few targeted reads, at most 8 tool calls, then answer. "
    "You cannot run or change anything.")
BRIEF_HEAD = (
    "You are advising another AI agent that is auditing or changing code. You cannot run "
    "anything or see anything beyond what is below. Reply in at most 350 words, as a "
    "numbered list of findings, most important first. Each finding is one imperative "
    "sentence the agent can act on, plus the file, line or input it concerns. First check "
    "whether the agent's premise is wrong (a misread task, a wrong assumption stated as "
    "fact); if so, finding 1 says exactly that and what is true instead. Then name the most "
    "likely cause or the input that breaks its plan, and end with 'RUN: <one command or "
    "check>'. Explain the cause and the fix. If the question cannot be answered from what "
    "is given, say exactly what is missing and stop.")
TOOL = {
    "name": "ask",
    "description": (
        "Ask a stronger model ONE self-contained question. Call it at the moments your "
        "instructions list. Arguments: question = what you did or plan, then 'what input "
        "or situation breaks it?' or 'why does this fail?'; context = the exact failing "
        "output, what you tried and changed; paths = up to 5 files (inside the working "
        "directory). It sees only what you send and cannot search the codebase. The answer "
        "is a numbered list: reply with an ADVICE RESPONSE block, one line per number, "
        "DONE or REJECTED plus evidence. Your memory is not evidence. "
        "Calls are limited per run."),
    "inputSchema": {"type": "object",
                    "properties": {
                        "question": {"type": "string", "description": "one self-contained question"},
                        "context": {"type": "string",
                                    "description": "what you know, tried and observed (at most 12000 characters)"},
                        "paths": {"type": "array", "items": {"type": "string"}, "maxItems": MAX_PATHS,
                                  "description": "files to attach, relative to the working directory"}},
                    "required": ["question"]},
}


class Refused(Exception):
    """A request the model can fix and send again. Spends no call."""


class Unavailable(Exception):
    """The advisor could not answer. The session goes on without it."""


def clean_env(env):
    """The caller's environment minus every Qwen redirect: the child uses the claude login."""
    def drop(k):
        return (k.startswith("ANTHROPIC_") or k.startswith("CLAUDE_CODE_")
                or k in ("CLAUDE_EFFORT", "AWS_BEARER_TOKEN_BEDROCK"))
    return {k: v for k, v in env.items() if not drop(k)}


def _int(v, default):
    """int(v) as given (0 included); the default only for a negative, empty or non-number."""
    try:
        n = int(v)
    except (TypeError, ValueError):
        return default
    return n if n >= 0 else default


SECRET_DIRS = {".git", ".ssh", ".aws", ".gnupg", ".kube", ".docker"}
SECRET_EXT = (".pem", ".key", ".p12", ".pfx", ".jks", ".keystore", ".kdbx", ".asc", ".gpg")


def looks_secret(rel):
    parts = [x for x in rel.replace("\\", "/").split("/") if x]
    name = parts[-1].lower() if parts else ""
    return (any(x.lower() in SECRET_DIRS for x in parts[:-1])
            or name == ".env" or name.startswith(".env.") or name.endswith(".env")
            or name in (".netrc", ".npmrc", ".pypirc", ".git-credentials")
            or name.startswith("id_") or "credential" in name or "secret" in name
            or name.endswith(SECRET_EXT))


def read_paths(paths, root):
    """([(path, text, truncated)], [note]) for the files inside root; the rest are notes."""
    if paths is None:
        return [], []
    if not isinstance(paths, list) or not all(isinstance(p, str) for p in paths):
        raise Refused("paths must be a list of file paths")
    if len(paths) > MAX_PATHS:
        raise Refused("attach at most %d files (got %d)" % (MAX_PATHS, len(paths)))
    root_r = os.path.realpath(root)
    files, notes, total = [], [], 0
    for p in paths:
        try:
            full = os.path.realpath(os.path.join(root_r, p))
            inside = os.path.commonpath([full, root_r]) == root_r
        except ValueError:                       # another drive on Windows, or a NUL in the path
            inside = False
        if not inside:
            notes.append("%s: outside the working directory, not attached" % p)
            continue
        if looks_secret(os.path.relpath(full, root_r)) or looks_secret(p):
            notes.append("%s: looks like a secret, not attached" % p)
            continue
        if not os.path.isfile(full):
            notes.append("%s: not a file, not attached" % p)
            continue
        try:
            with open(full, "rb") as fh:
                data = fh.read(MAX_FILE + 1)
        except OSError:
            notes.append("%s: unreadable, not attached" % p)
            continue
        text = data[:MAX_FILE].decode("utf-8", "replace")
        if total + len(text) > MAX_FILES_TOTAL:
            notes.append("%s: over the %d KB total, not attached" % (p, MAX_FILES_TOTAL // 1000))
            continue
        total += len(text)
        files.append((p, text, len(data) > MAX_FILE))
    return files, notes


def build_brief(question, context, files):
    parts = [BRIEF_HEAD, "", "QUESTION: " + question.strip(), "", "CONTEXT: " + (context.strip() or "(none)")]
    for p, text, cut in files:
        parts += ["", "FILE %s (%d characters%s):" % (p, len(text), ", truncated" if cut else ""), text]
    return "\n".join(parts) + "\n"


def _lock(state, wait):
    """Take the run's one advisor lock: the folder `lock`, with the holder's pid beside it
    in `lock.pid`. An agent stopped in the middle of a call leaves both behind."""
    t0, denied = time.time(), None
    while True:
        try:
            os.mkdir(os.path.join(state, "lock"))
        except PermissionError:
            # Windows, while the folder just released is still being deleted. A state
            # folder we may not write in looks the same, so only for a moment.
            denied = denied or time.monotonic()
            if os.name != "nt" or time.monotonic() - denied > 2:
                raise
            time.sleep(0.05)
            continue
        except FileExistsError:
            denied = None
            if _break_dead_lock(state, wait):
                continue
            if time.time() - t0 > wait:
                raise Unavailable("another advisor call is still running")
            time.sleep(0.5)
            continue
        try:
            with open(os.path.join(state, "lock.pid"), "w", encoding="utf-8") as fh:
                fh.write(str(os.getpid()))
        except OSError:
            pass                                 # without a pid the age rule applies
        return


def _unlock(state):
    """Drop the lock, the pid first: a pid on disk always names the holder of the folder
    beside it, never the one before. Emptied, then deleted: Windows refuses to delete a
    file that a waiter is reading."""
    pid_file = os.path.join(state, "lock.pid")
    for step in (lambda: os.truncate(pid_file, 0), lambda: os.unlink(pid_file),
                 lambda: os.rmdir(os.path.join(state, "lock"))):
        try:
            step()
        except OSError:
            pass


def _break_dead_lock(state, wait):
    """Remove the lock when its holder is dead or, with no pid on record, when it is older
    than any call can be. True when it is gone. Judged and removed under an OS lock, which
    one waiter holds at a time: a second one would otherwise judge the dead holder, pause,
    and then remove the lock the first has just taken."""
    try:
        from lib import notes, testrun
    except ImportError:                          # run as a bare script, like _ledger
        import notes
        import testrun
    try:
        fd = os.open(os.path.join(state, "lock.takeover"), os.O_RDWR | os.O_CREAT, 0o600)
    except OSError:
        return False
    try:
        if not testrun._try_lock(fd):
            return False
        try:
            try:
                with open(os.path.join(state, "lock.pid"), encoding="utf-8") as fh:
                    pid = int(fh.read())
            except (OSError, ValueError):
                age = time.time() - os.path.getmtime(os.path.join(state, "lock"))
                dead = age > wait + 60
            else:
                dead = not notes.pid_alive(pid)
            if dead:
                _unlock(state)
            return dead
        finally:
            testrun._unlock(fd)
    except OSError:                              # released in the meantime, or no flock here
        return False
    finally:
        os.close(fd)


def _count(state):
    try:
        with open(os.path.join(state, "count"), encoding="utf-8") as fh:
            return int(fh.read().strip() or 0)
    except (OSError, ValueError):
        return 0


def _record(state, rec, env=None):
    with open(os.path.join(state, "calls.jsonl"), "a", encoding="utf-8") as fh:
        fh.write(json.dumps(rec) + "\n")
    _ledger(rec, env)


def _ledger(rec, env):
    """The same call's line in the durable usage ledger (lib/watch.py): the watch page
    counts the REAL Claude calls there, because this run's own calls.jsonl sits with the
    run and gets pruned. Only words the ledger is allowed to hold go over -- call,
    model, seconds, cost, ok, run; never the question, the context or an answer.
    Imported LAZILY and guarded: this module is also run as a bare script (sys.path is
    then the lib folder, so `watch` may live under `lib` or beside us) and the advisor
    must answer even when watch.py cannot be imported at all -- a failed ledger is a
    silent one, like every other watch call."""
    try:
        try:
            from lib import watch
        except ImportError:
            import watch
        e = os.environ if env is None else env
        watch.record_claude_call({"kind": "advisor", "call": rec.get("call"),
                                  "role": e.get("QA_ROLE") or None,
                                  "model": rec.get("model"),
                                  "cost_usd": rec.get("cost_usd"),
                                  "seconds": rec.get("seconds"),
                                  "ok": rec.get("unavailable") is None,
                                  "run": (e.get("QWEN_WATCH_ID")
                                          or e.get("QWEN_WATCH_PARENT"))})
    except Exception:
        pass                                     # the ledger is a convenience, never a failure


def _spawn(argv, brief, cwd, env, timeout, procs):
    """subprocess.run's result for one claude run, the process tracked in `procs` while
    it lives so another thread can kill it (the team's interrupt). Its own session on
    POSIX, so the kill reaches claude's children too."""
    p = subprocess.Popen(argv, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, cwd=cwd, env=env, text=True,
                         encoding="utf-8", errors="replace",
                         **({"start_new_session": True} if os.name == "posix" else {}))
    procs.append(p)
    try:
        try:
            out, err = p.communicate(brief, timeout=timeout)
        except subprocess.TimeoutExpired:
            p.kill()
            p.communicate()
            raise
    finally:
        procs.remove(p)
    return subprocess.CompletedProcess(argv, p.returncode, out, err)


def _run(claude, model, brief, timeout, env, read_root=None, procs=None):
    """(answer, model actually used, cost, turns) from one clean claude -p run.

    procs: an optional list the live process is appended to (and removed from when it
    ends), so the caller can kill it. Without it the run is the plain blocking one.

    read_root: EXPERIMENTAL. The run starts there with read-only tools and up to
    TOOL_TURNS turns. No --allowedTools: Claude Code then allows reads only inside its
    working directory and denies the rest (no one to ask in -p)."""
    tools, turns = (READ_TOOLS, TOOL_TURNS) if read_root else ("", 1)
    argv = [claude, "-p", "--model", model, "--tools", tools, "--strict-mcp-config",
            "--setting-sources", "", "--no-session-persistence",
            "--output-format", "json", "--max-turns", str(turns)]
    cwd = read_root or tempfile.mkdtemp(prefix="qla-advisor-")
    try:
        if procs is None:
            p = subprocess.run(argv, input=brief, cwd=cwd, env=env, capture_output=True,
                               text=True, encoding="utf-8", errors="replace",
                               timeout=timeout)
        else:
            p = _spawn(argv, brief, cwd, env, timeout, procs)
    except subprocess.TimeoutExpired:
        raise Unavailable("no answer within %ds" % timeout)
    except OSError as e:
        raise Unavailable("could not start claude (%s)" % (e.strerror or e))
    finally:
        if not read_root:
            shutil.rmtree(cwd, ignore_errors=True)
    obj = None
    for line in reversed((p.stdout or "").strip().splitlines()):
        if line.strip().startswith("{"):
            try:
                obj = json.loads(line)
                break
            except ValueError:
                continue
    if not isinstance(obj, dict):
        raise Unavailable("claude gave no readable answer (exit %d)" % p.returncode)
    res = obj.get("result")
    if obj.get("is_error") or not isinstance(res, str) or not res.strip():
        why = (res if isinstance(res, str) else "") or str(obj.get("subtype") or "empty answer")
        raise Unavailable("claude reported an error: %s" % why.strip()[:200])
    used = ",".join(sorted((obj.get("modelUsage") or {}).keys())) or model
    cost = obj.get("total_cost_usd")
    return (res.strip(), used, cost if isinstance(cost, (int, float)) else None,
            obj.get("num_turns"))


def _log(path, n, budget, model, question, context, notes, answer):
    if not path:
        return
    try:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write("## Advisor call %d of %d (%s)\n\n**Question:** %s\n\n**Context:**\n\n%s\n\n"
                     % (n, budget, model, question.strip(), context.strip() or "(none)"))
            if notes:
                fh.write("**Not attached:** %s\n\n" % "; ".join(notes))
            fh.write("**Advice:**\n\n%s\n\n" % answer)
    except OSError:
        pass                                     # the log is a convenience, never a failure


def ask(question, context, paths, env, root, limit=MAX_CONTEXT, procs=None):
    if not isinstance(question, str) or not question.strip():
        raise Refused("the question is empty: send one self-contained question")
    context = context if isinstance(context, str) else ""
    if len(context) > limit:
        raise Refused("the context is %d characters; the limit is %d. Shorten it to the "
                      "evidence that matters." % (len(context), limit))
    files, notes = read_paths(paths, root)
    state = env.get("QA_ADVISOR_STATE")
    if not state or not os.path.isdir(state):
        raise Unavailable("no advisor state directory (start the run with qwen-agent --advisor)")
    model = env.get("QA_ADVISOR_MODEL") or "opus"
    budget = _int(env.get("QA_ADVISOR_MAX_CALLS"), 4)
    timeout = _int(env.get("QA_ADVISOR_TIMEOUT"), 600) or 600     # a 0 s timeout kills every call
    # which() even for a configured name: Windows CreateProcess finds neither claude.cmd nor
    # a bare name the way a shell does.
    named = env.get("QA_ADVISOR_CLAUDE") or "claude"
    claude = shutil.which(named, path=env.get("PATH")) or named
    brief = build_brief(question, context, files)
    read_root = os.path.realpath(root) if env.get("QA_ADVISOR_TOOLS") == "1" and root else None
    if read_root:
        brief = brief.replace(BRIEF_HEAD, BRIEF_HEAD.replace(
            "You cannot run anything or see anything beyond what is below. ", "") + TOOLS_NOTE, 1)
    call = env.get("QA_CLAUDE_CALL") or "ask"      # which Claude call this is: ask, plan, rescue
    _lock(state, timeout)
    try:
        n = _count(state)
        if n >= budget:
            raise Unavailable("the budget of %d advisor calls for this run is spent" % budget)
        with open(os.path.join(state, "count"), "w", encoding="utf-8") as fh:
            fh.write(str(n + 1))
        t0 = time.time()
        try:
            answer, used, cost, turns = _run(claude, model, brief, timeout, clean_env(env),
                                             read_root, procs)
        except Unavailable as e:
            _record(state, {"call": call, "n": n + 1, "model": model,
                            "seconds": round(time.time() - t0, 1), "cost_usd": None,
                            "unavailable": str(e), "tools": bool(read_root)}, env)
            raise
        _record(state, {"call": call, "n": n + 1, "model": used,
                        "seconds": round(time.time() - t0, 1), "cost_usd": cost, "unavailable": None,
                        "tools": bool(read_root), "turns": turns}, env)
    finally:
        _unlock(state)
    _log(env.get("QA_ADVISOR_LOG"), n + 1, budget, used, question, context, notes, answer)
    tail = ("\n\nNot attached: " + "; ".join(notes)) if notes else ""
    return "ADVICE (%s, call %d of %d):\n%s%s" % (used, n + 1, budget, answer, tail)


def _reply(mid, result=None, error=None):
    msg = {"jsonrpc": "2.0", "id": mid}
    if error is not None:
        msg["error"] = error
    else:
        msg["result"] = result
    return msg


def _text(mid, text, is_error):
    return _reply(mid, {"content": [{"type": "text", "text": text}], "isError": is_error})


def handle(msg, env=None, root=None):
    env = os.environ if env is None else env
    root = os.getcwd() if root is None else root
    if not isinstance(msg, dict):
        return _reply(None, error={"code": -32600, "message": "invalid request"})
    mid, method = msg.get("id"), msg.get("method")
    if mid is None or method is None:
        return None
    params = msg.get("params")
    if not isinstance(params, dict):
        params = {}
    if method == "initialize":
        return _reply(mid, {"protocolVersion": params.get("protocolVersion") or "2025-06-18",
                            "capabilities": {"tools": {}},
                            "serverInfo": {"name": "qla-advisor", "version": "1"}})
    if method == "ping":
        return _reply(mid, {})
    if method == "tools/list":
        return _reply(mid, {"tools": [TOOL]})
    if method == "tools/call":
        if params.get("name") != "ask":
            return _reply(mid, error={"code": -32602, "message": "unknown tool %r" % params.get("name")})
        a = params.get("arguments")
        a = a if isinstance(a, dict) else {}
        try:
            return _text(mid, ask(a.get("question"), a.get("context"), a.get("paths"), env, root), False)
        except Refused as e:
            return _text(mid, "REFUSED: %s" % e, True)
        except Unavailable as e:
            return _text(mid, "ADVISOR UNAVAILABLE: %s. Decide on the evidence you have." % e, False)
    return _reply(mid, error={"code": -32601, "message": "method not found: %s" % method})


def serve(stdin, stdout, env=None, root=None):
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except (ValueError, RecursionError):
            reply = _reply(None, error={"code": -32700, "message": "parse error"})
        else:
            try:
                reply = handle(msg, env, root)
            except Exception:
                mid = msg.get("id") if isinstance(msg, dict) else None
                reply = _reply(mid, error={"code": -32603, "message": "internal error"})
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=True) + "\n")
            stdout.flush()


def main(argv=None):
    for s, kw in ((sys.stdin, {"encoding": "utf-8", "errors": "replace"}),
                  (sys.stdout, {"encoding": "utf-8", "errors": "replace", "newline": "\n"}),
                  (sys.stderr, {"encoding": "utf-8"})):
        if hasattr(s, "reconfigure"):
            s.reconfigure(**kw)
    ap = argparse.ArgumentParser(prog="advisor_mcp.py")
    ap.add_argument("--ask")
    ap.add_argument("--context", default="")
    ap.add_argument("--path", action="append")
    o = ap.parse_args(argv)
    if o.ask is None:
        serve(sys.stdin, sys.stdout)
        return 0
    try:
        print(ask(o.ask, o.context, o.path, os.environ, os.getcwd()))
    except (Refused, Unavailable) as e:
        print("advisor: %s" % e, file=sys.stderr)
        return 3
    return 0


if __name__ == "__main__":
    sys.exit(main())
