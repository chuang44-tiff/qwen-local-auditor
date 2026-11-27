"""A seat-limited swarm of qwen-agent sessions.

Work is dealt to at most max_agents agents per group of a fan-out's deal (deal); never
more than `seats` qwen-agent processes are alive at once; each agent answers with one
fenced JSON block,
gets one repair round (resuming its own session) when that block does not parse, and
leaves everything in the run folder so an interrupted run resumes where it stopped.
A unit whose last failure was a timeout (exit 5), a server error (exit 3 or 4) that
survived its backoff, an empty result (exit 6, including on its repair call), or an
answer still unusable after its repair round is run again up to `retries` times, each
try with double the previous timeout (every timeout capped at MAX_UNIT_SECONDS); any
other exit drops the unit at once. Every spawn's token usage counts, including a
re-spawn after a server error. An absolute `deadline` stops new units from starting:
a unit whose session would begin after it is returned as never started (not dropped)
and the caller records its work.
Role-agnostic: research.py (web) is the first user.
An answer may echo bytes that are not valid UTF-8 (a patch carries them as lone
surrogates): the answer files, the cache records and the cache key are written and read
as bytes through utf-8/surrogateescape, so such an answer round-trips exactly and valid
text is written byte for byte as before. Byte writes mean no newline translation either:
a record or answer holding a patch keeps the patch's own line endings on every platform
(on POSIX these are the same bytes a text write produced). The prompt files a model
reads, and the lines of run.log, are written with errors="replace": a surrogate becomes
'?' there rather than failing the unit.
On Windows stop_all can only kill the direct child process; Ctrl-C reaches the agents
through the shared console.
"""
import contextlib
import hashlib
import itertools
import json
import os
import pathlib
import queue
import re
import shutil
import signal
import subprocess
import tempfile
import threading
import time

from lib import asks, msgdir, notes
from lib.swarm_engine import events

AGENT_PREFLIGHT, AGENT_APIERR = 3, 4
AGENT_TIMEOUT = 5
# The ceiling on any unit's --timeout, retry doublings included: a unit never runs
# longer than this. research.py reads QWEN_DR_MAX_UNIT_SECONDS into the Swarm.
MAX_UNIT_SECONDS = 14400
# The least each call of a deep (review-round) unit gets when its budget is halved:
# the minimum unit timeout a workflow hands out (swarm_engine.api.MIN_UNIT_TIMEOUT).
DEEP_CALL_FLOOR = 300
STOP_GRACE = 20
REPAIR = ("Your last answer could not be used: {why}\n\n"
          "Reply again with ONLY the corrected answer as one ```json fenced block, "
          "following the format you were given.")
# the start of a unit's `why` when its repair round's answer was still unusable: a
# workflow reads the parse's own reason after it (ui-test: "no result block ...")
REPAIR_FAILED = "answer still unusable after one repair: "
_FENCE_JSON = re.compile(r"```json[ \t]*\r?\n(.*?)```", re.S | re.I)
_FENCE_ANY = re.compile(r"```[^\n]*\r?\n(.*?)```", re.S)
_SAFE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
# how a model writes a tool call when it answers with one instead of the result. An
# answer whose FIRST non-blank text starts with one of these ("<command name=", the
# tool_call tag, the function= tag, "<invoke ", "<parameter"), bare or wrapped in a
# code fence that opens the answer, returned the call, not the report or block asked
# for (_refuse_tool_call); the same string later in the text -- after real text, or in
# a fence that does not open the answer -- is ordinary content: a quoted command, a
# code sample -- and parses normally. Built from its tags without the angle bracket so
# the guard's own source never reads as one.
_TOOL_CALL_MARKUP = tuple("<" + t for t in ("command name=", "tool_call", "function=",
                                            "invoke ", "parameter"))
# an opening code fence at the answer's start: ``` plus an optional language word
# and the newline that puts the fenced content below it
_FENCE_OPEN = re.compile(r"```[ \t]*[A-Za-z0-9_+-]*[ \t]*\r?\n")


def _refuse_tool_call(text):
    """ValueError when the answer's first non-blank text -- or, if the answer opens
    with a code fence, the first non-blank text inside it -- is tool-call markup, so
    the unit takes the repair round; a second such answer fails it the normal way.
    Markup anywhere else, even deeper inside that opening fence, is quoted content and
    passes: a json block is the normal answer of most roles, and one may well quote a
    tag from the code it reads."""
    body = (text or "").strip()
    if body.startswith(_TOOL_CALL_MARKUP):
        raise ValueError("answered with a tool call instead of the result")
    m = _FENCE_OPEN.match(body)
    if m and body[m.end():].lstrip().startswith(_TOOL_CALL_MARKUP):
        raise ValueError("answered with a tool call instead of the result")


def deal(items, max_agents):
    if max_agents < 1:
        raise ValueError("max_agents must be at least 1")
    a = min(len(items), max_agents)
    return [items[i::a] for i in range(a)]


def extract_json(text):
    text = text or ""
    blocks = _FENCE_JSON.findall(text) or _FENCE_ANY.findall(text)
    candidate = blocks[-1] if blocks else text.strip()
    if not candidate.strip():
        raise ValueError("no JSON block found")
    try:
        return json.loads(candidate)
    except (ValueError, RecursionError) as e:
        # Answers must be JSON: no Python-literal fallback, and json.loads itself
        # blows its stack (RecursionError) on deeply nested input. Either way the
        # answer is simply unparseable.
        raise ValueError("the JSON block does not parse (%s)" % e)


def tally(verdicts, voters):
    need = 1 if voters == 1 else voters // 2 + 1
    if verdicts.count("refuted") >= need:
        return "refuted"
    if verdicts.count("supported") >= need:
        return "supported"
    return "unclear"


def _deep_cut(timeout, deep):
    """The per-call budget a deep unit gets: --review-round is TWO qwen-agent calls and
    qwen-agent gives each the full --timeout it is handed, so a review-round unit halves
    its budget (rounded down) to still fit the time MAX_UNIT_SECONDS promises -- never
    below DEEP_CALL_FLOOR, the least a unit is otherwise given, nor above the unit's own
    budget. _argv cuts the spawned argv with this; run_unit announces the very same
    number in the unit's unit_start event, so the page's per-agent bar divides by the
    clock the watchdog really runs."""
    if "review_round" in deep:
        return max(timeout // 2, min(timeout, DEEP_CALL_FLOOR), 1)
    return timeout


def _term_group(p):
    """Ask one live process to stop (SIGTERM to its group; POSIX only, like stop_all)."""
    if p.poll() is None and os.name == "posix":
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGTERM)


