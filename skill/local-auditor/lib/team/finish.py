"""What the team does after the part loop: commit, merge, repair, publish, clean, report.

commit_owned lifts every part's work out of its clone; merge_generation merges the
commits in plan order into generations in a scratch clone at <root>/scratch, one
merge --no-ff commit per part (an empty part, whose commit is "", stays out of the
merge). full_checks runs the whole
verification set there -- the plan checklist, every part's checks and every part's
active judge tests -- and when something fails, map_owner asks the output who owns it:
exactly one owner gets a repair (its clone reset to the merged tree, a judge turn, a
coder turn with the merged diff stat, a commit and a fast-forward of scratch), repeated
until the checks are green or a stop lands (repair cap, token budget, interrupt, soft
wall time, no owner, several owners).

publish_result freezes a verified result: the judge's tests are committed on top of the
merged code as their own commit, the full set runs one last time, and a tree that moved
under the verifier or a check that failed there refuses the publish outright.

A run that published no verified ref and stopped -- a build stop (round cap, no
progress, budget, wall time), an integrate() stop other than a merge conflict, a setup
failure or an interrupt, or a final-verify failure -- keeps its work on the record:
_publish_partial merges every part commit into the scratch clone (a build stop's
attempt also runs the plan's setup there, the way integrate() would have, before the
checks -- its note then "setup failed scratch" and no partial when it fails), runs the
full check set once on the merged tree and adds one empty commit on top -- "team:
partial result (unverified)" then a "failing: <id>" line per failing check -- published
under <run id>-partial. The outcome, the verified ref and the exit code are unchanged;
any Exception the attempt raises -- not only a git or OS error -- is a report line and
nothing else, while the interrupt and exit signals (BaseException subclasses that are
not Exceptions) propagate: a Ctrl-C during the attempt still ends the run as
interrupted. An interrupt, an error, a merge conflict, a setup
failure of the run itself, a tree a check moved under the verifier (publish_result's
other refusal) and a run whose parts committed nothing keep their work as clones only.

gitops.publish then writes the single ref back into the user's repository. A Manifest
tracks what the run created so cleanup can take it away -- on a pass only; any other
outcome keeps the run directory whole for a human (the judge's candidate dirs under
<root>/judge-cand go with the clones and the scratch merge). write_report says what
happened in <root>/report.md: model-written text (diagnoses, outputs) enters it scrubbed
of any thinking span and collapsed onto ONE line -- heading markers, code fences and
newlines become single spaces -- so nothing a model wrote can read as the report's own
section structure. A judge run is one line there, its summary cut short with "..." and
its whole reply left to the reply.md beside its prompt.
"""
from __future__ import annotations

import json
import os
import re

from lib import checks, taskfile, testrun
from lib.team import gitops, judge, stack, sync
from lib.team import plan as _plan_rules

_WORD = re.compile(r"[\w.+\-~/\\]+")
_THINK_SPAN = re.compile(r"<thinking>.*?</thinking>", re.S)
_HEADING_MARK = re.compile(r"^[ \t]*#{1,6}[ \t]*", re.M)
_FENCE_LINE = re.compile(r"^[ \t]*`{3,}[^\n]*$", re.M)
_WHITESPACE = re.compile(r"\s+")
JUDGE_SUMMARY = 300                 # the most characters a judge line's summary holds


class FinishError(RuntimeError):
    """A step that refuses to complete; its text is the outcome the run reports."""


def _root(run):
    return str(run.root)


def _scratch(run):
    return os.path.join(_root(run), "scratch")


def _part_dir(run, pid):
    return os.path.join(_root(run), "parts", pid)


def _tmp_dir(run):
    return os.path.join(_root(run), "tmp")


def scrub(text):
    """Model-written text for the report and for the judge's saved reply: every complete
    <thinking>...</thinking> span comes out, and from an unclosed opening tag to the end
    of the text."""
    text = _THINK_SPAN.sub("", text or "")
    i = text.find("<thinking>")
    if i != -1:
        text = text[:i]
    return text


def _encodable(text):
    """Text the report's strict UTF-8 file can hold: what cannot encode comes back with
    those bytes as the replacement character, the same rule loop._safe_prompt applies to
    the prompts it writes (a --json record can carry an escaped lone surrogate -- the
    6 characters ``\\udcff`` decoded, the bytes git reads with surrogateescape -- and a
    child quoting such a path puts one in a diagnosis). Text that encodes is returned
    untouched."""
    try:
        text.encode("utf-8")
    except UnicodeEncodeError:
        return text.encode("utf-8", "surrogatepass").decode("utf-8", "replace")
    return text


def one_line(text):
    """Model-written text as ONE report line: markdown heading markers and code-fence
    lines come out, then every run of whitespace (newlines included) collapses to a
    single space, the thinking spans go, and what cannot encode as UTF-8 becomes the
    replacement character. Nothing that went in on its own line can come out as one --
    which is what keeps a model's own `##` heading or fence from reading as the
    report's structure, and keeps one odd byte from costing the run its whole report."""
    text = _HEADING_MARK.sub(" ", text or "")
    text = _FENCE_LINE.sub(" ", text)
    return _WHITESPACE.sub(" ", _encodable(scrub(text))).strip()


