"""Owned-tree helpers: a part's owned slice of its working tree, overlays onto a base,
green commits and the owned diff -- real git in tmp_path."""
import os
import shutil

import pytest

import json

from lib.team import gitops, loop, sync
from team_fixtures import odd_names_supported, tiny_repo, two_part_plan
from test_team_loop import _HEAD, _make, nt_skip, plan_text

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")


@pytest.fixture
def env(tmp_path):
    hooks = tmp_path / "hooks"
    hooks.mkdir()
    git = gitops.Git(str(hooks))
    repo = tiny_repo(tmp_path / "repo")
    clone = str(tmp_path / "clone")
    base = gitops.make_clone(git, str(repo), clone)
    return git, clone, base, two_part_plan(), str(tmp_path / "idx")


def _write(clone, rel, text):
    full = os.path.join(clone, *rel.split("/"))
    os.makedirs(os.path.dirname(full), exist_ok=True)
    with open(full, "w", encoding="utf-8") as fh:
        fh.write(text)


def test_owned_tree_includes_untracked(env):
    git, clone, base, plan, idx = env
    _write(clone, "src/api/new.py", "N = 1\n")
    _write(clone, "src/ui/b.py", "X = 2\n")
    tree = sync.owned_tree(git, clone, plan, "api", idx)
    entries = gitops._tree_entries(git, clone, tree)
    assert set(entries) == {"src/api/a.py", "src/api/new.py"}
    assert not os.path.exists(idx)


def test_overlay_deletes_removed_owned_files():
    from lib.team import plan as P
    plan = two_part_plan()
    base = {"src/api/a.py": ("100644", "1"), "src/api/old.py": ("100644", "2"),
            "src/ui/b.py": ("100644", "3")}
    out = sync.overlay(base, {"src/api/a.py": ("100644", "9")}, plan, "api")
    assert out == {"src/api/a.py": ("100644", "9"), "src/ui/b.py": ("100644", "3")}


def test_overlay_keeps_other_owners():
    plan = two_part_plan()
    base = {"src/ui/b.py": ("100644", "3"), "tests/test_a.py": ("100644", "4")}
    out = sync.overlay(base, {"src/api/n.py": ("100644", "5")}, plan, "api")
    assert out["src/ui/b.py"] == ("100644", "3")
    assert out["tests/test_a.py"] == ("100644", "4")
    assert out["src/api/n.py"] == ("100644", "5")


def test_green_commit_tree_is_base_plus_owned(env):
    git, clone, base, plan, idx = env
    _write(clone, "src/api/new.py", "N = 1\n")
    _write(clone, "src/ui/b.py", "X = 2\n")          # not api's: must not be in it
    os.remove(os.path.join(clone, "src", "api", "a.py"))
    commit, owned = sync.green_commit(git, clone, base, plan, "api", idx)
    assert git.run(clone, "rev-parse", "refs/qla/green/api") == commit
    assert git.run(clone, "rev-parse", commit + "^") == base
    entries = gitops._tree_entries(git, clone, commit + "^{tree}")
    assert set(entries) == {"src/api/new.py", "src/ui/b.py", "tests/test_a.py",
                            ".gitignore"}
    base_entries = gitops._tree_entries(git, clone, base)
    assert entries["src/ui/b.py"] == base_entries["src/ui/b.py"]
    assert gitops._tree_entries(git, clone, owned) == {
        "src/api/new.py": entries["src/api/new.py"]}


def test_green_commit_immutable_after_more_edits(env):
    git, clone, base, plan, idx = env
    _write(clone, "src/api/new.py", "N = 1\n")
    commit, _ = sync.green_commit(git, clone, base, plan, "api", idx)
    before = git.run(clone, "rev-parse", commit + "^{tree}")
    _write(clone, "src/api/new.py", "N = 2\n")
    _write(clone, "src/api/more.py", "M = 1\n")
    assert git.run(clone, "rev-parse", commit + "^{tree}") == before
    assert git.run(clone, "rev-parse", "refs/qla/green/api") == commit


def test_owned_diff_shows_new_file_and_caps(env):
    git, clone, base, plan, idx = env
    _write(clone, "src/api/new.py", "N = 1\n")
    _write(clone, "src/api/big.py", "x = 1\n" * 2000)
    _write(clone, "src/api/zlast.py", "Z = 1\n")
    _commit, owned = sync.green_commit(git, clone, base, plan, "api", idx)
    full = sync.owned_diff(git, clone, base, owned, plan, "api")
    assert "src/api/new.py" in full and "+N = 1" in full
    capped = sync.owned_diff(git, clone, base, owned, plan, "api", cap_bytes=300)
    assert len(capped.encode()) < 1200
    assert "truncated" in capped and "src/api/zlast.py" in capped


