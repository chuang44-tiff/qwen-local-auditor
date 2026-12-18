"""Judge-written test files: admitted only when they FAIL first, stored per part, restored into clones.

A judge writes tests the build team must run -- but a test that passes against the
unmodified base proves nothing, so the gate at the door is the FIRST run's failure.
Under pytest the junit report decides: at least one `<testcase>` with a `<failure>`
child, no `<testcase>` with an `<error>` child, and no collection errors (the
testsuite `errors` attribute is 0). A missing or unparsable report is an error, an
all-passing run is refused, skips alone are refused, a timeout is refused. Without
pytest there is no report to read and the exit code carries the whole verdict: rc 1
exactly is the failing run (`exit_code_only=True` on the Admission), rc 0 passed,
anything else errored.

Everything admitted lives in the store under <part_dir>/judge/store/ (the bytes, plus
index.json written atomically -- a tmp file and os.replace -- holding the active
entries as check_id / stored file name / sha256, the hashes of dropped files, and the
next number). The index is what a fresh JudgeStore reads back, so admissions survive a
process restart. Numbers never come back: staging a candidate spends its number
(whether the candidate is admitted or refused), a dropped one stays spent with it,
and a file whose bytes match something dropped or already active is never
admitted again for the part. restore_into() puts the active files into a clone's
reserved tests/judge/<part_id>/ WHOLESALE -- the directory is rebuilt, so anything
else that sat there (a part's stray edit, a stale round's leftover) is gone.

admit() is the gate itself. It walks cand_dir and keeps only plain files directly
under tests/judge/<part_id>/ (named test_*.py when the command is pytest); everything
else it sees is reported with why "bad name" and never run. Surviving candidates are
staged ONE at a time at tests/judge/<part_id>/test_<stem>_j<n>.py in the clone (the
name judge_file_name builds, <stem> the part id with "-" written as "_", so two parts
never hand the merged tree two files of one basename) -- with the
already-active files restored beside them, and nothing else -- run through
testrun._run with the label "judge", then either recorded in the store and left in
place, or deleted from the clone again.

Before a number is spent or anything is staged, meta_reason() reads the candidate's
bytes: a "test" that inspects other judge tests, the candidate dir or a machine path
tests the harness, not the part, so it is refused at the door -- no number, no
staging, no run -- and its hash is recorded like a dropped test's, keeping the same
bytes out of the docket for good.
"""
from __future__ import annotations

import ast
import contextlib
import fnmatch
import hashlib
import json
import os
import re
import shutil
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from lib import testrun
from lib.team import gitops

JUDGE_ROOT = "tests/judge"
BAD_NAME = "bad name"
META_REFUSED = ("refused: a judge test must exercise the part's code, "
                "not other tests or the harness")

# a judge test file or the glob of them, in either spelling: the current
# test_<stem>_j<n>.py ("test_", a stem of word and glob characters, then "_j") and the
# old test_j<n>.py an earlier run's index may still name -- either way the number or a
# glob character follows the j. The stem is a BOUNDED stretch of characters: a legal
# part id is at most 24 of them, and an unbounded quantifier here would make the scan
# quadratic in a call no timeout covers (admit runs it per candidate, before the judge
# run's own timeout exists). It cannot swallow the separator either, so an ordinary name
# that merely carries a j (test_obj1, test_inj2, test_project_jobs, test_major_json)
# stays out of the refusal.
_META_TEST_RE = re.compile(r"test_[\w*?\[\]-]{0,32}_j[\d*?\[]|test_j[\d*?\[]")
# a machine path as it sits inside a string literal (or anywhere, when the file
# does not parse and ast cannot tell literals from comments)
_MACHINE_PATH_RE = re.compile(r"/home/|/Users/|[A-Za-z]:\\")


@dataclass(frozen=True)
class Admission:
    check_id: str        # "<part>.j<n>" when admitted, "" otherwise
    file: str            # the candidate's path relative to cand_dir
    admitted: bool
    why: str
    exit_code_only: bool


