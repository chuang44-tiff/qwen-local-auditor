"""Owned-tree helpers for the role team: a part's slice of its working tree as a git
tree, overlays of that slice onto a base, green commits and the owned diff.

Every tree and commit is built in the clone that owns the blobs (a part clone is a
--shared clone of the user repo, so new blobs live only in its own object store),
through a temporary index at a caller-supplied path -- never the clone's .git/index.
All git goes through gitops.Git.
"""
from __future__ import annotations

import contextlib
import os

from lib.team import gitops
from lib.team import plan as _plan_rules

GREEN_REF = "refs/qla/green/%s"


def owned_entries(git: gitops.Git, clone: str, tree: str, plan, pid: str) -> dict:
    """path -> (mode, sha) of the entries of tree that the plan gives to pid."""
    return {path: entry for path, entry in gitops._tree_entries(git, clone, tree).items()
            if _plan_rules.owner_of(plan, path) == pid}


def write_tree(git: gitops.Git, clone: str, entries: dict, index_path: str) -> str:
    """A tree holding exactly entries ({path: (mode, sha)}), written through a temp
    index at index_path (removed before and after). The blobs must be in clone."""
    idx = str(index_path)
    for stale in (idx, idx + ".lock"):
        with contextlib.suppress(OSError):
            os.remove(stale)
    env = {"GIT_INDEX_FILE": idx}
    data = b"".join(b"%s %s\t%s\0" % (mode.encode(), sha.encode(),
                                      os.fsencode(path))
                    for path, (mode, sha) in sorted(entries.items()))
    try:
        if data:
            p = git._spawn(clone, ("update-index", "--add", "-z", "--index-info"),
                           env, data)
            if p.returncode != 0:
                git._fail(clone, ("update-index", "--index-info"), p)
        return git.run(clone, "write-tree", env=env)
    finally:
        for leftover in (idx, idx + ".lock"):
            with contextlib.suppress(OSError):
                os.remove(leftover)


def owned_tree(git: gitops.Git, clone: str, plan, pid: str, index_path: str) -> str:
    """A tree of only pid's owned entries of the clone's current working tree,
    untracked files included."""
    full = gitops.tree_of(git, clone, index_path)
    return write_tree(git, clone, owned_entries(git, clone, full, plan, pid),
                      index_path)


def overlay(base_entries: dict, part_entries: dict, plan, pid: str) -> dict:
    """base_entries without every key pid owns, plus part_entries. Pure."""
    out = {path: entry for path, entry in base_entries.items()
           if _plan_rules.owner_of(plan, path) != pid}
    out.update(part_entries)
    return out


def green_commit(git: gitops.Git, clone: str, base_sha: str, plan, pid: str,
                 index_path: str) -> tuple:
    """(commit_sha, owned_tree_sha): a commit on base_sha whose tree is the base with
    pid's owned slice replaced by what the working tree holds now, pinned under
    refs/qla/green/<pid> so it can never be collected or edited afterwards."""
    owned = owned_tree(git, clone, plan, pid, index_path)
    entries = overlay(gitops._tree_entries(git, clone, base_sha),
                      gitops._tree_entries(git, clone, owned), plan, pid)
    tree = write_tree(git, clone, entries, index_path)
    commit = git.run(clone, "-c", "commit.gpgsign=false", "commit-tree", tree,
                     "-p", base_sha, "-m", "green: %s" % pid)
    git.run(clone, "update-ref", GREEN_REF % pid, commit)
    return commit, owned


def apply(run, pid_to: str) -> list:
    """Apply every queued green push to part pid_to, in its clone, and return
    [(from_part, changed_paths)] for the prompt (sources whose files did not change
    anything are left out). Each source's owned tree is read from the SOURCE clone, whose
    object store holds the green commit's blobs (a part clone is a --shared clone), so
    nothing is fetched and the live tree is never read. A source loses its place in
    pending_from here. The caller must hold pid_to's busy flag (or be its coder turn):
    two writers never touch one clone."""
    st = run.parts[pid_to]
    with run._lock:
        queued, st.pending_syncs = list(st.pending_syncs), []
    out = []
    for src, tree in queued:
        paths = gitops.hand_over_from_tree(run.git, run.parts[src].clone, tree,
                                           st.clone, run.plan, src)
        st.pending_from.discard(src)
        if paths:
            with run._lock:
                st.syncs_in += 1
                run.parts[src].syncs_out += 1
        run._event("sync", part=pid_to, frm=src, files=len(paths))
        if paths:
            out.append((src, paths))
    return out


def owned_diff(git: gitops.Git, clone: str, base_sha: str, owned_tree_sha: str,
               plan, pid: str, cap_bytes: int = 60000) -> str:
    """diff-tree -p of the base's owned-only tree against owned_tree_sha. Past
    cap_bytes the rest is cut at a file boundary and the files left out are listed
    by name."""
    base_only = write_tree(git, clone, owned_entries(git, clone, base_sha, plan, pid),
                           _scratch_index(git, clone))
    out = git.run(clone, "-c", "core.quotePath=false", "diff-tree", "-r", "-p",
                  "--no-renames", base_only, owned_tree_sha)
    if len(out.encode("utf-8", "surrogateescape")) <= cap_bytes:
        return out
    names = [x for x in git.run(clone, "-c", "core.quotePath=false", "diff-tree", "-r",
                                "--name-only", "--no-renames", "-z", base_only,
                                owned_tree_sha).split("\0") if x]
    chunks = out.split("\ndiff --git ")
    chunks = [chunks[0]] + ["diff --git " + c for c in chunks[1:]]
    kept, used = [], 0
    for chunk in chunks:
        size = len(chunk.encode("utf-8", "surrogateescape")) + 1
        if kept and used + size > cap_bytes:
            break
        if not kept and size > cap_bytes:
            break
        kept.append(chunk)
        used += size
    omitted = names[len(kept):]
    text = "\n".join(kept)
    if text:
        text += "\n"
    return text + "[diff truncated at %d bytes; not shown: %s]" % (
        cap_bytes, ", ".join(omitted))


def _scratch_index(git: gitops.Git, clone: str) -> str:
    """A throwaway index path inside the clone's git dir (never .git/index)."""
    return os.path.join(clone, ".git", "qla-owned-diff.idx")
