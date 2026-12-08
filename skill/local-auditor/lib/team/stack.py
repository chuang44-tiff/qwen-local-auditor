"""The role team's result, stacked from green: one commit per part in plan order,
each the previous commit with the part's owned slice swapped for what the part last
delivered (spec 5.8). A green part delivers its immutable green commit; a stopped or
unfinished part with a finished round delivers its last owned tree; a part with no
finished round delivers nothing. Live part trees are never read.

Every object a part made lives only in that part's --shared clone, so each delivery
is fetched into the scratch clone before the stack is written there.
"""
from __future__ import annotations

import os

from lib.team import gitops, sync


def deliveries(run) -> list:
    """[(part id, clone, commit)] in plan order: the commit each contributing part
    hands the stack. A part that is not green delivers a commit made (in its own
    clone) around its last owned tree; nothing is read from a working tree."""
    out = []
    for part in run.plan.parts:
        st = run.parts.get(part.id)
        if st is None:
            continue
        if st.ready and st.green_commit:
            out.append((part.id, st.clone, st.green_commit))
        elif st.round > 0 and st.last_tree:
            commit = run.git.run(st.clone, "-c", "commit.gpgsign=false", "commit-tree",
                                 st.last_tree, "-m", "last: %s" % part.id)
            out.append((part.id, st.clone, commit))
        elif st.green_commit:
            out.append((part.id, st.clone, st.green_commit))
    return out


def build(run, scratch: str, base: str = "") -> str:
    """Stack the deliveries onto base (default: scratch's HEAD) in scratch and return
    the tip sha. Deleted files stay deleted: a part's turn replaces every entry it
    owns. A run that delivers nothing returns base."""
    git, plan = run.git, run.plan
    scratch = str(scratch)
    prev = base or git.run(scratch, "rev-parse", "HEAD")
    tmp = os.path.join(str(run.root), "tmp")
    os.makedirs(tmp, exist_ok=True)
    idx = os.path.join(tmp, "idx-stack")
    for pid, clone, commit in deliveries(run):
        gitops._fetch(git, scratch, clone, commit)
        entries = sync.overlay(gitops._tree_entries(git, scratch, prev),
                               sync.owned_entries(git, scratch, commit, plan, pid),
                               plan, pid)
        tree = sync.write_tree(git, scratch, entries, idx)
        prev = git.run(scratch, "-c", "commit.gpgsign=false", "commit-tree", tree,
                       "-p", prev, "-m", "team: %s" % pid)
    return prev