def is_pytest(test_cmd: str) -> bool:
    """True when the split argv has a "pytest" token or the pair "-m", "pytest".
    A bare word is pytest only as itself ("pytest"); a PATH counts when it ends in
    pytest, so .venv/bin/pytest and bin/my_pytest are pytest -- while the bare
    program notpytest is not (a runner whose name only ENDS in the word must be
    judged on its exit code, not on a junit report it will never write)."""
    try:
        argv = testrun.split_command(test_cmd)
    except ValueError:
        return False
    for i, tok in enumerate(argv):
        path = tok.replace("\\", "/")
        if path == "pytest" or ("/" in path
                                and path.rstrip("/").split("/")[-1].endswith("pytest")):
            return True
        if tok == "-m" and i + 1 < len(argv) and argv[i + 1] == "pytest":
            return True
    return False


def judge_file_name(part_id: str, n: int) -> str:
    """The name a part's <n>th judge test is staged and stored under:
    test_<stem>_j<n>.py, <stem> the part id with every "-" written as "_" (part ids
    match ^[a-z][a-z0-9-]{0,23}$, so the map is one-to-one and the name is stable
    across a reload). The name carries the part because the merged tree holds every
    part's judge files side by side: two parts that both admit a first judge test as
    test_j1.py make pytest's default import mode stop the whole collection with
    "import file mismatch" -- which no part owns and integrate() throws away."""
    return "test_%s_j%d.py" % (str(part_id).replace("-", "_"), n)