def judge_summary(diagnosis, cap=JUDGE_SUMMARY):
    """The diagnosis as a judge line's summary: one_line of it, cut to `cap` characters
    with a trailing "..." when it is longer."""
    text = one_line(diagnosis)
    if len(text) > cap:
        text = text[:cap - 3] + "..."
    return text


# ---------------------------------------------------------------------- full checks
def full_checks(run, wt):
    """The whole verification set in wt: every part's active judge files are restored
    there first, then the plan checklist (ids all.<n>), every part's own checks (ids
    <part>.<n>) and one test item per active judge file (ids <part>.j<n>) run in place.
    Returns (failing ids frozenset, {id: evidence + detail})."""
    wt = str(wt)
    items, ids = [], {}
    n = 0

    def add(cid, text, kind, arg):
        nonlocal n
        n += 1
        items.append(taskfile.Item(n, text, kind, arg))
        ids[n] = cid

    for c in run.plan.checklist:
        add(c.id, c.text, c.kind, c.arg)
    for part in run.plan.parts:
        store = judge.JudgeStore(_part_dir(run, part.id), part.id)
        store.restore_into(wt)
        for c in part.checks:
            add(c.id, c.text, c.kind, c.arg)
        for cid, stored in store.active():
            add(cid, "judge test %s" % cid, "test",
                "%s/%s/%s" % (judge.JUDGE_ROOT, part.id, os.path.basename(stored)))
    results = checks.run_checks(items, wt, test_cmd=run.plan.test_cmd,
                                timeout=run.knobs.check_timeout, worktree=wt)
    failing, outputs = set(), {}
    for r in results:
        cid = ids[r.index]
        if r.status != "PASS":
            failing.add(cid)
            outputs[cid] = "%s\n%s" % (r.evidence, r.detail)
    return frozenset(failing), outputs


# -------------------------------------------------------------------- owner mapping
def map_owner(plan, failing_id: str, output: str, roots: tuple = ()) -> set:
    """Who owns a failing check: a <part>.<n> or <part>.j<n> id names its part when the
    part is in the plan; all.<n> reads the owners out of the output's path-like tokens
    (every root + "/" prefix stripped first; a token still absolute, or with no owner,
    is ignored). Any other id shape maps to nobody."""
    head, _, tail = str(failing_id).rpartition(".")
    part_ids = {p.id for p in plan.parts}
    if head in part_ids:
        if tail.isdigit() or (tail.startswith("j") and tail[1:].isdigit()):
            return {head}
        return set()
    if head != "all" or not tail.isdigit():
        return set()
    prefixes = sorted({f for r in roots if str(r) for f in _root_forms(str(r))},
                      key=len, reverse=True)
    fold = (lambda x: x.lower()) if os.name == "nt" else (lambda x: x)
    owners = set()
    for tok in _WORD.findall(output or ""):
        t = tok.replace("\\", "/")         # a Windows path reads as its / form
        if "/" not in t:
            continue
        for pre in prefixes:
            if fold(t).startswith(fold(pre)):
                t = t[len(pre):]
                break
        if t.startswith("/") or t.startswith("\\"):
            continue
        # a directory token ("src/api/") names its owner too: the plan matches a bare
        # stem or a stem + "/" prefix, so the trailing slash goes before the lookup
        owner = _plan_rules.owner_of(plan, t.rstrip("/"))
        if owner:
            owners.add(owner)
    return owners


def _root_forms(root: str) -> list:
    """The spellings a root can take in tool output, each with a trailing "/": the
    path in / form and, for a Windows drive path (C:\\x or C:/x), the drive-less
    /x the token regex leaves after the colon and the Git Bash /c/x."""
    r = root.replace("\\", "/").rstrip("/")
    forms = {r}
    m = re.match(r"^([A-Za-z]):(/.*)$", r)
    if m:
        forms.add(m.group(2))
        forms.add("/" + m.group(1).lower() + m.group(2))
    return [f + "/" for f in forms if f]


# ------------------------------------------------------------------------ integrate
def _make_scratch(run, manifest=None) -> str:
    """The scratch clone the team branch is assembled in: the manifest entry first,
    then the clone itself -- the same steps integrate() takes, reused by the partial
    result of a build stop (integrate() ran no merge there)."""
    scratch = _scratch(run)
    if manifest is not None:
        manifest.add(scratch, "scratch")
    gitops.make_clone(run.git, run.repo, scratch)
    return scratch


def _part_commit_entries(run) -> list:
    """(part id, commit, clone) for every part that has a commit, in plan order --
    the material of the team branch, shared by integrate() and the partial result."""
    entries = []
    for part in run.plan.parts:
        st = run.parts.get(part.id)
        if st is not None and st.commit:
            entries.append((part.id, st.commit, st.clone))
    return entries


def _merge_part_commits(run, scratch):
    """Merge every part commit into scratch in plan order, one --no-ff merge per
    part. Returns (merged sha, None), or (None, the MergeConflict) for the caller to
    word as it likes: integrate() stops with "merge conflict: ..." and the partial
    result notes the conflict with that same prefix. A run whose parts
    committed nothing merges nothing: the base is the team branch."""
    entries = _part_commit_entries(run)
    if not entries:
        return run.git.run(scratch, "rev-parse", "HEAD"), None
    try:
        return gitops.merge_generation(run.git, scratch, entries), None
    except gitops.MergeConflict as exc:
        return None, exc