def _kill_group(p):
    if os.name == "posix":
        with contextlib.suppress(OSError):
            os.killpg(p.pid, signal.SIGKILL)
    else:
        p.kill()


def _stop_handler(signum, frame):
    raise KeyboardInterrupt


def install_stop_signals():
    """Make SIGTERM and SIGHUP stop the swarm the same way Ctrl-C does; main thread only.

    Returns the previous handlers as {signum: handler} ({} off the main thread); callers
    that want the old behaviour back may restore them with signal.signal(signum, handler).
    """
    if threading.current_thread() is not threading.main_thread():
        return {}
    prev = {}
    for name in ("SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is not None:
            prev[sig] = signal.signal(sig, _stop_handler)
    return prev


class Unit:
    def __init__(self, name, role_file, prompt, toolset="none", grants="", web=False,
                 mcp_config=None, parse=extract_json, cache=True, timeout=None, retries=0,
                 effort=None, ignore_deadline=False, cwd=None, key_extra="", setup=None,
                 teardown=None, deep=(), browser=False, env=None, repair_text=None,
                 browser_eval=False, claude=None, settings_extra=None):
        # fullmatch, not match: "a\n" must not pass on the strength of the trailing $.
        if not _SAFE_NAME.fullmatch(name or ""):
            raise ValueError("unit name must match %s (got %r)" % (_SAFE_NAME.pattern, name))
        if (name or "").endswith(".repair"):
            raise ValueError("unit name must not end in '.repair' (it would collide with "
                             "another unit's repair files): %r" % name)
        self.name, self.role_file, self.prompt = name, role_file, prompt
        self.toolset, self.grants, self.web = toolset, grants, web
        self.mcp_config, self.parse, self.cache = mcp_config, parse, cache
        self.timeout = timeout      # seconds for this one unit; None = the Swarm's timeout
        self.retries = retries      # extra attempts for a failed unit (timeout, server error,
                                    # an empty result, or an answer still unusable after its
                                    # repair round)
        self.effort = effort        # qwen-agent -e LEVEL; None = qwen-agent's own default
        # the one unit a passed deadline must not stop: the caller always runs it
        self.ignore_deadline = ignore_deadline
        # the agent's working directory; None = its own empty agents/<name>/ folder
        self.cwd = cwd
        # extra cache-key text (a fence's working tree); "" keeps the released command's key exactly
        self.key_extra = key_extra
        # called once when the unit really starts (never for a cache hit or a unit the
        # deadline stopped), and teardown once when it ends, whatever the outcome
        self.setup, self.teardown = setup, teardown
        # qwen-agent depth switches: "review_round" (--review-round), "subagents"
        # (--subagents-nudge), "subagents_push" (--subagents-push, which replaces the
        # nudge when both are listed); () leaves the unit plain --shallow and its
        # cache key exactly as before
        self.deep = tuple(deep)
        # qwen-agent --browser: one Playwright MCP server and its tool grants (the fence
        # that drives a scripted UI suite). The flag joins this unit's cache key.
        self.browser = browser
        # qwen-agent --browser-eval on top: scripted probes (browser_evaluate) and single
        # network requests -- the browser-probe fence. Also joins the cache key.
        self.browser_eval = browser_eval
        # this unit's Claude settings: {"advisor": MODEL|"off", "plan": MODEL|"off"}; the
        # "plan" key is present only for a role that can write. None = not given (the child
        # qwen-agent would then read the config file itself, so a swarm always gives it).
        self.claude = dict(claude) if claude else None
        # this unit's extra Claude Code settings (the Bash-confinement block of spec 13,
        # from lib/swarm_engine/fences.py confine_settings): _argv writes it into the run
        # folder and names it to qwen-agent's internal --settings-extra, which merges it
        # into the session's ONE --settings file. Not in the cache key: confinement must
        # not invalidate a cached answer.
        self.settings_extra = dict(settings_extra) if settings_extra else None
        # extra environment variables for this unit's session ({NAME: VALUE}, both str);
        # None = the inherited environment alone
        self.env = env
        # the repair round's text, "{why}" replaced by the parse's reason; None = REPAIR.
        # Not part of the cache key: it only re-asks for an answer the key already names
        self.repair_text = repair_text
        # the run-wide id of the opted-in phase this unit belongs to ("p1", ...; set by
        # swarm_engine.api's fan_out(share=True)); None = the unit shares nothing. Not
        # in the cache key: what makes an opted unit's key differ from the same unit's
        # unopted one is the share rule in the prompt and the share in its grants.
        self.share_phase = None
        # False for a unit whose fence is a web or browser fence (spec 12.6: ask_main
        # is withheld by fence). Not in the key: it travels in the unit's env only.
        self.ask_main = True


NOTICE_HEAD = "qwen-agent: Claude settings changed"


def reason_line(text, default=""):
    """The first stderr line that says what went wrong: qwen-agent's own `claude:` summary
    line and the one-time "Claude settings changed" notice block come before the error
    and are not it."""
    in_notice = False
    for line in (text or "").splitlines():
        if line.startswith(NOTICE_HEAD):
            in_notice = True
            continue
        if in_notice and (line[:1] in (" ", "\t") or not line.strip()):
            continue
        in_notice = False
        if line.startswith("claude:") or not line.strip():
            continue
        return line.strip()
    return default


def _relay_role(stem):
    """The role a unit registers with the share relay (lib/share_relay.py): the
    role file's stem shaped to always match notes.ROLE_RE -- lowercased, every
    character outside [a-z0-9_-] replaced by `_`, a leading non-letter prefixed
    with `r`, cut to 32 characters. A built-in role name (already lowercase and
    plain) comes back unchanged; `Prober.v2` registers as `prober_v2` so its
    share notes always pass the reader's role validation."""
    role = re.sub(r"[^a-z0-9_-]", "_", (stem or "").lower())
    if not role or not ("a" <= role[0] <= "z"):
        role = "r" + role
    return role[:32]


# The private Claude temp dir of a confined unit (spec 13, run_unit): its prefix,
# and the age past which a leftover of an interrupted run is swept at swarm start.
_PRIVATE_TMP_PREFIX = "qla-u-"
_PRIVATE_TMP_MAX_AGE = 48 * 3600     # seconds; younger dirs may belong to a live unit


def _private_tmp_base():
    """Where a confined unit's private Claude temp dir is made (and where the
    run-start sweep looks): /tmp when it is a writable directory, the system temp
    folder otherwise. The path must stay SHORT -- the sandbox's bridge sockets fail
    on long ones (spec 13)."""
    return "/tmp" if (os.path.isdir("/tmp") and os.access("/tmp", os.W_OK)) \
        else tempfile.gettempdir()


def _sweep_private_tmps():
    """Remove the private Claude temp dirs a killed confined unit left behind: every
    `_PRIVATE_TMP_PREFIX` DIRECTORY in the base whose mtime is older than
    _PRIVATE_TMP_MAX_AGE and that the current uid owns (the ownership check is
    POSIX's; Windows has none here). Best effort, and no name outside the prefix
    is ever touched."""
    base = _private_tmp_base()
    try:
        names = os.listdir(base)
    except OSError:
        return
    cutoff = time.time() - _PRIVATE_TMP_MAX_AGE
    for name in names:
        if not name.startswith(_PRIVATE_TMP_PREFIX):
            continue
        path = os.path.join(base, name)
        try:
            if not os.path.isdir(path):
                continue
            st = os.stat(path)
        except OSError:
            continue
        if st.st_mtime >= cutoff:
            continue                                   # young: some unit is using it
        if os.name == "posix" and st.st_uid != os.getuid():
            continue                                   # not ours to remove
        shutil.rmtree(path, ignore_errors=True)


_SETTINGS_SEQ = itertools.count()
_SW_FLAGS = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0) \
    | getattr(os, "O_NOFOLLOW", 0)