class JudgeStore:
    """The per-part store of admitted judge files: one copy of the bytes under
    <part_dir>/judge/store/, and the index that orders and numbers them."""

    def __init__(self, part_dir: str, part_id: str):
        self.part_dir = str(part_dir)
        self.part_id = str(part_id)
        self.store_dir = os.path.join(self.part_dir, "judge", "store")
        self.index_path = os.path.join(self.store_dir, "index.json")
        self._index = self._load()

    def _load(self):
        """The index from disk; a missing or unreadable one is a fresh part (no
        admissions can have been recorded and lost silently: _save is atomic)."""
        try:
            with open(self.index_path, encoding="utf-8") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            data = {}
        if not isinstance(data, dict):
            data = {}
        active = [e for e in data.get("active", []) if isinstance(e, dict)
                  and e.get("check_id") and e.get("file") and e.get("sha256")]
        dropped = [h for h in data.get("dropped", []) if isinstance(h, str)]
        disputed = [c for c in data.get("disputed", []) if isinstance(c, str)]
        try:
            nxt = int(data.get("next", 1))
        except (TypeError, ValueError):
            nxt = 1
        return {"next": max(nxt, 1), "dropped": dropped, "active": active,
                "disputed": disputed}

    def _save(self):
        """The index, atomically: written to a tmp file in the same directory and
        os.replace'd over. A kill mid-write costs the writer, never the index."""
        os.makedirs(self.store_dir, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.store_dir, prefix="index.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(self._index, fh)
            os.replace(tmp, self.index_path)
        except BaseException:
            with contextlib.suppress(OSError):
                os.remove(tmp)
            raise

    def active(self) -> list:
        """[(check_id, stored file path)] in admission order."""
        return [(e["check_id"], os.path.join(self.store_dir, e["file"]))
                for e in self._index["active"]]

    def known(self, sha256: str) -> bool:
        """True when these bytes are active now or were dropped once: either way the
        part has already been judged by them."""
        if sha256 in self._index["dropped"]:
            return True
        return any(e["sha256"] == sha256 for e in self._index["active"])

    def refuse(self, sha256: str) -> None:
        """A candidate refused at the door before it was ever run: its hash is
        recorded the way a dropped test's is, so these bytes never come back to the
        gate -- and they spent no number and staged nothing on the way out."""
        if sha256 not in self._index["dropped"]:
            self._index["dropped"].append(sha256)
        self._save()

    def disputed(self) -> list:
        """The check_ids of tests this store admitted and later dropped, in the
        order they went. The index keeps the ids but not the reasons: a drop's `why`
        is the caller's log line, not a fact the gate needs (see drop)."""
        return list(self._index["disputed"])

    def take_number(self) -> int:
        """The next number, CONSUMED: whoever stages a candidate at
        test_<stem>_j<n>.py spends n there and then, whether or not the candidate is
        admitted. Numbers never come back -- not after a refusal, not after a drop."""
        n = self._index["next"]
        self._index["next"] = n + 1
        self._save()
        return n

    def _spend(self, n: int):
        if n >= self._index["next"]:
            self._index["next"] = n + 1
        self._save()

    def record(self, n: int, name: str, sha256: str, data: bytes) -> str:
        """Admission: the bytes go into the store under the name the caller built with
        judge_file_name (an older run's index may still hold a bare test_j<n>.py, and
        restore_into keeps honouring whatever `file` records), the entry goes active
        (in admission order), and the number is spent. Returns the check_id."""
        os.makedirs(self.store_dir, exist_ok=True)
        with open(os.path.join(self.store_dir, name), "wb") as fh:
            fh.write(data)
        check_id = "%s.j%d" % (self.part_id, n)
        self._index["active"].append({"check_id": check_id, "file": name, "sha256": sha256})
        self._spend(n)
        return check_id

    def drop(self, check_id: str, why: str) -> None:
        """Retire an admission: out of active, its hash recorded so the same bytes are
        never admitted again for this part, its id recorded as disputed (a later
        judge prompt names what went), its number spent as surely as if it had
        stayed. `why` is the caller's reason, for the caller's log: the index keeps
        only the facts the gate needs (see _load)."""
        for i, entry in enumerate(self._index["active"]):
            if entry["check_id"] != check_id:
                continue
            self._index["active"].pop(i)
            if entry["sha256"] not in self._index["dropped"]:
                self._index["dropped"].append(entry["sha256"])
            if check_id not in self._index["disputed"]:
                self._index["disputed"].append(check_id)
            with contextlib.suppress(OSError):
                os.remove(os.path.join(self.store_dir, entry["file"]))
            self._spend(_number(check_id))
            return

    def restore_into(self, clone: str) -> None:
        """<clone>/tests/judge/<part_id>/ holds exactly the active files, each under the
        name its own index entry records (the part-carried name judge_file_name built at
        admission; the bare test_j<n>.py an older run's index may still name), and
        nothing else: the directory is rebuilt from the store, not merged with it -- a
        stale file that sat there is deleted, never kept."""
        target = os.path.join(str(clone), *JUDGE_ROOT.split("/"), self.part_id)
        if os.path.islink(target):
            os.unlink(target)
        elif os.path.isdir(target):
            gitops.rmtree(target)
        elif os.path.exists(target):
            os.remove(target)
        os.makedirs(target, exist_ok=True)
        for entry in self._index["active"]:
            shutil.copyfile(os.path.join(self.store_dir, entry["file"]),
                            os.path.join(target, entry["file"]))


def _number(check_id: str) -> int:
    """The number out of a "<part>.j<n>" check_id; 0 when it is not one (an unknown
    id cannot spend a real number)."""
    head, _, tail = check_id.rpartition(".j")
    if not head:
        return 0
    try:
        return int(tail)
    except ValueError:
        return 0


def _all_files(root: str) -> list:
    """Every file under root as posix-style paths relative to it, in filename order."""
    out = []
    for dirpath, dirnames, filenames in os.walk(str(root)):
        dirnames.sort()
        for name in filenames:
            rel = os.path.relpath(os.path.join(dirpath, name), str(root))
            out.append(rel.replace(os.sep, "/").replace("\\", "/"))
    return sorted(out)


def _is_candidate(rel: str, part_id: str, pytest_cmd: bool) -> bool:
    """A plain file DIRECTLY under tests/judge/<part_id>/ -- and, when the command is
    pytest, collectable by it: named test_*.py. Anything else the judge left in
    cand_dir is not a candidate; the caller reports it."""
    prefix = "%s/%s/" % (JUDGE_ROOT, part_id)
    if not rel.startswith(prefix):
        return False
    name = rel[len(prefix):]
    if not name or "/" in name:
        return False
    return not pytest_cmd or fnmatch.fnmatchcase(name, "test_*.py")


def _path_forms(path: str) -> list:
    """The path and its realpath, each with forward slashes, for text matching (an
    empty path has no form: realpath of "" would name the process's own cwd)."""
    forms = []
    given = str(path)
    if given:
        for p in (given, os.path.realpath(given)):
            p = p.replace("\\", "/")
            if p and p not in forms:
                forms.append(p)
    return forms


def meta_reason(data: bytes, clone: str, cand_dir: str) -> str:
    """Why these candidate bytes test the harness instead of the part -- "" when the
    candidate is acceptable, else a short reason naming the first thing found. A
    judge test that reads sibling test_<stem>_j*.py files (or the old test_j*.py),
    globs tests/judge/, names the candidate dir or hard-codes a checkout or machine
    path spirals into tests about its own earlier tests; it is refused before it is
    run. String literals are read with ast when the file parses; a file that does not
    parse is searched as text (there is no comment in it to spare)."""
    text = data.decode("utf-8", errors="replace")
    m = _META_TEST_RE.search(text)
    if m:
        return "names a judge test file (%s)" % m.group(0)
    for needle in ("tests/judge", "tests\\judge", "judge-cand"):
        if needle in text:
            return "refers to the judge's own files (%s)" % needle
    run_root = os.path.dirname(os.path.dirname(str(clone)))
    for what, path in (("the clone", clone), ("the candidate dir", cand_dir),
                       ("the run root", run_root)):
        for form in _path_forms(path):
            if form in text:
                return "hard-codes %s's absolute path" % what
    try:
        tree = ast.parse(text)
    except (SyntaxError, ValueError):
        literals = text
    else:
        literals = "\n".join(node.value for node in ast.walk(tree)
                             if isinstance(node, ast.Constant)
                             and isinstance(node.value, str))
    m = _MACHINE_PATH_RE.search(literals)
    if m:
        return "hard-codes a machine path (%s)" % m.group(0)
    return ""


def _verdict_pytest(rc, xml_path: str):
    """(admitted, why) for a pytest run: the junit report holds the verdict, not the
    exit code -- qwen-style runners collapse every nonzero rc into one failure."""
    if rc is None:
        return False, "timeout: the judge run did not finish in time"
    try:
        root = ET.parse(xml_path).getroot()
    except (OSError, ET.ParseError, ValueError):
        return False, "error: no readable junit xml from the run"
    cases = list(root.iter("testcase"))
    for el in root.iter():
        value = el.get("errors")
        if value not in (None, "0"):
            try:
                broken = int(value) != 0
            except ValueError:
                broken = True
            if broken:
                return False, "error: the suite reported errors=%s (collection error)" % value
    if any(c.find("error") is not None for c in cases):
        return False, "error: a testcase errored (collection or setup failure)"
    failed = [c for c in cases if c.find("failure") is not None]
    if failed:
        return True, "%d failing testcase(s): it fails before the work" % len(failed)
    if not cases:
        return False, "error: the junit xml holds no testcase at all"
    if any(c.find("skipped") is None for c in cases):
        return False, "the candidate passed: a test must fail before it is admitted"
    return False, "skipped only: %d testcase(s), none ever ran" % len(cases)


def _verdict_rc(rc):
    """(admitted, why) for a non-pytest command: the exit code is all there is."""
    if rc is None:
        return False, "timeout: the judge run did not finish in time"
    if rc == 1:
        return True, "exit 1: the check fails before the work"
    if rc == 0:
        return False, "the candidate passed: a test must fail before it is admitted"
    return False, "error: the check exited %d" % rc


def _admit_one(store: JudgeStore, clone: str, cand_dir: str, rel: str,
               test_cmd: str, timeout: int, tmp_dir: str, pytest_cmd: bool) -> Admission:
    """Hash-check, meta-check, stage alone, run, judge, and either record (leaving
    the file in place in the clone) or delete it again."""
    full = os.path.join(str(cand_dir), *rel.split("/"))
    try:
        with open(full, "rb") as fh:
            data = fh.read()
    except OSError as exc:
        return Admission("", rel, False, "error: cannot read the candidate: %s" % exc, False)
    sha = hashlib.sha256(data).hexdigest()
    if store.known(sha):
        return Admission("", rel, False, "already admitted or dropped: the same bytes "
                                         "are never judged twice", False)
    reason = meta_reason(data, clone, cand_dir)
    if reason:
        # a test about the harness, not the part: refused at the door, no number
        # spent, nothing staged, nothing run -- hash recorded like a dropped test's
        store.refuse(sha)
        return Admission("", rel, False, META_REFUSED + ": " + reason, False)
    n = store.take_number()
    name = judge_file_name(store.part_id, n)
    staged_rel = "%s/%s/%s" % (JUDGE_ROOT, store.part_id, name)
    staged_full = os.path.join(str(clone), *staged_rel.split("/"))
    store.restore_into(clone)
    os.makedirs(os.path.dirname(staged_full), exist_ok=True)
    with open(staged_full, "wb") as fh:
        fh.write(data)
    xml_path = ""
    extra = []
    if pytest_cmd:
        os.makedirs(str(tmp_dir), exist_ok=True)
        xml_path = os.path.join(str(tmp_dir), "judge-%s-%d.xml" % (sha[:12], n))
        with contextlib.suppress(OSError):
            os.remove(xml_path)              # fresh: a half-written report cannot lie
        extra = ["--junitxml=" + xml_path]
    try:
        argv = testrun.build_argv(test_cmd, [staged_rel]) + extra
    except ValueError as exc:
        # A command that cannot even be split (empty, an unterminated quote) runs
        # nothing: the candidate gets an error verdict, the clone keeps no staged
        # debris, and admit still answers per candidate. The number stays spent --
        # staging already consumed it, and spent numbers never come back.
        with contextlib.suppress(OSError):
            os.remove(staged_full)
        return Admission("", rel, False,
                         "error: the test command cannot be built: %s" % exc, False)
    rc, _out = testrun._run(argv, str(clone), timeout, "judge")
    admitted, why = _verdict_pytest(rc, xml_path) if pytest_cmd else _verdict_rc(rc)
    if admitted:
        check_id = store.record(n, name, sha, data)
        return Admission(check_id, rel, True, why, not pytest_cmd)
    with contextlib.suppress(OSError):
        os.remove(staged_full)               # refused: nothing of it stays in the clone
    return Admission("", rel, False, why, False)


OVER_CAP = "over the admission cap"


def admit(store: JudgeStore, clone: str, cand_dir: str, test_cmd: str,
          timeout: int, tmp_dir: str, max_admit: int = 0) -> list:
    """Judge every candidate under cand_dir: one Admission per file seen, filename
    order -- everything that is not a candidate first out of the running with why
    "bad name", the rest hashed against the store and staged one at a time.
    max_admit > 0 stops admitting once that many were admitted: the later candidates
    come back refused (OVER_CAP) without being run. 0 = no cap."""
    pytest_cmd = is_pytest(test_cmd)
    out = []
    admitted = 0
    for rel in _all_files(cand_dir):
        if not _is_candidate(rel, store.part_id, pytest_cmd):
            out.append(Admission("", rel, False, BAD_NAME, False))
            continue
        if max_admit and admitted >= max_admit:
            out.append(Admission("", rel, False, OVER_CAP, False))
            continue
        out.append(_admit_one(store, clone, cand_dir, rel, test_cmd, timeout,
                              tmp_dir, pytest_cmd))
        admitted += 1 if out[-1].admitted else 0
    return out
