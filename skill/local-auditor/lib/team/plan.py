"""The build-team plan file: one goal, one test command, and the parts a team splits it into.

A plan reads as sections:

    # Goal / # Setup / # Test command / # Checklist, then one block per part:
    # Part: <id>
    Owns: <path>, <path>, ...
    Provides: <free text>        (optional)
    Consumes: <free text>        (optional)

    <description>

    ## Checks
    <checklist lines>

Checklist lines have the exact shape taskfile.parse takes, and the whole block goes
through it: the plan and its parts are checked by the same grammar a task file uses.
This module only parses and validates the text; running anything lives elsewhere.
"""
from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import tempfile
from dataclasses import dataclass
from fnmatch import fnmatchcase

from lib import taskfile

PART_ID = re.compile(r"^[a-z][a-z0-9-]{0,23}$")
_OWNED_CHARS = "*?[](),"
PROTECTED_CONFIG = ("conftest.py", "pytest.ini", "setup.cfg", "tox.ini", "pyproject.toml")
RESERVED = "tests/judge/"
_TEST_BASENAMES = ("test_*.py", "*_test.py", "*_test.go", "*.test.*", "*.spec.*")
_SECTIONS = ("# Goal", "# Setup", "# Test command", "# Checklist")
_CHECKS_HEADING = "## Checks"


class PlanError(ValueError):
    """The text does not read as a plan, or the plan cannot be run against this repo."""


@dataclass(frozen=True)
class Check:
    id: str
    text: str
    kind: str
    arg: str


@dataclass(frozen=True)
class Part:
    id: str
    owns: tuple
    provides: str
    consumes: str
    description: str
    checks: tuple


@dataclass(frozen=True)
class Plan:
    goal: str
    setup: str
    test_cmd: str
    checklist: tuple
    parts: tuple
    text: str


def parse_plan(text: str) -> Plan:
    """Read a plan file into a Plan, or raise PlanError. The structural rules -- exact
    headings, the checklist grammar, the command lines, the part ids, the owned paths
    and the overlap between them -- all live here; validate() adds what only the repo
    can answer."""
    norm = text.replace("\r\n", "\n").replace("\r", "\n")
    seen = {}
    parts = []
    for heading, body in _blocks(norm):
        key = heading.strip()
        if key in _SECTIONS:
            if key in seen:
                raise PlanError("duplicate section %r" % key)
            if any(line.strip() == _CHECKS_HEADING and not f
                   for line, f in zip(body, _in_fence(body))):
                raise PlanError("'%s' outside a '# Part:' section" % _CHECKS_HEADING)
            seen[key] = body
        elif key == "# Part:" or key.startswith("# Part: "):
            # exact heading text: '# Part:api' (no space) is not a heading the grammar knows
            pid = key[len("# Part:"):].strip()
            if not PART_ID.match(pid):
                raise PlanError("bad part id %r (expected lowercase, letters/digits/-, "
                                "up to 24 chars)" % pid)
            if any(pid == done[0] for done in parts):
                raise PlanError("duplicate part id %r" % pid)
            parts.append((pid, body))
        else:
            raise PlanError("unknown section heading %r (expected one of %s)"
                            % (heading.strip(), ", ".join(_SECTIONS + ("# Part: <id>",))))
    for key in ("# Goal", "# Test command", "# Checklist"):
        if key not in seen:
            raise PlanError("missing section %r" % key)
    if not parts:
        raise PlanError("the plan needs at least one '# Part:' section")

    goal = _text(seen["# Goal"])
    if not goal:
        raise PlanError("section '# Goal' is empty")
    setup = _cmd_line("# Setup", seen.get("# Setup", []), required=False)
    test_cmd = _cmd_line("# Test command", seen["# Test command"], required=True)
    checklist = _checks("\n".join(seen["# Checklist"]), "all")
    parsed = tuple(_part(pid, body) for pid, body in parts)

    plan = Plan(goal, setup, test_cmd, checklist, parsed, norm)
    _check_owned_paths(plan)
    _check_overlaps(plan)
    return plan


def validate(plan: Plan, repo: str, base: str) -> None:
    """The repo-side rules parsing alone cannot see: no part may own a path that sits
    at or under a gitlink (a submodule entry) in the base tree. The pure owned-path and
    overlap rules are re-checked here so a hand-built Plan cannot slip past them."""
    _check_owned_paths(plan)
    _check_overlaps(plan)
    links = _gitlinks(repo, base)
    for part in plan.parts:
        for path in part.owns:
            stem = path.rstrip("/").casefold()
            for link in links:
                norm = link.rstrip("/").casefold()
                if stem == norm or stem.startswith(norm + "/"):
                    raise PlanError("part '%s' owns %r, which is at or under the "
                                    "gitlink %r (a submodule is not a part's to write)"
                                    % (part.id, path, link))