def integrate(run, manifest=None) -> str:
    """Commit every part, merge the commits into generations in a scratch clone and run
    the full check set there, repairing one owner per generation, until it is green
    ("pass", with run.final_sha set) or a stop text says why it is not. In roles mode
    the result is stacked from the parts' green commits instead (_integrate_roles)."""
    if run.knobs.roles:
        return _integrate_roles(run, manifest)
    git = run.git
    scratch = _scratch(run)
    for part in run.plan.parts:
        st = run.parts.get(part.id)
        if st is not None:
            st.commit = gitops.commit_owned(git, st.clone, part, "team: %s" % part.id)
    _make_scratch(run, manifest)
    if run.plan.setup:
        rc, _out = testrun._run(testrun.split_command(run.plan.setup), scratch,
                                run.knobs.check_timeout, "setup")
        if rc != 0:
            return "setup failed scratch"
    merged, conflict = _merge_part_commits(run, scratch)
    if conflict is not None:
        return "merge conflict: %s" % conflict
    start_head = git.run(run.repo, "rev-parse", "HEAD")
    if not hasattr(run, "repairs"):
        run.repairs = []
    repairs = 0
    prev_failing = None
    k = 0
    while True:
        k += 1
        failing, outputs = full_checks(run, scratch)
        if not failing:
            run.final_sha = merged
            return "pass"
        if repairs >= run.knobs.repair_cap:
            return "repair cap"
        if run.knobs.budget_tokens and run.tokens >= run.knobs.budget_tokens:
            return "budget"
        if run.stop_reason == "interrupted":
            return "interrupted"
        if repairs and run.knobs.wall_time and prev_failing is not None:
            if (run.clock() - run._started > run.knobs.wall_time
                    and not set(failing) < set(prev_failing)):
                return "wall time"
        roots = (scratch, os.path.realpath(scratch))
        owners = set()
        for cid in failing:
            owners |= map_owner(run.plan, cid, outputs.get(cid, ""), roots=roots)
        if not owners:
            return "integration failure maps to no part: %s" % ", ".join(sorted(failing))
        if len(owners) > 1:
            return ("integration failure maps to several parts: %s"
                    % ", ".join(sorted(owners)))
        p = next(iter(owners))
        st = run.parts[p]
        part = next(x for x in run.plan.parts if x.id == p)
        gitops.reset_to(git, st.clone, scratch, merged)
        st.base = merged
        judge.JudgeStore(_part_dir(run, p), p).restore_into(st.clone)
        joined = "\n\n".join("%s: %s" % (cid, outputs[cid]) for cid in sorted(failing))
        run.run_judge(p, joined)
        stat = git.run(scratch, "diff", "--stat", "%s..%s" % (start_head, merged))
        run.coder_turn(p, merged_stat=stat)
        sha = gitops.commit_owned(git, st.clone, part, "team: repair %s %d" % (p, k))
        if sha:
            merged = gitops.fast_forward(git, scratch, st.clone, sha)
        run.repairs.append({"generation": k, "part": p, "failing": sorted(failing),
                            "commit": sha})
        repairs += 1
        prev_failing = failing


def _run_setup(run, scratch):
    """The plan's Setup in scratch: None when there is none or it passes, else its
    output (never empty) -- the text of the failing check "setup" (spec 5.8a)."""
    if not run.plan.setup:
        return None
    rc, out = testrun._run(testrun.split_command(run.plan.setup), scratch,
                           run.knobs.check_timeout, "setup")
    if rc == 0:
        return None
    return str(out).strip() or "setup failed (exit %s)" % (rc,)


def _setup_owner(run, base, tip, scratch, needs_setup) -> str:
    """The first part, in plan order, that owns a dependency manifest or lockfile the
    stack changed against base ("" when none did)."""
    git = run.git
    names = [x for x in git.run(scratch, "-c", "core.quotePath=false", "diff-tree", "-r",
                                "--name-only", "--no-renames", "-z", base,
                                tip).split("\0") if x]
    owners = {_plan_rules.owner_of(run.plan, n) for n in names if needs_setup([n])}
    return next((p.id for p in run.plan.parts if p.id in owners), "")