def test_owned_diff_unchanged_is_empty(env):
    git, clone, base, plan, idx = env
    _c, owned = sync.green_commit(git, clone, base, plan, "api", idx)
    assert sync.owned_diff(git, clone, base, owned, plan, "api") == ""


def test_hand_over_from_tree_matches_hand_over(tmp_path, env):
    git, clone, base, plan, idx = env
    _write(clone, "src/api/new.py", "N = 1\n")
    dst_a = str(tmp_path / "dst_a")
    dst_b = str(tmp_path / "dst_b")
    gitops.make_clone(git, str(tmp_path / "repo"), dst_a)
    gitops.make_clone(git, str(tmp_path / "repo"), dst_b)
    got_a = gitops.hand_over(git, clone, dst_a, plan, "api", idx)
    tree = gitops.tree_of(git, clone, idx)
    got_b = gitops.hand_over_from_tree(git, clone, tree, dst_b, plan, "api")
    assert got_a == got_b == ["src/api/new.py"]
    assert open(os.path.join(dst_b, "src", "api", "new.py")).read() == "N = 1\n"


def test_odd_names_roundtrip(tmp_path, env):
    git, clone, base, plan, idx = env
    names = ["src/api/a[1].py", "src/api/sp ace.py", "src/api/t\tab.py",
             "src/api/é.py"]
    names = [n for n in names if odd_names_supported(tmp_path / "probe", n.encode())]
    if not names:
        pytest.skip("filesystem refuses odd names")
    for n in names:
        _write(clone, n, "v\n")
    commit, owned = sync.green_commit(git, clone, base, plan, "api", idx)
    entries = gitops._tree_entries(git, clone, commit + "^{tree}")
    for n in names:
        assert n in entries
    assert set(gitops._tree_entries(git, clone, owned)) >= set(names)


# ------------------------------------------------------------------ loop wiring
# Every part's coder writes src/<pid>/log.txt each call and done.txt from call NEED[pid]
# on; a part named in WAIT first waits (up to 8 s) for that marker file in the fake dir.
_CODER = _HEAD + '''
NEED = {{NEED}}
WAIT = {{WAIT}}

def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if (pid, call) in WAIT:
        _wait(d, WAIT[(pid, call)])
    os.makedirs(os.path.join(cwd, "src", pid), exist_ok=True)
    with open(os.path.join(cwd, "src", pid, "log.txt"), "a") as fh:
        fh.write("attempt " + str(call) + "\\n")
    if call >= NEED.get(pid, 1):
        _done(cwd, pid)
    with open(d / ("prompt-%s-%d" % (pid, call)), "w") as fh:
        fh.write(prompt)
    return 0, "wrote " + pid
'''


def _coder(need=None, wait=None):
    return (_CODER.replace("{{NEED}}", repr(need or {}))
            .replace("{{WAIT}}", repr(wait or {})))


def _recorder(fake_holder, marks=None):
    """An events callback: keeps every event and writes a marker file into the fake
    dir when a ("ready", part) event for a part in marks arrives."""
    seen = []

    def events(kind, **fields):
        seen.append((kind, fields))
        if kind == "ready":
            for name, parts in (marks or {}).items():
                if fields["part"] in parts and all(
                        any(k == "ready" and f["part"] == q for k, f in seen)
                        for q in parts):
                    (fake_holder[0] / name).write_text("x")
    return seen, events


def _go(tmp_path, monkeypatch, roles, knobs=None, plan_txt=None, marks=None):
    holder = []
    seen, events = _recorder(holder, marks)
    run, root, _repo, fake = _make(
        tmp_path, monkeypatch, roles=roles, plan_txt=plan_txt, events=events,
        knobs=knobs or loop.Knobs(roles=True, audit_cap=0, stuck_after=9))
    holder.append(fake)
    return run, root, fake, seen


def _count(seen, kind, **match):
    return sum(1 for k, f in seen if k == kind
               and all(f.get(a) == b for a, b in match.items()))


@nt_skip
def test_green_pushes_to_open_peer_at_turn_start(tmp_path, monkeypatch):
    run, root, fake, seen = _go(
        tmp_path, monkeypatch,
        {"team-coder": _coder(need={"ui": 3}, wait={("ui", 1): "api-green"})},
        marks={"api-green": ["api"]})
    assert run.build() == "ready"
    prompt = (fake / "prompt-ui-2").read_text()
    assert "Part 'api' is green" in prompt and "src/api/done.txt" in prompt
    assert (root / "clones" / "ui" / "src" / "api" / "done.txt").exists()
    assert run.parts["ui"].pending_syncs == []
    assert run.parts["ui"].pending_from == set()