def _write_settings_file(path, blob):
    """Land the confinement settings block atomically at 0600: a unique tmp in the
    destination's own directory written O_EXCL|O_NOFOLLOW, then os.replace'd onto
    the target -- which REPLACES a planted symlink at the path, never follows it
    (rename over the symlink itself; msgdir.safe_write's pattern without its
    refusal of a symlinked target, because the file belongs to the run and must
    overwrite whatever sits there). The tmp is 0600 from creation (the umask can
    only strip from it) and the mode survives the rename: the settings a unit
    could read are never world- or sibling-readable."""
    parent = os.path.dirname(path) or "."
    tmp = os.path.join(parent, ".%s.%d.%d.tmp" % (os.path.basename(path),
                                                  os.getpid(), next(_SETTINGS_SEQ)))
    fd = os.open(tmp, _SW_FLAGS, 0o600)
    closed = False
    try:
        os.write(fd, blob)
    except OSError:
        # the fd closes BEFORE the unlink: Windows cannot unlink a file an open
        # handle still names, so the failed tmp would leak in the run folder
        with contextlib.suppress(OSError):
            os.close(fd)
        closed = True
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise
    finally:
        if not closed:
            os.close(fd)
    try:
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


class Swarm:
    def __init__(self, agent_cmd, run_dir, seats, timeout, backoff=30,
                 max_unit_seconds=MAX_UNIT_SECONDS, deadline=None):
        if seats < 1:
            raise ValueError("seats must be at least 1")
        self.agent_cmd, self.run_dir = list(agent_cmd), pathlib.Path(run_dir)
        self.seats, self.timeout, self.backoff = seats, timeout, backoff
        self.max_unit_seconds = max_unit_seconds    # no unit's --timeout ever exceeds this
        # absolute epoch seconds after which no new unit starts (None = no deadline);
        # running units finish, never-started ones carry "deadline" in their result
        self.deadline = deadline
        self.agents_dir = self.run_dir / "agents"
        self.agents_dir.mkdir(parents=True, exist_ok=True)
        # a confined unit killed mid-run left its private Claude temp dir behind
        # (spec 13, run_unit): the stale ones go before this run's units start,
        # once per run. Best effort -- a sweep that cannot run never fails a run.
        with contextlib.suppress(Exception):
            _sweep_private_tmps()
        # where each unit's activity lines go (lib/watch_hook.py, one file per unit name)
        # for the watch page. Only the folder, never the file: it is made by run_unit, and
        # only for a run the page actually knows about -- a swarm that nobody is watching
        # leaves nothing but the files it always wrote.
        self.activity_dir = self.run_dir / "activity"
        self.dropped = self.agents_run = self.tokens = 0
        self._lock = threading.Lock()
        self._live = set()
        self._stopping = threading.Event()
        self._phase_no = 0            # names a phase the workflow never labelled ("phase N")
        # the run's share relay (lib/share_relay.py) and the watch id its addresses are
        # built from (spec 11.4); the swarm runner sets both after constructing the
        # Swarm. Every other caller leaves them None, and a Swarm without a relay is
        # exactly the Swarm it always was: inboxes only, no message dirs.
        self.relay = None
        self.run_id = None

    # ------------------------------------------------------------ one process
    def _argv(self, u, prompt_path, timeout, resume=None):
        # the caller owns the budget: a unit carries its own timeout, and a retry doubles it
        if u.deep and not resume:
            # --review-round is TWO qwen-agent calls and qwen-agent gives each the full
            # --timeout it is handed: halve the unit's budget (rounded down) so a deep
            # unit still fits the time MAX_UNIT_SECONDS promises -- but never below
            # DEEP_CALL_FLOOR, the least a unit is otherwise given, nor above the
            # unit's own budget. (_deep_cut is the one rule; run_unit's unit_start
            # event announces the same number the page divides its bar by.)
            timeout = _deep_cut(timeout, u.deep)
        # --shallow on every unit: depth is the unit's own decision below, never one
        # qwen-agent implies for itself. An implied --probe would sandbox the unit's -C
        # folder (its own empty agents/<name>/ directory, not a project), and a sandbox
        # role already has a shell -- so no unit gets one, whatever its depth.
        argv = self.agent_cmd + ["--json", "-q", "--warn-denials", "--shallow",
                                 "--role-file", str(u.role_file),
                                 "--toolset", u.toolset or "none",
                                 "--permission-mode", "dontAsk", "--timeout", str(timeout),
                                 "-C", str(self.agents_dir / u.name if u.cwd is None else u.cwd),
                                 "-f", str(prompt_path)]
        if u.effort:
            argv += ["-e", u.effort]
        if u.grants:
            argv += ["-t", u.grants]
        if u.web:
            argv.append("--web")
        else:
            # pin the capability off: the unit's own qwen-agent reads its host's
            # config file, and a QWEN_WEB=1 line there must not hand WebFetch to a
            # unit that did not ask for it (same for --no-subagents below)
            argv.append("--no-web")
        if u.browser:
            # qwen-agent writes the Playwright MCP config for this itself and grants its
            # tools; a repair call resumes the same session, so it keeps its browser.
            argv.append("--browser")
        if u.browser_eval:
            # a repair call resumes the same session: it keeps its probe tools as well
            argv.append("--browser-eval")
        if u.mcp_config:
            argv += ["--mcp-config", str(u.mcp_config)]
        if u.settings_extra:
            # the confinement block, beside the unit's other files (0600, like everything
            # the run leaves) and named to qwen-agent's --settings-extra: it merges them
            # into the session's ONE --settings file. A repair call resumes the same
            # session and gets the same file: the deny rules and the sandbox must hold
            # across the repair round too.
            sfile = self.agents_dir / ("%s.settings.json" % u.name)
            blob = json.dumps(u.settings_extra, ensure_ascii=False,
                              indent=1).encode("utf-8")
            # landed through a 0600 tmp + os.replace (like every file the run
            # leaves, not world- or sibling-readable): a symlink planted at the
            # path is replaced, never followed
            _write_settings_file(str(sfile), blob)
            argv += ["--settings-extra", str(sfile)]
        # always explicit, "off" included: the child reads the config file on its own and
        # must not find a default the launch did not choose (a skipped config value would
        # even print `claude: ... skipped` as its first stderr line, the failure reason).
        # A resumed (repair) session cannot take a real --plan: its first write is long
        # past; a swarm unit never gets a rescue.
        real_plan = bool(u.claude) and "plan" in u.claude and not resume
        argv += ["--plan", u.claude["plan"] if real_plan else "off", "--rescue", "off"]
        if u.claude:
            argv += ["--advisor", u.claude.get("advisor") or "off"]
        if u.deep and not resume:
            # a repair round only re-asks for the answer's format: no second review there
            if "review_round" in u.deep:
                argv.append("--review-round")
            if "subagents_push" in u.deep:
                # the mandate replaces the nudge: with both names in the list the
                # unit gets push only, exactly as qwen-agent resolves the pair
                argv.append("--subagents-push")
            elif "subagents" in u.deep:
                argv.append("--subagents-nudge")
        # Task is pinned off unless THIS call gets a subagent switch: a resumed
        # (repair) call gets none today, so it is pinned off too -- and a
        # QWEN_SUBAGENTS=1 in the host's config file never reaches a unit that
        # did not ask for subagents
        if resume or not ("subagents" in u.deep or "subagents_push" in u.deep):
            argv.append("--no-subagents")
        if resume:
            argv += ["--resume", resume]
        return argv

    def _spawn(self, argv, env=None):
        # env=None -- what every unit that names no extra variables gets -- inherits
        # os.environ, exactly as before a unit could name any.
        posix = os.name == "posix"
        p = subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
                             env=env,
                             **({"start_new_session": True} if posix else {}))
        with self._lock:
            self._live.add(p)
            stopping = self._stopping.is_set()
        if stopping:
            # stop_all snapshotted _live before we registered; never leave an orphan,
            # and kill it outright: nobody is left to escalate a SIGTERM in this race.
            _kill_group(p)
        try:
            out, err = p.communicate()
        finally:
            with self._lock:
                self._live.discard(p)
        return p.returncode, out or "", err or ""

    def _call(self, argv, env=None):
        # both spawns' usage counts when an exit 3/4 is re-spawned after the backoff:
        # the first spawn spent those tokens, whether or not its answer survived
        rc, out, err, tokens = -1, "", "", 0
        for attempt in (0, 1):
            if self._stopping.is_set():
                # the same well-formed record shape a real call returns: the caller
                # reads rec["tokens"]/rec["result"] without guarding for a bare string
                return -1, {"result": "", "session": "", "tokens": tokens,
                            "notes_delivered": 0, "note_ids": []}, "interrupted"
            # env is None for every unit that names no extra variables: those keep the
            # plain one-argument spawn call, the shape a caller that swaps _spawn out
            # for its own replaces
            rc, out, err = self._spawn(argv) if env is None else self._spawn(argv, env)
            try:
                rec = json.loads(out) if out.strip() else {}
            except ValueError:
                rec = {}
            if not isinstance(rec, dict):
                rec = {}
            u = rec.get("usage") or {}
            tokens += int(u.get("input_tokens") or 0) + int(u.get("output_tokens") or 0)
            if rc not in (AGENT_PREFLIGHT, AGENT_APIERR) or attempt == 1:
                break
            time.sleep(self.backoff)
        result = rec.get("result") if isinstance(rec.get("result"), str) else ""
        # P6: the additive notes_delivered comes along for K3's steered tracking (0 on
        # the old un-streamed path, where the record never carries the key). The driver
        # names the note ids it delivered too (_steer_flags reads their bodies; [] on
        # any record that does not know the key).
        nd = rec.get("notes_delivered")
        if not isinstance(nd, int) or isinstance(nd, bool) or nd < 0:
            nd = 0
        nids = rec.get("note_ids")
        if not isinstance(nids, list):
            nids = []
        return rc, {"result": result, "session": rec.get("session_id") or "",
                    "tokens": tokens, "notes_delivered": nd,
                    "note_ids": [i for i in nids if isinstance(i, str)]}, err

    def _steer_flags(self, unit_inbox, rec):
        """(steered_by_this_call, got_a_share) for one qwen-agent call, from the ids
        the driver says it delivered (spec 12.4/12.5). Their bodies are the files the
        driver moved into the inbox's delivered/: a ``share`` note (the relay's only
        writer) marks the answer shared for good -- never cached, and steered in every
        attempt from here on; a ``harness`` note carries no steering content and never
        marks the answer steered. A record that names no ids (the pre-stream shape,
        where only the count exists) is judged by that count alone, exactly as today;
        an id whose body cannot be read counts as steering -- a note the swarm cannot
        name is never grounds to hand its answer to a later run as the unsteered one."""
        nd = bool(rec.get("notes_delivered"))
        ids = rec.get("note_ids")
        if unit_inbox is None or not isinstance(ids, list) or not ids:
            return nd, False
        steered = shared = False
        for nid in ids:
            kind = None
            if isinstance(nid, str) and notes.NOTE_ID_RE.fullmatch(nid):
                try:
                    with open(os.path.join(unit_inbox, "delivered", "%s.json" % nid),
                              "rb") as fh:
                        body = json.loads(fh.read().decode("utf-8", "replace"))
                    if isinstance(body, dict):
                        kind = body.get("kind")
                except (OSError, ValueError):
                    kind = None
            if kind == "share":
                shared = True
            if kind != "harness":
                steered = True
        return steered, shared

    def stop_all(self):
        self._stopping.set()
        with self._lock:
            live = list(self._live)
        deadline = time.time() + STOP_GRACE
        try:
            for p in live:
                _term_group(p)
            for p in live:
                try:
                    p.wait(timeout=max(0.0, deadline - time.time()))
                except subprocess.TimeoutExpired:
                    _kill_group(p)      # the whole group, not just the leader
        except KeyboardInterrupt:
            # A second Ctrl-C must not skip the kill.
            for p in live:
                _kill_group(p)
            raise
        if os.name == "posix":
            # A grandchild that outlived its leader must not survive the stop either.
            for p in live:
                with contextlib.suppress(OSError):
                    os.killpg(p.pid, signal.SIGKILL)

    # ------------------------------------------------------------ one unit
    def _log(self, u, rc, tokens, secs, status):
        line = "\t".join([u.name, pathlib.Path(u.role_file).stem, str(rc), str(tokens),
                          "%.0f" % secs, status])
        with self._lock:
            # errors="replace": a status quoting an answer must never fail the log write
            # (an answer can carry a byte that is not valid UTF-8 as a lone surrogate).
            with open(self.run_dir / "run.log", "a", encoding="utf-8", errors="replace") as fh:
                fh.write(line + "\n")

    def _event(self, kind, u, **fields):
        """One RUN/events.jsonl line about unit u (events.py): unit_done or unit_dropped."""
        events.emit(self.run_dir, kind, unit=u.name, role=pathlib.Path(u.role_file).stem,
                    **fields)

    def _key(self, u):
        # Over the role file's CONTENTS, not its stem: editing a role must invalidate
        # the cached answer, and so must widening a unit's tools or web access. The
        # mcp_config file's contents too -- pointing a unit at a different (or changed)
        # server list changes what its answer could mean. The effort too: an answer
        # earned at one reasoning effort is not the answer asked for at another.
        role_text = pathlib.Path(u.role_file).read_text(encoding="utf-8")
        mcp_text = "" if u.mcp_config is None else pathlib.Path(u.mcp_config).read_text(encoding="utf-8")
        blob = "%s\n%s\n%s\n%s\n%s\n%s\n%s" % (role_text, u.prompt, u.toolset, u.grants,
                                               u.web, mcp_text, u.effort or "")
        if u.key_extra:
            blob += "\n" + u.key_extra
        if u.browser:
            # an answer earned with a real browser is not the answer a toolless session
            # of the same prompt gave; no other fence reaches this line, so no other
            # unit's key moves
            blob += "\n--browser"
        if u.browser_eval:
            # a probing session can establish what a looking one cannot: its own key
            blob += "\n--browser-eval"
        if u.claude and any(v != "off" for v in u.claude.values()):
            # an answer earned with Claude on is not the answer asked for with it off, nor
            # with another model; all-off adds nothing, so every older key stays as it was
            blob += "\n--claude " + " ".join("%s=%s" % kv for kv in sorted(u.claude.items()))
        if u.deep:
            # an answer earned with a review round is not the answer asked for without one
            blob += "\ndeep:" + ",".join(u.deep)
        # surrogateescape: a prompt may embed a patch whose bytes are not valid UTF-8;
        # valid text encodes byte-for-byte as before, so no existing cache key changes.
        return hashlib.sha256(blob.encode("utf-8", "surrogateescape")).hexdigest()

    def _cached(self, u):
        """Return (found, data); found is True only when the cached key still matches."""
        try:
            # the record is read as bytes and decoded with surrogateescape, so an answer
            # carrying a non-UTF-8 byte comes back as the very str that was cached.
            rec = json.loads((self.agents_dir / ("%s.json" % u.name)).read_bytes()
                             .decode("utf-8", "surrogateescape"))
        except (ValueError, OSError):
            return False, None
        if not isinstance(rec, dict) or "data" not in rec or rec.get("key") != self._key(u):
            return False, None
        return True, rec["data"]

    def run_unit(self, u):
        res = {"name": u.name, "ok": False, "data": None, "why": "", "tokens": 0,
               "seconds": 0.0, "cached": False, "deadline": False}
        if u.cache:
            found, data = self._cached(u)
            if found:
                # a finished unit is never retried: its answer is already in hand
                res.update(ok=True, data=data, cached=True)
                self._log(u, 0, 0, 0, "cached")
                self._event("unit_done", u, ok=True, cached=True, seconds=0.0)
                return res
        if self.deadline is not None and not u.ignore_deadline and time.time() >= self.deadline:
            # the run's deadline has passed: this unit never starts -- no session, no
            # files, not a drop. The caller records its work and logs the deadline line
            # (it knows the items); the phase's file stays unwritten so a resume can run it.
            res.update(why="deadline reached before this unit started", deadline=True)
            return res
        # The unit is about to spawn: a cache hit returned above and a unit the deadline
        # stops never reach this line, so the page turns a spinner only on real work.
        # The event carries the seconds budget this unit's first qwen-agent call is
        # spawned with -- the Swarm's, the unit's own, capped at max_unit_seconds, and
        # for a review-round unit the halved number _argv hands the call -- so the page's
        # per-agent bar counts down the same clock the watchdog does.
        timeout = min(self.timeout if u.timeout is None else u.timeout, self.max_unit_seconds)
        # K2/P3: the unit's own inbox (RUN/inbox/<unit>/, spec 4.2) exists BEFORE the
        # unit_start event names it as running -- an address the watch fold lets people
        # send notes to must already answer. init_inbox also removes a stale `.closed`
        # an interrupted earlier run left (qwen-swarm --resume). QWEN_STREAM=0 creates
        # nothing at all (P5); an inbox that cannot be built leaves this unit on the
        # plain old path: today's argv, byte for byte.
        unit_inbox = None
        if os.environ.get("QWEN_STREAM", "1") != "0":
            candidate = str(self.run_dir / "inbox" / u.name)
            try:
                notes.init_inbox(candidate)
                unit_inbox = candidate
            except (notes.NotesError, OSError):
                unit_inbox = None
        # The relay's per-unit message dir (spec 12.5): made, and the unit registered
        # with the relay, BEFORE the unit_start event names it running -- the backlog
        # is queued under the relay's lock before the first spawn, so a share cannot
        # land in the gap between the event and the registration. A cache hit returned
        # above and is never registered (it receives nothing and shares nothing); a
        # msg dir that cannot be made leaves the unit on today's inbox-only path. No
        # relay (every caller but the swarm runner): nothing here runs at all.
        msg_dir = None
        if unit_inbox is not None and self.relay is not None:
            candidate = msgdir.unit_msgdir(str(self.run_dir), u.name)
            try:
                msgdir.init_msgdir(candidate)
                self.relay.register(u.name, _relay_role(
                    pathlib.Path(u.role_file).stem), unit_inbox,
                    pid=u.share_phase)
                msg_dir = candidate
            except Exception:
                msg_dir = None
        self._event("unit_start", u, timeout=_deep_cut(timeout, u.deep) if u.deep else timeout)
        start = time.time()
        rc, tokens, status = -1, 0, "ok"
        # the last attempt's start and token boundary: the unit's final log line reports
        # that attempt alone, so the token column of run.log sums to self.tokens
        t_start, tokens_before = start, 0
        # None unless the unit names extra variables: inheriting os.environ is the
        # documented behaviour, and a rebuilt dict keeps it for every attempt. A run the
        # page knows about names one more -- the file its session's hook appends one line
        # per tool call to -- so the unit's card can show the tool it is on right now. The
        # folder is made here, best effort: a run whose page is off (QWEN_WATCH=0 registers
        # nothing, so no QWEN_WATCH_CHILD either) adds nothing at all and keeps the plain
        # env=None spawn it always had. A retry appends to the SAME file: the card shows
        # the unit's whole history, however many attempts it took.
        extra = dict(u.env or {})
        if os.environ.get("QWEN_WATCH_CHILD") == "1":
            with contextlib.suppress(OSError):
                self.activity_dir.mkdir(parents=True, exist_ok=True)
            extra["QWEN_WATCH_ACTIVITY"] = str(self.activity_dir / ("%s.jsonl" % u.name))
        # The first call and plain retries carry the inbox and are steerable; the swarm
        # NEVER defers (P2): a note the session never got simply stays in new/, and the
        # next call of this unit or the finally's close_inbox decides its fate, so
        # --wait reports the real outcome. Only when an inbox exists for this unit is
        # the env extended at all: a stream-off run keeps env None and the plain
        # one-argument _spawn(argv) (K3).
        if unit_inbox is not None:
            extra["QWEN_INBOX"] = unit_inbox
        # The qla_msg server's own env (lib/msg_mcp.py, spec 12.5's activation matrix):
        # where the unit sends, who it is, which of its three tools this unit may use.
        # Env only -- no QWEN_MSG_* variable reaches any unit's cache key or argv; the
        # share grant and share rule an opted unit carries were added by the api.
        if msg_dir is not None:
            extra["QWEN_MSG_DIR"] = msg_dir
            extra["QWEN_MSG_SELF"] = "%s/%s" % (
                self.run_id if self.run_id is not None else "swarm", u.name)
            tools = ["reply"]
            if u.ask_main and self.relay.asks_ready:
                tools.append("ask_main")
                extra["QWEN_ASKS_DIR"] = str(self.run_dir / asks.ASKS_DIR)
            if u.share_phase is not None:
                extra["QWEN_MSG_PHASE"] = u.share_phase
                tools.append("share")
            extra["QWEN_MSG_TOOLS"] = ",".join(tools)
        # A confined unit (its settings carry the sandbox block, spec 13) gets a
        # Claude temp dir of its own: the Bash sandbox always lets a sandboxed
        # command write Claude's per-user temp dir, so naming a private one in
        # CLAUDE_CODE_TMPDIR moves that writable dir inside the unit's own -- and
        # the default one turns read-only to the unit. It is made under _private_tmp_base()
        # with the sweep's prefix, and CLAUDE_CODE_TMPDIR names its REALPATH (on
        # macOS /tmp is a symlink to /private/tmp: the unit gets the path the
        # sandbox really sees). Never TMPDIR itself, never the cache key, and a
        # repair call gets the same dir (it rides `extra`, which env_repair keeps).
        private_tmp = None
        tmp_error = None
        if u.settings_extra and "sandbox" in u.settings_extra:
            try:
                private_tmp = os.path.realpath(tempfile.mkdtemp(
                    prefix=_PRIVATE_TMP_PREFIX, dir=_private_tmp_base()))
            except OSError as e:
                tmp_error = e
        if private_tmp is not None:
            extra["CLAUDE_CODE_TMPDIR"] = private_tmp
        env = None if not extra else dict(os.environ, **extra)
        # REPAIR runs get no inbox (spec 4.6) and none of the messaging env (the matrix's
        # repair row: no share, no ask_main, no reply -- the repair only re-asks for an
        # answer in the right shape; it is a continuation of the attempt, not a session
        # to steer or a voice in the phase).
        _repair_extra = {k: v for k, v in extra.items()
                         if k != "QWEN_INBOX" and k != "QWEN_ASKS_DIR"
                         and not k.startswith("QWEN_MSG_")}
        env_repair = None if not _repair_extra else dict(os.environ, **_repair_extra)
        set_up = False
        try:
            if tmp_error is not None:
                # a confined unit that could not get its private Claude temp dir
                # never spawns: sharing the per-user one leaves it unconfined (the
                # sandbox always lets a sandboxed command write there, spec 13).
                # It fails the way a unit that cannot start fails -- once, with no
                # retry -- and the finally below closes its inbox and emits the
                # ok: false unit_done. Stopped mid-anything is an interruption,
                # not a drop (the loop's failure path judges it the same way).
                res["why"] = "private temp dir could not be made: %s" % tmp_error
                if self._stopping.is_set():
                    status = "interrupted"
                else:
                    with self._lock:
                        self.dropped += 1
                    self._event("unit_dropped", u, why=res["why"])
                return res
            (self.agents_dir / u.name).mkdir(parents=True, exist_ok=True)
            if u.setup is not None:
                u.setup()
                set_up = True
            prompt_path = self.agents_dir / ("%s.prompt.md" % u.name)
            # A prompt is for a model to read: errors="replace" turns a lone surrogate
            # (a non-UTF-8 byte carried in a patch) into '?' instead of raising.
            prompt_path.write_bytes(u.prompt.encode("utf-8", "replace"))
            why, data, attempt, retryable = "", None, 0, False
            # a share delivered in ANY attempt marks this unit's answer steered for
            # good (spec 11.4: the flag never resets per attempt for shares -- a unit
            # that heard its phase may not be handed to a later run as the unsteered
            # answer, whatever attempt the note arrived in)
            shared_in = False
            while True:
                # K3: does THIS attempt's answer depend on a note? Reset by every fresh
                # retry; the repair inherits the attempt it repairs (it ORs in below).
                steered = False
                for suffix in (".out", ".repair.out"):    # each attempt starts from clean files
                    with contextlib.suppress(OSError):
                        os.unlink(self.agents_dir / ("%s%s" % (u.name, suffix)))
                t_start, tokens_before = time.time(), tokens
                rc, rec, err = self._call(self._argv(u, prompt_path, timeout), env)
                tokens += rec["tokens"]
                st, sh = self._steer_flags(unit_inbox, rec)
                steered = steered or st
                shared_in = shared_in or sh
                status = "ok"
                with self._lock:
                    self.agents_run += 1
                if rc not in (0, 6):       # 6 = ran clean but the result was empty
                    why = "qwen-agent exit %d: %s" % (rc, reason_line(err))
                    # only a timeout or a server error that survived the backoff inside
                    # the call can retrying fix: any other exit (usage, denied, signal)
                    # is the same answer the next time
                    retryable = rc == AGENT_TIMEOUT or rc in (AGENT_PREFLIGHT, AGENT_APIERR)
                else:
                    # The answer is kept as its exact bytes: an echoed patch carries a
                    # non-UTF-8 byte as a lone surrogate, which surrogateescape restores.
                    (self.agents_dir / ("%s.out" % u.name)).write_bytes(
                        rec["result"].encode("utf-8", "surrogateescape"))
                    try:
                        if rc == 6:
                            raise ValueError("qwen-agent ran clean but returned an empty result")
                        # an answer that opens with a tool call is the call, not the
                        # result: it takes the repair round like any unparseable answer
                        _refuse_tool_call(rec["result"])
                        data = u.parse(rec["result"])
                    except ValueError as e:
                        if not rec["session"]:
                            why = "answer unusable and no session to repair: %s" % e
                            retryable = True
                        else:
                            repair = self.agents_dir / ("%s.repair.md" % u.name)
                            # for a model to read, like the prompt: replace, not raise
                            text = (u.repair_text or REPAIR).replace("{why}", str(e))
                            repair.write_bytes(text.encode("utf-8", "replace"))
                            # the repair keeps this attempt's timeout: it is a
                            # continuation of the attempt, not a new one
                            rc, rec2, err = self._call(
                                self._argv(u, repair, timeout, resume=rec["session"]), env_repair)
                            tokens += rec2["tokens"]   # on any rc, count the repair record's usage
                            # the repair continues this attempt: it inherits steered and
                            # adds any note its own (un-inboxed) call somehow saw
                            st, sh = self._steer_flags(unit_inbox, rec2)
                            steered = steered or st
                            shared_in = shared_in or sh
                            if rc == 0:
                                (self.agents_dir / ("%s.repair.out" % u.name)).write_bytes(
                                    rec2["result"].encode("utf-8", "surrogateescape"))
                                try:
                                    # a repair answer that opens with a tool call failed
                                    # the same way twice: REPAIR_FAILED, the normal way
                                    _refuse_tool_call(rec2["result"])
                                    data, status = u.parse(rec2["result"]), "repaired"
                                except ValueError as e2:
                                    why = REPAIR_FAILED + str(e2)
                                    retryable = True
                            else:
                                why = "qwen-agent exit %d on repair: %s" % (rc, reason_line(err))
                                # exit 6 = the repair answered empty: same unusable answer
                                # as a failed parse, so it buys a retry like one does
                                retryable = (rc == AGENT_TIMEOUT or rc in (AGENT_PREFLIGHT,
                                                                           AGENT_APIERR, 6))
                # only a timeout, a server error that survived its backoff, an empty
                # result or an answer still unusable after its repair round buys another
                # try — never any other exit, never when the swarm is stopping, and
                # never more than u.retries of them, each with double the timeout (up
                # to the cap): a model that needed 5 minutes may need 10
                if not why or self._stopping.is_set() or not retryable or attempt >= u.retries:
                    break
                # a retry is new work: past the run's deadline the unit stays dropped
                # (a repair call, by contrast, continues the attempt and still runs)
                if self.deadline is not None and not u.ignore_deadline and time.time() >= self.deadline:
                    break
                attempt += 1
                timeout = min(timeout * 2, self.max_unit_seconds)
                # the new attempt gets the phase backlog again under its fresh delivery
                # budget before its call starts (spec 12.5; the relay logs attempts 1-based,
                # and it skips everything still pending in new/ or queued in THIS attempt,
                # so nothing arrives twice)
                if msg_dir is not None:
                    with contextlib.suppress(Exception):    # a relay never fails a unit
                        self.relay.retry(u.name, attempt + 1)
                # every retried attempt gets its own line, reporting its own tokens and
                # seconds; only the last failure is a drop
                self._log(u, rc, tokens - tokens_before, time.time() - t_start,
                          "retry %d: %s" % (attempt, why))
                why, data, retryable = "", None, False
            if why:
                res["why"] = why
                if self._stopping.is_set():
                    # the swarm was told to stop: this unit is interrupted, not dropped —
                    # it never got the chance to finish, and it must not inflate the
                    # exit-4 "agents dropped" count of a run that was stopped, not failing
                    status = "interrupted"
                else:
                    with self._lock:
                        self.dropped += 1
                    self._event("unit_dropped", u, why=why)
            else:
                # K3: a session that received a note answered that note -- its answer is
                # not the answer the unsteered cache key asks for, so it must never be
                # handed to a later run as if it were. A share the unit received in ANY
                # attempt marks it too (shared_in is sticky across the retry reset); a
                # harness note marks nothing. An unsteered answer caches
                # exactly as always (bytes through surrogateescape: parsed data may
                # carry a non-UTF-8 byte of a patch as a lone surrogate, and the cache
                # must hold the exact bytes).
                if not (steered or shared_in):
                    out_path = self.agents_dir / ("%s.json" % u.name)
                    tmp_path = self.agents_dir / ("%s.json.tmp" % u.name)
                    tmp_path.write_bytes(json.dumps({"data": data, "key": self._key(u)},
                                                    ensure_ascii=False, indent=1)
                                         .encode("utf-8", "surrogateescape"))
                    os.replace(tmp_path, out_path)
                res.update(ok=True, data=data)
        except Exception as e:      # a crashing parse still leaves the unit logged below
            res["why"] = "internal error: %s" % type(e).__name__
            raise
        finally:
            # 4.6/4.7: every started unit closes its inbox on the way out -- `.closed`
            # is written and any note still pending in new/ is moved to undelivered/ and
            # logged `undelivered: run_ended`, so a note sent in the window between the
            # session's end and here is never silently left queued. Only an inbox that
            # really exists is swept; close_inbox itself is the idempotent owner sweep.
            if unit_inbox is not None:
                if msg_dir is not None:
                    # the unit's last pass over its outbox BEFORE its inbox closes:
                    # what it shared on its way out is admitted and queued to the
                    # siblings that are still running (spec 11.4)
                    with contextlib.suppress(Exception):
                        self.relay.unit_done(u.name)
                try:
                    notes.close_inbox(unit_inbox, "run_ended")
                except (notes.NotesError, OSError):
                    pass
            if set_up and u.teardown is not None:
                with contextlib.suppress(Exception):     # cleanup must not mask the result
                    u.teardown()
            if private_tmp is not None:
                # the confined unit's private Claude temp dir goes with the unit
                # (every attempt and the repair ran under this same dir)
                shutil.rmtree(private_tmp, ignore_errors=True)
            # Tokens already spent by this unit reach self.tokens on every exit path,
            # including one where u.parse raises a non-ValueError. Its log line reports
            # only the last attempt — the earlier ones wrote their own retry lines, so
            # the token column of run.log sums to the Swarm's tokens total.
            secs = time.time() - start
            res.update(tokens=tokens, seconds=secs)
            with self._lock:
                self.tokens += tokens
            self._log(u, rc, tokens - tokens_before, time.time() - t_start,
                      "interrupted" if status == "interrupted"
                      else status if not res["why"] else "dropped: %s" % res["why"])
            # the one choke point every started unit passes, whatever its outcome
            done = {"ok": bool(res["ok"]), "cached": False, "seconds": round(secs, 1)}
            if not res["ok"]:
                done["why"] = res["why"] or "interrupted"
            self._event("unit_done", u, **done)
        return res

    # ------------------------------------------------------------ one phase
    def run_phase(self, units, seats=None, label=None):
        """Run every unit; at most `seats` at once. None = the Swarm's seats; a value
        above them is capped to the Swarm's seats.

        `label` is what this phase does, in the workflow's own words ("round 2:
        hypothesize"); None numbers it "phase N" over this Swarm. The phase_start event
        goes out BEFORE the first unit spawns, so a watcher sees the whole phase -- its
        size, its seats, its units -- while its units are still queued, and can tell
        progress and time remaining from them. A roster too wide for one event line goes
        out without the roster (events.emit_phase_start explains why)."""
        if self._stopping.is_set():
            raise KeyboardInterrupt
        seats = self.seats if seats is None else min(seats, self.seats)
        names = [u.name for u in units]
        if len(set(names)) != len(names):
            raise ValueError("two units in one phase share a name: they would overwrite "
                             "each other's files")
        with self._lock:
            self._phase_no += 1
            number = self._phase_no
        if label is None:
            label = "phase %d" % number       # an unnamed phase is still a phase to show
        # A unit names itself two ways: "unit" is the event's own field, and the watch
        # fold reads a phase's items by "name" (lib/watch.py fold_events).
        events.emit_phase_start(self.run_dir, label, len(units), seats,
                                [{"unit": u.name, "name": u.name,
                                  "role": pathlib.Path(u.role_file).stem} for u in units])
        results = [None] * len(units)
        q = queue.Queue()
        for i, u in enumerate(units):
            q.put((i, u))

        def worker():
            while not self._stopping.is_set():
                try:
                    i, u = q.get_nowait()
                except queue.Empty:
                    return
                try:
                    results[i] = self.run_unit(u)
                except Exception as e:      # a crashing parse must not kill the worker
                    res = {"name": u.name, "ok": False, "data": None,
                           "why": "internal error: %s" % type(e).__name__,
                           "tokens": 0, "seconds": 0.0, "cached": False, "deadline": False}
                    with self._lock:
                        self.dropped += 1
                    self._event("unit_dropped", u, why=res["why"])
                    # run_unit's finally already logged this unit's line with its tokens.
                    results[i] = res

        threads = [threading.Thread(target=worker, daemon=True)
                   for _ in range(min(seats, len(units)))]
        # The relay's phase brackets (spec 11.4): with a relay and any opted unit, the
        # phase is (re)loaded from disk before the first unit starts -- a resumed run
        # finds its findings, its senders' counts and its seen texts waiting -- and the
        # end drains what the exiting units planted last, then closes the phase. The
        # finally covers the Ctrl-C path: the phase of an interrupted run ends too.
        pids = sorted({u.share_phase for u in units if u.share_phase}) \
            if self.relay is not None else []
        for pid in pids:
            with contextlib.suppress(Exception):    # messaging never fails the phase
                self.relay.start_phase(pid)
        for t in threads:
            t.start()
        try:
            for t in threads:
                while t.is_alive():
                    t.join(0.2)       # short joins keep Ctrl-C deliverable
        except KeyboardInterrupt:
            self.stop_all()
            raise
        finally:
            for pid in pids:
                with contextlib.suppress(Exception):
                    self.relay.end_phase(pid)
        if self._stopping.is_set():
            raise KeyboardInterrupt   # stopped after stop_all: results are not complete
        return results