def owner_of(plan: Plan, path: str) -> "str | None":
    """The part that owns path, matched at '/' boundaries and case-insensitively,
    or None when no part owns it."""
    want = path.casefold()
    for part in plan.parts:
        for owned in part.owns:
            stem = owned.rstrip("/")
            if not stem:
                continue
            stem = stem.casefold()
            if want == stem or want.startswith(stem + "/"):
                return part.id
    return None


DEP_MANIFESTS = ("pyproject.toml", "package.json", "Cargo.toml", "go.mod", "Gemfile",
                 "build.gradle", "build.gradle.kts", "pom.xml", "requirements.txt")
LOCKFILES = ("Cargo.lock", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "go.sum",
             "uv.lock", "poetry.lock", "Gemfile.lock")


def is_manifest(path: str) -> bool:
    """True when path's basename is a dependency manifest (requirements-*.txt included)."""
    base = path.rsplit("/", 1)[-1]
    return base in DEP_MANIFESTS or fnmatchcase(base, "requirements-*.txt")


def is_protected(path: str, tracked_at_base: bool, explicit_owns=()) -> bool:
    """True when the file at path may not be edited by a build team: test files and
    the pytest/tox configuration, but only among the files that already exist at the
    base commit -- a part is allowed to ADD a test file, never to rewrite one.
    explicit_owns (roles mode) are the file paths a part's Owns: names exactly: a
    dependency manifest among them is the part's to edit, nothing else is exempt."""
    if not tracked_at_base:
        return False
    if path in explicit_owns and is_manifest(path):
        return False
    segments = path.split("/")
    base = segments[-1]
    if base in PROTECTED_CONFIG:
        return True
    if any(fnmatchcase(base, pat) for pat in _TEST_BASENAMES):
        return True
    return any(seg in ("test", "tests") for seg in segments)


def _in_fence(lines):
    """Per line, whether it sits inside a ``` or ~~~ code fence (the fence lines
    themselves count as inside), so a '# comment' in a code example is body text,
    never a section heading."""
    flags, fence = [], None
    for raw in lines:
        mark = raw.lstrip()[:3]
        if fence is None and mark in ("```", "~~~"):
            fence = mark
            flags.append(True)
        elif fence is not None:
            flags.append(True)
            if mark == fence:
                fence = None
        else:
            flags.append(False)
    return flags


def _blocks(text):
    """The document as (heading line, body lines) per '# ' heading outside code fences,
    in order. Blank lines may precede the first heading; any other text there is outside
    the grammar."""
    blocks, heading, lines = [], None, []
    raws = text.split("\n")
    for raw, fenced in zip(raws, _in_fence(raws)):
        if raw.startswith("# ") and not fenced:
            if heading is not None:
                blocks.append((heading, lines))
            heading, lines = raw, []
        elif heading is None:
            if raw.strip():
                raise PlanError("text outside any section: %r" % raw)
        else:
            lines.append(raw)
    if heading is not None:
        blocks.append((heading, lines))
    return blocks


def _text(lines):
    return "\n".join(lines).strip()


def _cmd_line(heading, lines, required):
    """One command line from a section, refused when only a shell could run it or when
    it cannot even be split into words (the same scans taskfile runs on a cmd check)."""
    body = _text(lines)
    if not body:
        if required:
            raise PlanError("section %r is empty (a test command is required)" % heading)
        return ""
    if "\n" in body:
        raise PlanError("%s: needs a single command line" % heading)
    try:
        shlex.split(body)
    except ValueError as exc:
        raise PlanError("%s: cannot split the command: %s" % (heading, exc)) from None
    try:
        taskfile._scan_cmd(1, body)
    except ValueError as exc:
        raise PlanError("%s: %s" % (heading, exc)) from None
    return body


def _checks(block_text, prefix):
    """A checklist block through taskfile.parse, re-identified as <prefix>.<n>. An item
    that carries no check cannot be verified, so it has no place in a plan."""
    try:
        task = taskfile.parse(block_text)
    except ValueError as exc:
        raise PlanError(str(exc)) from None
    checks = []
    for item in task.items:
        if item.kind == "none":
            raise PlanError("check %s.%d has no check marker (it can never pass): %r"
                            % (prefix, item.index, item.text))
        checks.append(Check("%s.%d" % (prefix, item.index), item.text, item.kind, item.arg))
    return tuple(checks)