@nt_skip
def test_green_peer_rechecks_and_stays_green(tmp_path, monkeypatch):
    run, root, fake, seen = _go(
        tmp_path, monkeypatch,
        {"team-coder": _coder(wait={("api", 1): "ui-green"})},
        marks={"ui-green": ["ui"]})
    assert run.build() == "ready"
    ui = run.parts["ui"]
    assert ui.state == "green" and ui.ready and ui.round == 1   # no round counted
    assert _count(seen, "checks", part="ui") == 2               # the round + one recheck
    assert ui.pending_syncs == [] and ui.reopens == 0
    assert (root / "clones" / "ui" / "src" / "api" / "done.txt").exists()
    commit = ui.green_commit
    assert commit and ui.green_owned_tree


_BAD_PLAN = plan_text().replace(
    'src/ui/done.txt\').exists() else 1)"',
    'src/ui/done.txt\').exists() and (pathlib.Path(\'src/ui/fixed.txt\').exists() '
    'or not pathlib.Path(\'src/api/bad.txt\').exists()) else 1)"')
assert "bad.txt" in _BAD_PLAN

_BAD_CODER = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    if pid == "api":
        _wait(d, "ui-green")
        open(os.path.join(cwd, "src", "api", "bad.txt"), "w").write("x")
    elif call >= {{FIX}}:
        open(os.path.join(cwd, "src", "ui", "fixed.txt"), "w").write("x")
    _done(cwd, pid)
    with open(d / ("prompt-%s-%d" % (pid, call)), "w") as fh:
        fh.write(prompt)
    return 0, "wrote " + pid
'''


def _bad_go(tmp_path, monkeypatch, fix, **knob):
    return _go(tmp_path, monkeypatch,
               {"team-coder": _BAD_CODER.replace("{{FIX}}", str(fix))},
               knobs=loop.Knobs(roles=True, audit_cap=0, stuck_after=9, **knob),
               plan_txt=_BAD_PLAN, marks={"ui-green": ["ui"]})


@nt_skip
def test_green_peer_recheck_fail_reopens(tmp_path, monkeypatch):
    run, root, fake, seen = _bad_go(tmp_path, monkeypatch, fix=2)
    assert run.build() == "ready"
    ui = run.parts["ui"]
    assert ui.reopens == 1 and ui.audit_rejections == 0
    assert ui.round == 2                          # the recheck never counted a round
    assert (fake / "coder-calls-ui").read_text() == "2"
    prompt = (fake / "prompt-ui-2").read_text()
    assert "Part 'api' is green" in prompt and "src/api/bad.txt" in prompt
    assert "Failing checks" in prompt


@nt_skip
def test_reopen_cap_stops_part(tmp_path, monkeypatch):
    run, root, fake, seen = _bad_go(tmp_path, monkeypatch, fix=99, reopen_cap=0)
    assert run.build() == "parts stopped"
    ui = run.parts["ui"]
    assert ui.stopped == "reopen cap ui" and ui.state == "stopped" and not ui.ready
    assert run.parts["api"].ready
    assert (fake / "coder-calls-ui").read_text() == "1"      # never reopened


_FINDINGS = ("```\\nAUDIT: FINDINGS\\n1. src/api/log.txt:1 | hard-coded | games the "
             "check\\n```")


@nt_skip
def test_held_request_reopen_counts_and_zeroes_epoch(tmp_path, monkeypatch):
    fired = []

    def events(kind, **fields):
        if kind == "checks" and fields.get("part") == "api" and not fired:
            fired.append(1)
            run.parts["api"].requests.append(
                ("ui", "src/api/a.py", "export BETA", "ui needs it"))
    auditor = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    _calls(d, "audit-calls-" + pid)
    return 0, "%s"
''' % _FINDINGS
    run, _root, _repo, fake = _make(
        tmp_path, monkeypatch, events=events,
        knobs=loop.Knobs(roles=True, audit_cap=1),
        roles={"team-coder": _coder(), "team-auditor": auditor})
    assert run.build() == "ready"
    # findings + a held request is a reopen: it counts, and the epoch starts anew, so
    # the next findings are rejected again (3 audits) instead of accepted over
    assert run.parts["api"].reopens == 1
    assert (fake / "audit-calls-api").read_text() == "3"