def _integrate_roles(run, manifest=None) -> str:
    """Roles-mode integrate (spec 5.8): stack every part's green commit in a scratch
    clone, reset to the tip, Setup, the full checks, and the repair loop -- a repaired
    part gets a new green commit and the stack is rebuilt from scratch."""
    from lib.team import loop           # lazily: loop imports this module
    git = run.git
    scratch = _make_scratch(run, manifest)
    base = git.run(scratch, "rev-parse", "HEAD")
    tip = stack.build(run, scratch, base)
    git.run(scratch, "reset", "--hard", tip)
    # a failing Setup is the failing check "setup", never a run abort (spec 5.8a): its
    # owner is the first part whose stacked files changed a manifest or lockfile
    setup_out = _run_setup(run, scratch)
    setup_owner = (_setup_owner(run, base, tip, scratch, loop.needs_setup)
                   if setup_out is not None else "")
    start_head = git.run(run.repo, "rev-parse", "HEAD")
    if not hasattr(run, "repairs"):
        run.repairs = []
    repairs = 0
    prev_failing = None
    k = 0
    while True:
        k += 1
        if setup_out is not None:
            failing, outputs = {"setup"}, {"setup": setup_out}   # checks need Setup
        else:
            failing, outputs = full_checks(run, scratch)
        if not failing:
            run.final_sha = tip
            return "pass"
        if repairs >= run.knobs.repair_cap:
            return "repair cap"
        if run.knobs.budget_tokens and run.tokens >= run.knobs.budget_tokens:
            return "budget"
        if run.stop_reason == "interrupted":
            return "interrupted"
        if (run.knobs.budget_seconds
                and run.clock() - run._started >= run.knobs.budget_seconds):
            return "budget seconds"
        if repairs and run.knobs.wall_time and prev_failing is not None:
            if (run.clock() - run._started > run.knobs.wall_time
                    and not set(failing) < set(prev_failing)):
                return "wall time"
        roots = (scratch, os.path.realpath(scratch))
        owners = set()
        for cid in failing:
            if cid == "setup":
                owners |= {setup_owner} if setup_owner else set()
            else:
                owners |= map_owner(run.plan, cid, outputs.get(cid, ""), roots=roots)
        if not owners:
            return "integration failure maps to no part: %s" % ", ".join(sorted(failing))
        if len(owners) > 1:
            return ("integration failure maps to several parts: %s"
                    % ", ".join(sorted(owners)))
        p = next(iter(owners))
        st = run.parts[p]
        # queued peer pushes would be applied on top of the integrated tree by the
        # repair turn: the stack already holds every green part's files
        with run._lock:
            for other in run.parts.values():
                other.pending_from.clear()
                other.pending_syncs = []
        gitops.reset_to(git, st.clone, scratch, tip)
        st.base = tip
        judge.JudgeStore(_part_dir(run, p), p).restore_into(st.clone)
        joined = "\n\n".join("%s: %s" % (cid, outputs[cid]) for cid in sorted(failing))
        run.run_judge(p, joined)
        stat = git.run(scratch, "diff", "--stat", "%s..%s" % (start_head, tip))
        run.coder_turn(p, merged_stat=stat)
        idx = os.path.join(_tmp_dir(run), "idx-repair-%s-%d" % (p, k))
        os.makedirs(_tmp_dir(run), exist_ok=True)
        sha, owned = sync.green_commit(git, st.clone, tip, run.plan, p, idx)
        st.green_commit, st.green_owned_tree = sha, owned
        changed = [x for x in git.run(st.clone, "-c", "core.quotePath=false", "diff-tree",
                                      "-r", "--name-only", "--no-renames", "-z", tip,
                                      sha).split("\0") if x]
        tip = stack.build(run, scratch, base)
        git.run(scratch, "reset", "--hard", tip)
        # Setup re-runs when the repair touched a manifest, and again while it fails;
        # a failure is routed back to the part just repaired
        setup_owner = p
        if setup_out is not None or loop.needs_setup(changed):
            setup_out = _run_setup(run, scratch)
        run.repairs.append({"generation": k, "part": p, "failing": sorted(failing),
                            "commit": sha})
        repairs += 1
        prev_failing = failing


# ------------------------------------------------------------------ publish the ref
def publish_result(run, final_sha: str) -> str:
    """The verified result ref: the judge's tests commit on top of the merged code, one
    last full check, and publish() of that commit. Any source mutation by a check or a
    final failure refuses (FinishError); the user's repository only ever gains a ref."""
    git, root = run.git, _root(run)
    scratch = _scratch(run)
    tmp = _tmp_dir(run)
    os.makedirs(tmp, exist_ok=True)
    for part in run.plan.parts:
        judge.JudgeStore(_part_dir(run, part.id), part.id).restore_into(scratch)
    jroot = os.path.join(scratch, *judge.JUDGE_ROOT.split("/"))
    any_judge = False
    for _dirpath, _dirnames, filenames in os.walk(jroot):
        if filenames:
            any_judge = True
            break
    if any_judge:
        git.run(scratch, "add", "-f", "--", judge.JUDGE_ROOT)
        git.run(scratch, "-c", "commit.gpgsign=false", "commit", "--no-verify",
                "-m", "team: judge tests")
    sha = git.run(scratch, "rev-parse", "HEAD")
    head_tree = git.run(scratch, "rev-parse", "HEAD^{tree}")
    before = gitops.tree_of(git, scratch, os.path.join(tmp, "idx-publish-pre"))
    failing, _outputs = full_checks(run, scratch)
    after = gitops.tree_of(git, scratch, os.path.join(tmp, "idx-publish-post"))
    if before != head_tree or after != head_tree:
        raise FinishError("checks modified the source")
    if failing:
        raise FinishError("final verify failed: %s" % ", ".join(sorted(failing)))
    ref = gitops.publish(git, run.repo, scratch, os.path.basename(root), sha)
    run.result_sha = sha
    run.code_sha = final_sha
    return ref


# ------------------------------------------------------------- the partial result
_BUILD_STOP_PREFIXES = ("round cap", "no progress",   # a part's own stop, from build
                        "re-cut needed", "reopen cap", "debug episodes",
                        "budget seconds", "parts stopped")   # roles-mode stops
_BUILD_STOP_PLAIN = ("budget", "wall time")            # a run stop, from build
_INTEGRATE_STOPS = ("repair cap", "budget", "wall time", "budget seconds")
_INTEGRATE_STOP_PREFIXES = ("integration failure maps to no part:",
                            "integration failure maps to several parts:")
_FINAL_VERIFY_PREFIX = "final verify failed"