def _part(pid, lines):
    """One '# Part:' block: the Owns/Provides/Consumes fields and the description sit
    before '## Checks', and everything after that heading is the part's checklist."""
    cut = None
    fenced = _in_fence(lines)
    for i, raw in enumerate(lines):
        if raw.strip() == _CHECKS_HEADING and not fenced[i]:
            cut = i
            break
    head = lines if cut is None else lines[:cut]
    tail = [] if cut is None else lines[cut + 1:]
    owns, provides, consumes, desc = [], "", "", []
    for raw, in_code in zip(head, fenced):
        stripped = raw.strip()
        if in_code:
            desc.append(raw)
        elif stripped.startswith("Owns:"):
            value = stripped[len("Owns:"):].strip()
            if value:
                owns.extend(entry.strip() for entry in value.split(","))
        elif stripped.startswith("Provides:"):
            provides = stripped[len("Provides:"):].strip()
        elif stripped.startswith("Consumes:"):
            consumes = stripped[len("Consumes:"):].strip()
        else:
            desc.append(raw)
    if cut is None:
        raise PlanError("part '%s' has no '%s' section (a part needs at least one check)"
                        % (pid, _CHECKS_HEADING))
    if not owns:
        raise PlanError("part '%s' owns no path (add 'Owns: <path>, <path>')" % pid)
    for entry in owns:
        _owned_path_ok(pid, entry)
    return Part(pid, tuple(owns), provides, consumes, _text(desc), _checks("\n".join(tail), pid))


def _owned_path_ok(pid, path):
    """A relative, plain repository path -- nothing absolute, nothing escaping, no
    glob characters (a part owns files, not patterns), nothing in the judge's own dir."""
    if not path:
        raise PlanError("part '%s': empty owned path (check the commas in 'Owns:')" % pid)
    if path.startswith("/"):
        raise PlanError("part '%s': owned path %r is absolute (paths are repo-relative)"
                        % (pid, path))
    if any(seg == ".." for seg in path.split("/")):
        raise PlanError("part '%s': owned path %r leaves the repository" % (pid, path))
    bad = sorted({c for c in path if c in _OWNED_CHARS})
    if bad:
        raise PlanError("part '%s': owned path %r cannot hold %s (a part owns plain paths, "
                        "not patterns)" % (pid, path, " ".join(repr(c) for c in bad)))
    reserved = RESERVED.rstrip("/")
    stem = path.rstrip("/").casefold()
    if stem == reserved or stem.startswith(RESERVED.casefold()):
        raise PlanError("part '%s': owned path %r sits under the reserved %s"
                        % (pid, path, RESERVED))


def _check_owned_paths(plan):
    for part in plan.parts:
        if not part.owns:
            raise PlanError("part '%s' owns no path (add 'Owns: <path>, <path>')" % part.id)
        for path in part.owns:
            _owned_path_ok(part.id, path)


def _check_overlaps(plan):
    """Two parts owning the same file -- or a directory and something under it -- would
    both edit it, so the ownerships have to be disjoint. A shared prefix that stops
    mid-name (src/api and src/apix.py) does not overlap: only '/' is a boundary."""
    entries = []
    for part in plan.parts:
        for path in part.owns:
            entries.append((part.id, path, path.rstrip("/").casefold()))
    for i in range(len(entries)):
        for j in range(i + 1, len(entries)):
            (a, a_path, a_norm) = entries[i]
            (b, b_path, b_norm) = entries[j]
            if a == b:
                continue
            if a_norm == b_norm or a_norm.startswith(b_norm + "/") or b_norm.startswith(a_norm + "/"):
                raise PlanError("parts '%s' and '%s' overlap on their owned paths %r and %r "
                                "(each path belongs to exactly one part)"
                                % (a, b, a_path, b_path))


def _clean_git_env():
    """os.environ with every GIT_* name gone: an inherited GIT_DIR (or GIT_INDEX_FILE,
    GIT_OBJECT_DIRECTORY, ...) would point this git at a different repository or index
    than the one named on its command line -- the query must answer about `repo`."""
    return {name: value for name, value in os.environ.items()
            if not name.startswith("GIT_")}


def _gitlinks(repo, base):
    """Every gitlink (mode 160000) path in the base tree: a submodule's contents are a
    repository of their own, so no part of the plan may own anything under one. The
    query runs with the GIT_* names stripped and core.hooksPath pinned to an empty
    temp directory -- a read of the user's repo must fire none of its hooks and heed
    none of its caller's git environment."""
    nohooks = tempfile.mkdtemp(prefix="qla-team-no-hooks-")
    try:
        p = subprocess.run(["git", "-C", str(repo),
                            "-c", "core.hooksPath=%s" % nohooks,
                            "-c", "core.quotePath=false",
                            "ls-tree", "-r", base],
                           capture_output=True, encoding="utf-8", errors="replace",
                           stdin=subprocess.DEVNULL, env=_clean_git_env())
    finally:
        shutil.rmtree(nohooks, ignore_errors=True)
    if p.returncode != 0:
        raise PlanError("git ls-tree -r %s failed: %s" % (base, (p.stderr or "").strip()))
    links = []
    for line in p.stdout.splitlines():
        meta, _, path = line.partition("\t")
        if meta.partition(" ")[0] == "160000":
            links.append(path)
    return tuple(links)
