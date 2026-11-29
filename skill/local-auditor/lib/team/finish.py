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
import shutil

from lib import checks, taskfile, testrun
from lib.team import gitops, judge
from lib.team import plan as _plan_rules

_WORD = re.compile(r"[\w.+\-~/]+")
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
    prefixes = []
    for r in roots:
        r = str(r)
        if r:
            prefixes.append(r.rstrip("/\\") + os.sep)
    owners = set()
    for tok in _WORD.findall(output or ""):
        if "/" not in tok:
            continue
        t = tok
        for pre in prefixes:
            if t.startswith(pre):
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


# ------------------------------------------------------------------------ integrate
def integrate(run, manifest=None) -> str:
    """Commit every part, merge the commits into generations in a scratch clone and run
    the full check set there, repairing one owner per generation, until it is green
    ("pass", with run.final_sha set) or a stop text says why it is not."""
    git, root = run.git, _root(run)
    scratch = _scratch(run)
    for part in run.plan.parts:
        st = run.parts.get(part.id)
        if st is not None:
            st.commit = gitops.commit_owned(git, st.clone, part, "team: %s" % part.id)
    if manifest is not None:
        manifest.add(scratch, "scratch")
    gitops.make_clone(git, run.repo, scratch)
    if run.plan.setup:
        rc, _out = testrun._run(testrun.split_command(run.plan.setup), scratch,
                                run.knobs.check_timeout, "setup")
        if rc != 0:
            return "setup failed scratch"
    entries = []
    for part in run.plan.parts:
        st = run.parts.get(part.id)
        if st is not None and st.commit:
            entries.append((part.id, st.commit, st.clone))
    if entries:
        try:
            merged = gitops.merge_generation(git, scratch, entries)
        except gitops.MergeConflict as exc:
            return "merge conflict: %s" % exc
    else:
        merged = git.run(scratch, "rev-parse", "HEAD")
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
            clock = getattr(run, "clock", None)
            started = getattr(run, "_started", None)
            if clock is not None and started is not None:
                if (clock() - started > run.knobs.wall_time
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
                shutil.rmtree(full)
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
        lines.append("no result branch")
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
    verify through integrate, publish the ref on a pass, clean up under the root only
    after a successful publish, and always write the report last. Returns
    (outcome, ref or "", report path)."""
    errors = []
    ref = ""
    outcome = build_result
    if build_result != "ready":
        for part in run.plan.parts:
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
    report_path = write_report(run, outcome=outcome, ref=ref, errors=errors)
    return (outcome, ref or "", report_path)