def _partial_kind(build_result, outcome, roles=False):
    """The kind of partial result this outcome earns -- "build" (integrate never ran:
    the scratch merge happens here) or "integrate" (the scratch clone already holds
    the merged code) -- or None when the run publishes nothing: an interrupt, any
    error stop, a merge conflict, a setup failure, a tree a check modified, or a
    pass. Roles mode alone keeps a build that ended on a part's "error <pid>" (the
    outcome is still the error and exits 8; the other parts' work is kept)."""
    if roles and outcome.startswith("error ") and outcome == build_result:
        return "build"
    if (outcome == "interrupted" or outcome.startswith("error")
            or outcome.startswith("merge conflict")
            or outcome.startswith("setup failed")
            or outcome == "checks modified the source"):
        return None
    if build_result != "ready":
        if (outcome.startswith(_BUILD_STOP_PREFIXES)
                or outcome in _BUILD_STOP_PLAIN):
            return "build"
        return None
    if outcome == "pass":
        return None
    if outcome.startswith(_FINAL_VERIFY_PREFIX):
        return "integrate"
    if (outcome.startswith(_INTEGRATE_STOP_PREFIXES)
            or outcome in _INTEGRATE_STOPS):
        return "integrate"
    return None


def _partial_message(failing) -> str:
    """The marker commit's message: the heading, a blank line, and one line per
    failing check id in sorted order -- or `failing: none` when the tree is green."""
    lines = ["failing: %s" % cid for cid in failing] or ["failing: none"]
    return "team: partial result (unverified)\n\n" + "\n".join(lines)


def _publish_partial(run, manifest, build_result, outcome) -> None:
    """Keep the work of a run that published no verified ref: the merged code plus
    one empty marker commit naming the failing checks, under <run id>-partial. A
    build-kind attempt (integrate() never ran) also runs the plan's setup in scratch
    exactly as integrate() does, after the merge and before the checks; a setup whose
    rc is not 0 means no partial at all, its note "setup failed scratch" (roles mode
    excepted, see below). Never
    verified; never changes the outcome, the ref or the exit code. (Roles mode keeps
    the stacked code of a failing scratch Setup, failing ["setup"], checks skipped.) On success stores
    run.partial_ref, run.partial_sha and run.partial_failing; every Exception the
    attempt raises -- ANY exception, not only GitError, MergeConflict or OSError --
    is the exception text as a report line ("partial result: none (<why>)") and
    nothing else. The catch is `except Exception`, not BaseException: the interrupt
    and exit signals are not Exceptions and propagate out of finish(), so a Ctrl-C
    during the attempt still ends the run as interrupted."""
    roles = run.knobs.roles
    kind = _partial_kind(build_result, outcome, roles)
    if kind is None or not (stack.deliveries(run) if roles
                            else _part_commit_entries(run)):
        return                    # an excluded outcome, or nothing was ever committed
    git = run.git
    scratch = _scratch(run)
    try:
        if kind == "build":
            # integrate never ran: build the merged tree the way it would have
            _make_scratch(run, manifest)
            if roles:
                # the parts' green commits stacked (a stopped part: its last owned
                # tree): nothing to conflict
                merged, conflict = stack.build(run, scratch), None
            else:
                merged, conflict = _merge_part_commits(run, scratch)
            if conflict is not None:
                # the same wording integrate() gives its outcome: the "merge
                # conflict: " prefix plus the exception's text, so the report reads
                # "partial result: none (merge conflict: part 'x' does not merge
                # cleanly: ...)"
                run.partial_note = "merge conflict: %s" % conflict
                return
        else:
            # the scratch clone integrate() left: repairs included, the judge's tests
            # NOT committed (a final-verify failure reaches here after publish_result
            # committed them on top, so the merged head is run.final_sha)
            merged = getattr(run, "final_sha", "") or git.run(scratch, "rev-parse",
                                                              "HEAD")
        # back onto the merged head before checking (a judge-tests commit comes off)
        # and again after it: a check that staged anything must not leak its tree
        # into the marker, which is published EMPTY on the merged code
        git.run(scratch, "reset", "--hard", merged)
        if kind == "build" and run.plan.setup:
            # the setup integrate() never got to run, in the same call it makes and
            # before the checks that need it; a failing one leaves no partial result
            rc, _out = testrun._run(testrun.split_command(run.plan.setup), scratch,
                                    run.knobs.check_timeout, "setup")
            if rc != 0 and not roles:
                run.partial_note = "setup failed scratch"
                return
            setup_failed = rc != 0
        else:
            setup_failed = False
        if setup_failed:
            # roles mode: keep the stacked code, named by the failing check "setup";
            # the checks cannot mean anything without their Setup, so they do not run
            failing = ["setup"]
        else:
            failing, _outputs = full_checks(run, scratch)
            failing = sorted(failing)
        git.run(scratch, "reset", "--hard", merged)
        git.run(scratch, "-c", "commit.gpgsign=false", "commit", "--allow-empty",
                "--no-verify", "-m", _partial_message(failing))
        sha = git.run(scratch, "rev-parse", "HEAD")
        ref = gitops.publish(git, run.repo, scratch,
                             os.path.basename(_root(run)) + "-partial", sha)
    except Exception as exc:
        # not just the git and OS errors: ANY Exception the attempt raises becomes
        # the note and nothing else. The attempt is strictly best-effort: no
        # ordinary failure inside it may stop finish() from returning the stop's
        # own outcome unchanged. BaseException subclasses that are not Exceptions
        # (KeyboardInterrupt, SystemExit) are deliberately not caught: they
        # propagate, so a Ctrl-C during the partial still ends the run as
        # interrupted instead of being filed away as a note
        run.partial_note = str(exc)
        return
    run.partial_ref = ref
    run.partial_sha = sha
    run.partial_failing = failing