@nt_skip
def test_dedupe_unchanged_regreen(tmp_path, monkeypatch):
    run, root, fake, seen = _go(tmp_path, monkeypatch, {"team-coder": _coder()})
    assert run.build() == "ready"
    for st in run.parts.values():
        st.pending_syncs = []
    run._push_green("api")                          # same owned files: nothing to send
    assert run.parts["ui"].pending_syncs == []
    with open(root / "clones" / "api" / "src" / "api" / "new.py", "w") as fh:
        fh.write("N = 1\n")
    run._push_green("api")
    assert run.parts["ui"].pending_syncs == [("api", run.parts["api"].green_owned_tree)]
    run._push_green("api")                          # and again: still just the one
    assert len(run.parts["ui"].pending_syncs) == 1


@nt_skip
def test_pending_from_cleared_by_sync(tmp_path, monkeypatch):
    run, root, fake, seen = _go(tmp_path, monkeypatch, {"team-coder": _coder()})
    assert run.build() == "ready"
    api, ui = run.parts["api"], run.parts["ui"]
    with open(root / "clones" / "api" / "src" / "api" / "new.py", "w") as fh:
        fh.write("N = 1\n")
    run._push_green("api")
    ui.pending_from.add("api")
    got = sync.apply(run, "ui")
    assert got == [("api", ["src/api/new.py"])]
    assert ui.pending_from == set() and ui.pending_syncs == []
    assert (root / "clones" / "ui" / "src" / "api" / "new.py").read_text() == "N = 1\n"
    assert sync.apply(run, "ui") == []


@nt_skip
def test_two_greens_same_pass_sync_each_other_once(tmp_path, monkeypatch):
    # ui goes green first; api waits for that, then goes green too: api's push finds
    # ui green (a recheck), ui's push was queued for api while api was open
    run, root, fake, seen = _go(
        tmp_path, monkeypatch,
        {"team-coder": _coder(wait={("api", 1): "ui-green"})},
        marks={"ui-green": ["ui"]})
    assert run.build() == "ready"
    synced = sorted((f["part"], f["frm"]) for k, f in seen if k == "sync")
    assert synced == [("api", "ui"), ("ui", "api")]         # once each, no ping-pong
    assert _count(seen, "checks", part="api") == 2
    assert _count(seen, "checks", part="ui") == 2
    for pid in ("api", "ui"):
        assert run.parts[pid].round == 1 and run.parts[pid].reopens == 0
        assert run.parts[pid].pending_syncs == []


_GATED_AUDITOR = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    if pid == "ui":
        (d / "ui-auditing").write_text("x")
        _wait(d, "peers-green")
    return 0, "```\\nAUDIT: SIGNOFF\\n```"
'''


@nt_skip
def test_sync_waits_while_peer_busy_then_one_followup_recheck(tmp_path, monkeypatch):
    run, root, fake, seen = _go(
        tmp_path, monkeypatch,
        {"team-coder": _coder(wait={("api", 1): "ui-auditing", ("db", 1): "ui-auditing"}),
         "team-auditor": _GATED_AUDITOR},
        knobs=loop.Knobs(roles=True, audit_cap=2, stuck_after=9),
        plan_txt=plan_text(parts=("api", "ui", "db")),
        marks={"peers-green": ["api", "db"]})
    got = run.build()
    assert got == "ready", ({q: p.stopped for q, p in run.parts.items()}, seen)
    kinds = [(k, f.get("part")) for k, f in seen]
    ui_checks = [i for i, x in enumerate(kinds) if x == ("checks", "ui")]
    assert len(ui_checks) == 2                              # the round, one follow-up
    audit_done = max(i for i, x in enumerate(kinds) if x == ("audit", "ui"))
    assert ui_checks[1] > audit_done                        # never mid-job
    assert sorted(f["frm"] for k, f in seen if k == "sync" and f["part"] == "ui") \
        == ["api", "db"]                                    # both applied by that one job
    assert run.parts["ui"].round == 1


@nt_skip
def test_check_result_records_tree_shas(tmp_path, monkeypatch):
    run, root, fake, seen = _go(
        tmp_path, monkeypatch,
        {"team-coder": _coder(wait={("api", 1): "ui-green"})},
        marks={"ui-green": ["ui"]})
    assert run.build() == "ready"
    turn = json.loads((root / "parts" / "ui" / "turn-1.json").read_text())
    git = run.git
    for key in ("owned_tree", "tree"):
        assert len(turn[key]) == 40
        git.run(str(root / "clones" / "ui"), "cat-file", "-e", turn[key])
    assert turn["owned_tree"] == run.parts["ui"].green_owned_tree
    assert turn["owned_tree"] != turn["tree"]
    rc = json.loads((root / "parts" / "ui" / "recheck-1.json").read_text())
    assert rc["failing"] == [] and len(rc["owned_tree"]) == 40 and len(rc["tree"]) == 40
    assert rc["synced"] == {"api": ["src/api/done.txt", "src/api/log.txt"]}