# --------------------------------------------------------------------- the manifest
class Manifest:
    """What the run created, appended to <root>/manifest.jsonl as {"path", "kind"}
    lines. Call add() BEFORE creating the thing: an entry outlives a half-made path,
    and cleanup() takes every entry (and the fixed run layout) away newest-first --
    under the run root only, never through a symlink, never raising."""

    def __init__(self, root: str):
        self.root = str(root)
        self.path = os.path.join(self.root, "manifest.jsonl")
        self._entries = []
        try:
            with open(self.path, encoding="utf-8") as fh:
                for line in fh:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rec = json.loads(line)
                    except ValueError:
                        continue
                    if isinstance(rec, dict) and rec.get("path"):
                        self._entries.append((str(rec["path"]), str(rec.get("kind", ""))))
        except OSError:
            pass

    def add(self, path: str, kind: str) -> None:
        path, kind = str(path), str(kind)
        self._entries.append((path, kind))
        os.makedirs(self.root, exist_ok=True)
        with open(self.path, "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"path": path, "kind": kind}) + "\n")

    def entries(self) -> list:
        return list(self._entries)

    def _extra_targets(self):
        """Beyond the entries: the run's fixed layout, the .flock and .base files
        siblings made beside it, and any dot-template directory left under the root.
        The judge's candidate dirs (judge-cand) are part of the fixed layout: like the
        clones they are spent work, gone on a pass and kept, like everything else, for
        any other outcome."""
        out = [os.path.join(self.root, "clones"),
               os.path.join(self.root, "scratch"),
               os.path.join(self.root, "tmp"),
               os.path.join(self.root, "judge-cand")]
        for d in (self.root, os.path.join(self.root, "clones")):
            try:
                names = sorted(os.listdir(d))
            except OSError:
                names = []
            for name in names:
                if name.endswith(".flock") or name.endswith(".base"):
                    out.append(os.path.join(d, name))
        for dirpath, dirnames, _files in os.walk(self.root):
            dirnames.sort()
            for name in list(dirnames):
                if name.startswith(".") and "template" in name:
                    out.append(os.path.join(dirpath, name))
        return out

    def _remove_one(self, path, keep, errors):
        try:
            full = os.path.abspath(str(path))
            root_abs = os.path.realpath(self.root)
            for k in keep:
                kp = os.path.abspath(str(k))
                if full == kp or full.startswith(kp + os.sep):
                    return
            if not full.startswith(root_abs + os.sep):
                errors.append("refused %s: not inside the run root %s" % (path, root_abs))
                return
            if os.path.islink(full):
                os.unlink(full)
            elif os.path.isdir(full):
                gitops.rmtree(full)
            elif os.path.lexists(full):
                os.remove(full)
        except Exception as exc:
            errors.append("cleanup of %s failed: %s" % (path, exc))

    def cleanup(self, keep: tuple = ()) -> list:
        """Remove every entry (newest first) and the fixed layout; skip anything equal
        to or under a keep path, refuse anything not strictly under realpath(root),
        unlink symlinks instead of following them, and collect every error as a string
        instead of raising. Removing twice removes once."""
        errors = []
        targets = [path for path, _kind in reversed(self._entries)]
        targets += self._extra_targets()
        for path in targets:
            self._remove_one(path, keep, errors)
        return errors


# ------------------------------------------------------------------------- the report
_ROLES_CUT = 200


def _cut(text, cap=_ROLES_CUT):
    text = one_line(text)
    return text if len(text) <= cap else text[:cap - 3] + "..."


def _roles_lines(run):
    """The ## Roles section of a role-team run (spec 5.9), one block per part: how its
    state moved, the auditor's record (the findings a part went green over, scrubbed and
    cut), each debugger episode and whether the next round fixed its checks, the rescue,
    the syncs, and why a stopped part stopped. Counts and harness words only -- no
    diagnosis text ever."""
    audits = list(getattr(run, "audits", []))
    accepted = list(getattr(run, "accepted_over_audit", []))
    debug = list(getattr(run, "debug_runs", []))
    rescues = list(getattr(run, "rescue_runs", []))
    lines = ["## Roles", ""]
    for part in run.plan.parts:
        pid = part.id
        st = run.parts.get(pid)
        if st is None:
            lines.append("- %s: not built" % pid)
            continue
        hist = st.__dict__.get("state_history", []) if hasattr(st, "__dict__") else []
        lines.append("- %s: %s%s" % (pid, getattr(st, "state", "open"),
                                      "; history: " + " > ".join(hist) if hist else ""))
        if st.stopped:
            lines.append("  - stopped: %s" % _cut(st.stopped))
        mine = [a for a in audits if a["part"] == pid]
        count = lambda v: sum(1 for a in mine if a["verdict"] == v            # noqa: E731
                              and not a.get("accepted_over"))
        over = [a for a in accepted if a["part"] == pid]
        lines.append("  - audits: %d (signoff %d, findings %d, accepted over audit %d, "
                     "skipped %d)" % (len(mine), count("signoff"), count("findings"),
                                      len(over), count("skipped")))
        for a in over:
            for f in a.get("findings", []):
                lines.append("  - accepted over audit (round %s): %s"
                             % (a.get("round", ""), _cut(f)))
        eps = [d for d in debug if d["part"] == pid]
        lines.append("  - debugger episodes: %d" % len(eps))
        for d in eps:
            fixed = d.get("fixed")
            lines.append("  - episode %s: %s" % (
                d.get("n", ""),
                "the next round fixed the checks" if fixed
                else "the checks still failed next round" if fixed is False
                else "no round followed"))
        res = [r for r in rescues if r["part"] == pid]
        if res:
            kind = res[-1]["kind"]
            lines.append("  - rescue: %s" % (
                "recut" if kind == "recut"
                else "guidance" if res[-1]["text"] else "no guidance"))
        else:
            lines.append("  - rescue: %s" % ("used" if getattr(st, "rescued", False)
                                             else "none"))
        lines.append("  - syncs: %d in, %d out, %d reopens by sync, %d reopens in all"
                     % (getattr(st, "syncs_in", 0), getattr(st, "syncs_out", 0),
                        getattr(st, "sync_reopens", 0), getattr(st, "reopens", 0)))
        if getattr(st, "setup_failed", ""):
            lines.append("  - the last Setup re-run failed")
    lines.append("")
    return lines


def _report_lines(run, outcome, ref, errors):
    run_id = os.path.basename(_root(run))
    # the outcome and a part's stop text are harness-made, but a git failure carries its
    # stderr in them: one_line keeps both to the one line the report's shape depends on
    lines = ["# Team run %s" % run_id, "", "stop: %s" % one_line(outcome), ""]

    lines += ["## Result", ""]
    if ref:
        result_sha = getattr(run, "result_sha", "")
        code_sha = getattr(run, "code_sha", "")
        lines.append("- ref: %s" % ref)
        lines.append("- published commit: %s" % (result_sha or "-"))
        if code_sha and result_sha and code_sha != result_sha:
            lines.append("- code commit: %s, judge-tests commit on top: %s"
                         % (code_sha, result_sha))
        else:
            lines.append("- code commit: %s (no judge tests to commit)" % (code_sha or "-"))
    else:
        partial_ref = getattr(run, "partial_ref", "")
        if partial_ref:
            # the kept work of a stopped run: merged, published, never verified
            lines.append("- partial ref: %s (unverified)" % partial_ref)
            lines.append("- partial commit: %s" % (getattr(run, "partial_sha", "") or "-"))
            failing = getattr(run, "partial_failing", None) or []
            lines.append("- failing checks: %s" % (", ".join(failing) or "none"))
        else:
            lines.append("no result branch")
            note = getattr(run, "partial_note", "")
            if note:
                lines.append("partial result: none (%s)" % one_line(note))
    lines.append("")

    lines += ["## Parts", ""]
    interrupted = outcome == "interrupted"
    for part in run.plan.parts:
        st = run.parts.get(part.id)
        if st is None:
            lines.append("- %s: not built" % part.id)
            continue
        line = "- %s: %s, %d rounds, stop: %s" % (
            part.id, "ready" if st.ready else "open", st.round,
            one_line(st.stopped) or "-")
        if os.path.isdir(str(st.clone)):
            line += ", clone: %s" % st.clone
            if interrupted:
                line += ", unverified"
        lines.append(line)
    lines.append("")

    lines += ["## Gap list", ""]
    gaps = []
    for part in run.plan.parts:
        st = run.parts.get(part.id)
        if st is not None and st.failing:
            gaps.append("- %s failing at the end: %s"
                        % (part.id, ", ".join(sorted(st.failing))))
    for req in run.requests_log:
        gaps.append("- request from %s for %s (%s): %s"
                    % (one_line(req.get("from_part", "")),
                       one_line(req.get("path", "")),
                       one_line(req.get("change", "")),
                       one_line(req.get("disposition", ""))))
    for part in run.plan.parts:
        store = judge.JudgeStore(_part_dir(run, part.id), part.id)
        if not store.active():
            gaps.append("- part %s has no admitted judge tests" % part.id)
    for d in run.dropped:
        gaps.append("- dropped %s (part %s, round %s) as disputed: %s"
                    % (d.get("check_id", ""), d.get("part", ""), d.get("round", ""),
                       one_line(d.get("output", ""))))
    for e in run.escalations:
        gaps.append("- two-strike on %s (part %s): %s"
                    % (e.get("check_id", ""), e.get("part", ""),
                       " | ".join(one_line(x) for x in e.get("diagnoses", []))))
    lines += gaps or ["none"]
    lines.append("")

    # one line per hand-over: the owner's files the harness copied into a requester's
    # clone (the merge gets them from the owner; the copy only feeds the requester)
    lines += ["## Hand-overs", ""]
    hlines = []
    for h in getattr(run, "handovers", []):
        hlines.append("- %s -> %s (owner round %d): %d files"
                      % (one_line(str(h.get("owner", ""))), one_line(str(h.get("to", ""))),
                         int(h.get("round", 0) or 0), len(h.get("paths") or [])))
    lines += hlines or ["none"]
    lines.append("")

    # one line per judge run: the whole reply (many lines, its own headings and fences)
    # stays out of the report and lands beside the prompt as reply.md, which the line
    # points at. The admission lines that came from this turn ride under it exactly as
    # they were -- scrubbed text, not collapsed.
    lines += ["## Judge", ""]
    jlines = []
    for jr in run.judge_runs:
        pid, n = jr.get("part", ""), jr.get("n", "")
        line = "- %s judge %s: %s (reply: parts/%s/judge/%s/reply.md)" % (
            pid, n, judge_summary(jr.get("diagnosis", "")), pid, n)
        jlines.append(_WHITESPACE.sub(" ", line))
        for a in jr.get("admissions", []):
            why = scrub(a.why)
            extra = " (exit-code only)" if a.exit_code_only else ""
            jlines.append("  - admission %s: %s%s" % (a.check_id or "-", why, extra))
    lines += jlines or ["none"]
    lines.append("")

    if run.knobs.roles:
        lines += _roles_lines(run)

    lines += ["## Questions to Claude", ""]
    qlines = []
    for q in getattr(getattr(run, "relay", None), "questions", None) or []:
        verdict = ("admitted" if q.get("admitted")
                   else "refused: %s" % (one_line(q.get("why")) or "?"))
        qlines.append("- %s: %s (%s)"
                      % (one_line(str(q.get("asker") or "")),
                         one_line(str(q.get("text") or "")), verdict))
    lines += qlines or ["none"]
    lines.append("")

    lines += ["## Repairs", ""]
    rlines = []
    for rep in getattr(run, "repairs", []):
        rlines.append("- generation %s: part %s, failing: %s, commit: %s"
                      % (rep.get("generation"), rep.get("part"),
                         ", ".join(rep.get("failing", [])) or "none",
                         rep.get("commit") or "(nothing committed)"))
    lines += rlines or ["none"]
    lines.append("")

    lines += ["## Tokens", ""]
    used = int(run.tokens or 0)
    cache = int(run.cache_read or 0)
    budget = int(run.knobs.budget_tokens or 0)
    denom = used + cache
    share = (100.0 * cache / denom) if denom else 0.0
    lines.append("- tokens used (input + output): %d" % used)
    lines.append("- cached-read tokens: %d" % cache)
    lines.append("- cached share of input + cached reads: %.1f%%" % share)
    lines.append("- budget: %s" % ("off" if not budget else budget))
    if budget and used > budget:
        lines.append("- overshoot: %d" % (used - budget))
    lines.append("The budget counts input + output tokens.")
    lines.append("")

    lines += ["## Fresh sessions", ""]
    flines = []
    for f in run.fresh_starts:
        flines.append("- %s part %s round %s: %s"
                      % (f.get("role", ""), f.get("part", ""),
                         f.get("round", ""), f.get("reason", "")))
    lines += flines or ["none"]
    lines.append("")

    lines += ["## Cleanup errors", ""]
    lines += ["- %s" % one_line(e) for e in errors] or ["none"]
    lines.append("")
    return lines


def write_report(run, *, outcome: str, ref: str, errors: list) -> str:
    """<root>/report.md: the outcome, the result, every part, what was left open, one
    line per judge turn (its whole reply left to reply.md beside its prompt), the
    repairs, the tokens, the fresh sessions and the cleanup errors. Free text enters
    scrubbed of any thinking span and collapsed onto one line, so the report's own
    headings are the only lines that start with `#`; a plain outcome keeps the exact
    shape (`stop: pass`) that cli._report_says_pass reads back."""
    path = os.path.join(_root(run), "report.md")
    text = "\n".join(_report_lines(run, outcome, ref, errors or []))
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text + "\n")
    return path


# ------------------------------------------------------------------------------ finish
def finish(run, build_result: str, manifest) -> tuple:
    """The run's last act: commit the parts (tagging a stopped one's work), merge and
    verify through integrate, publish the ref on a pass, keep the merged code on a
    <run id>-partial ref when a stop published nothing instead, clean up under the
    root only after a successful publish, and always write the report last. Returns
    (outcome, ref or "", report path); a partial run returns "" as its ref."""
    errors = []
    ref = ""
    outcome = build_result
    run.partial_ref = ""
    run.partial_sha = ""
    run.partial_failing = []
    run.partial_note = ""
    if build_result != "ready":
        # roles mode reads green commits at the stack; a live tree is never committed
        for part in ([] if run.knobs.roles else run.plan.parts):
            st = run.parts.get(part.id)
            if st is None:
                continue
            try:
                sha = gitops.commit_owned(run.git, st.clone, part,
                                          "team: %s (stopped)" % part.id)
                if sha:
                    st.commit = sha
            except Exception as exc:
                errors.append("commit of part %s failed: %s" % (part.id, exc))
    else:
        outcome = integrate(run, manifest)
        if outcome == "pass":
            try:
                ref = publish_result(run, run.final_sha)
            except FinishError as exc:
                outcome = str(exc)
                ref = ""
            if ref:
                keep = tuple(os.path.join(_root(run), name) for name in
                             ("report.md", "plan.md", "state.json", "logs", "parts"))
                errors += manifest.cleanup(keep=keep)
    if not ref:
        _publish_partial(run, manifest, build_result, outcome)
    report_path = write_report(run, outcome=outcome, ref=ref, errors=errors)
    return (outcome, ref or "", report_path)
