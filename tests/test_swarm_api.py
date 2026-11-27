import json
import os
import pathlib
import re
import shutil
import subprocess
import sys
import time

import pytest

from lib import swarm
from lib.swarm_engine import api, fences, manifest, steps
from swarm_fixtures import FAKE, calls, git_repo, make_workflow, unit_names

ROLES = {"worker": {"file": "roles/worker.md", "fence": "none"},
         "reader": {"file": "roles/reader.md", "fence": "web", "budget_weight": 2},
         "voter": {"file": "roles/voter.md", "fence": "none", "effort": "low"}}
ECHO = r'''
import json, re
def answer(p, r):
    ids = re.findall(r"^- (\S+):", p, re.M)
    return 0, "```json\n" + json.dumps([{"id": i} for i in ids]) + "\n```"
'''
VOTER = r'''
import json, re
def answer(p, r):
    ids = re.findall(r"^- (\S+):", p, re.M)
    return 0, "```json\n" + json.dumps([{"claim": i, "verdict": "refuted" if i == "C1" else "supported"} for i in ids]) + "\n```"
'''
SLOPPY_VOTER = r'''
import json, re
def answer(p, r):
    rows = []
    for i in re.findall(r"^- (\S+):", p, re.M):
        if i == "C1":
            rows.append({"claim": i, "verdict": "supported"})
        elif i == "C2":
            rows.append({"claim": i})                                    # no verdict at all
        elif i == "C3":
            rows.append({"claim": i, "verdict": None})                   # not a string
        rows.append({"claim": "never-asked-about", "verdict": "refuted"})   # unknown claim
    return 0, "```json\n" + json.dumps(rows) + "\n```"
'''


@pytest.fixture
def fake(tmp_path, monkeypatch):
    d = tmp_path / "fake"
    d.mkdir()
    (d / "worker.py").write_text(ECHO, encoding="utf-8")
    (d / "reader.py").write_text(ECHO, encoding="utf-8")
    (d / "voter.py").write_text(VOTER, encoding="utf-8")
    monkeypatch.setenv("FAKE_SWARM_DIR", str(d))
    monkeypatch.setenv("FAKE_SWARM_SLEEP", "0")
    return d


def workflow(tmp_path, deadline=None, **cfg_changes):
    folder = make_workflow(tmp_path / "wf", {"roles": ROLES}, roles=("worker", "reader", "voter"))
    m = manifest.load(folder)
    cfg = {"goal": "g", "depth": "quick", "items": 3, "max_agents": 3, "max_items": 2,
           "timeout_per_item": 100, "retries": 0, "effort": None, "role_effort": {},
           "hours": None, "deadline": None, "rounds": 1, "target": None,
           "claude_confirm": "opus"}          # wf.claude_check needs the config to allow it
    cfg.update(cfg_changes)
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)
    mcp = run / "mcp.json"
    mcp.write_text("{}", encoding="utf-8")
    sw = swarm.Swarm([sys.executable, str(FAKE)], run, seats=2, timeout=60, backoff=0,
                     deadline=deadline)
    return api.Workflow(m, cfg, run, sw, goal="g", mcp=mcp, web_seats=1)


def items(n):
    return [{"id": "I%d" % i} for i in range(1, n + 1)]


def prompt(batch):
    return "items:\n" + "\n".join("- %s:" % it["id"] for it in batch)


def echo_parse(text, batch):
    return [r for r in steps.extract_json(text) if r["id"] in {it["id"] for it in batch}]


def test_fan_out_deals_in_waves_with_the_released_unit_names(tmp_path, fake):
    wf = workflow(tmp_path)
    res = wf.fan_out("work", "worker", items(8), prompt, echo_parse)
    # 3 agents x 2 items = 6 per wave: wave 1 deals 6 over 3 agents, wave 2 deals 2 over 2
    assert sorted(unit_names(fake)) == ["work-1", "work-2", "work-3", "work-w2-1", "work-w2-2"]
    assert sorted(r["id"] for r in res.rows) == ["I%d" % i for i in range(1, 9)]
    assert res.ok and res.dropped_items == [] and res.not_run_items == []
    assert len(res.units) == 5 and all(u["ok"] for u in res.units)
    first = (tmp_path / "run" / "agents" / "work-1.prompt.md").read_text(encoding="utf-8")
    assert re.findall(r"^- (I\d+):", first, re.M) == ["I1", "I4"]      # round-robin deal


def test_fan_out_max_items_lowers_the_per_agent_cap(tmp_path, fake):
    wf = workflow(tmp_path)
    wf.fan_out("work", "worker", items(4), prompt, echo_parse, max_items=1)
    assert sorted(unit_names(fake)) == ["work-1", "work-2", "work-3", "work-w2-1"]


def test_timeouts_effort_and_seats_follow_the_role(tmp_path, fake):
    wf = workflow(tmp_path, role_effort={"worker": "high"})
    wf.fan_out("work", "worker", items(6), prompt, echo_parse)
    wf.fan_out("read", "reader", items(6), prompt, echo_parse)
    wf.agent("one", "voter", "- C9:", lambda text: steps.extract_json(text))
    by = {pathlib.Path(a[a.index("-C") + 1]).name: a for a in calls(fake)}
    # the reader (fence web) is deep, and a review round is two qwen-agent calls, so its
    # budget is halved on the way to the agent -- never below the 300 s floor; the
    # fence-none worker and voter get no review round and keep their max(300, ...) as is
    assert by["work-1"][by["work-1"].index("--timeout") + 1] == "300"   # max(300, 2 x 100)
    assert by["read-1"][by["read-1"].index("--timeout") + 1] == "300"   # weight 2: 400 / 2 < 300
    assert by["one-1"][by["one-1"].index("--timeout") + 1] == "300"     # an agent counts 2 items
    assert by["work-1"][by["work-1"].index("-e") + 1] == "high"          # --role-effort
    assert by["one-1"][by["one-1"].index("-e") + 1] == "low"             # the manifest's effort
    assert "-e" not in by["read-1"]                                      # nothing set: qwen-agent's
    assert "--web" in by["read-1"] and "--mcp-config" in by["read-1"]
    rows = [line.split() for line in (fake / "counts").read_text(encoding="utf-8").splitlines()]
    assert max(int(n) for role, n in rows if role == "reader") <= 1      # web_seats=1


def test_units_are_pinned_no_web_and_no_subagents_unless_they_ask(tmp_path, fake):
    # every unit's qwen-agent reads its host's config file on its own, so a
    # QWEN_WEB=1 / QWEN_SUBAGENTS=1 line there used to reach every unit: _argv
    # pins both off unless the unit asked for that capability on THIS call
    wf = workflow(tmp_path)
    wf.fan_out("work", "worker", items(1), prompt, echo_parse)
    wf.fan_out("read", "reader", items(1), prompt, echo_parse)
    by = {pathlib.Path(a[a.index("-C") + 1]).name: a for a in calls(fake)}
    # the plain fence-none worker: both capabilities pinned off
    assert "--no-web" in by["work-1"] and "--no-subagents" in by["work-1"]
    assert "--web" not in by["work-1"] and "--subagents-nudge" not in by["work-1"]
    # the web-fence reader asked for both: web by fence, subagents by depth --
    # no pin rides along on what the unit asked for
    assert "--web" in by["read-1"] and "--no-web" not in by["read-1"]
    assert "--subagents-nudge" in by["read-1"] and "--no-subagents" not in by["read-1"]
    # a fence-none role whose deep list names "subagents": the pin steps aside for
    # the nudge, while web -- which deep did not ask for -- stays pinned off
    wf = workflow(tmp_path, deep=["worker"])
    wf.fan_out("deep", "worker", items(1), prompt, echo_parse)
    by = {pathlib.Path(a[a.index("-C") + 1]).name: a for a in calls(fake)}
    assert "--subagents-nudge" in by["deep-1"] and "--no-subagents" not in by["deep-1"]
    assert "--no-web" in by["deep-1"]


def test_pinned_repair_call_gets_no_subagents_too(tmp_path):
    # a resumed (repair) call gets none of the subagent switches today -- so the
    # pin must ride along on it too, and --no-web on every non-web call as well
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)
    s = swarm.Swarm([sys.executable, str(FAKE)], run, seats=2, timeout=60, backoff=0)
    u = swarm.Unit("a", pathlib.Path("r.md"), "p")
    u.deep = ("subagents",)
    first = s._argv(u, "p.md", 60)
    assert "--subagents-nudge" in first and "--no-subagents" not in first
    assert "--no-web" in first and "--web" not in first
    repair = s._argv(u, "p.md", 60, resume="sess-1")
    assert "--no-subagents" in repair and "--subagents-nudge" not in repair
    assert "--no-web" in repair
    assert repair[-3:] == ["--no-subagents", "--resume", "sess-1"]


def test_agent_returns_parse_or_none_and_records_the_unit(tmp_path, fake):
    wf = workflow(tmp_path)
    assert wf.agent("one", "worker", "- X:", lambda text: steps.extract_json(text)) == [{"id": "X"}]
    assert wf.last_unit["ok"] and wf.last_unit["name"] == "one-1"
    (fake / "worker.py").write_text("def answer(p, r):\n    return 7, ''\n", encoding="utf-8")
    assert wf.agent("two", "worker", "- Y:", lambda text: steps.extract_json(text)) is None
    assert not wf.last_unit["ok"] and "exit 7" in wf.last_unit["why"]
    assert wf.dropped == 1


def test_dropped_items_are_reported(tmp_path, fake):
    (fake / "worker.py").write_text(
        "import json, re\n"
        "def answer(p, r):\n"
        "    ids = re.findall(r'^- (\\S+):', p, re.M)\n"
        "    if 'I1' in ids: return 7, ''\n"
        "    return 0, '```json\\n' + json.dumps([{'id': i} for i in ids]) + '\\n```'\n",
        encoding="utf-8")
    res = workflow(tmp_path).fan_out("work", "worker", items(3), prompt, echo_parse)
    assert res.dropped_items == [{"id": "I1"}] and not res.ok
    assert sorted(r["id"] for r in res.rows) == ["I2", "I3"]


def test_vote_is_claim_major_and_tallies_the_votes_requested(tmp_path, fake):
    wf = workflow(tmp_path)
    claims = [{"id": "C1"}, {"id": "C2"}]

    def vprompt(batch):
        return "\n".join("- %s:" % c["id"] for c, _ in batch)

    def vparse(text, batch):
        return steps.extract_json(text)
    v = wf.vote("verify", "voter", claims, 3, vprompt, vparse)
    assert dict(v) == {"C1": "refuted", "C2": "supported"}
    assert {k: len(vs) for k, vs in v.cast.items()} == {"C1": 3, "C2": 3}
    assert v.requested == {"C1": 3, "C2": 3}
    for p in (tmp_path / "run" / "agents").glob("verify-*.prompt.md"):
        ids = re.findall(r"^- (C\d+):", p.read_text(encoding="utf-8"), re.M)
        assert len(ids) == len(set(ids))                   # never two votes on one claim
    with pytest.raises(ValueError):
        wf.vote("verify", "voter", claims, 4, vprompt, vparse)   # 4 voters > --max-agents 3


def test_vote_rows_without_verdict_are_ignored(tmp_path, fake):
    # A row with no "verdict" (or one that is not a string) is ignored the way a row
    # naming an unknown claim is: the claim keeps the votes it did get, no KeyError.
    (fake / "voter.py").write_text(SLOPPY_VOTER, encoding="utf-8")
    wf = workflow(tmp_path)
    claims = [{"id": "C1"}, {"id": "C2"}, {"id": "C3"}]

    def vprompt(batch):
        return "\n".join("- %s:" % c["id"] for c, _ in batch)

    def vparse(text, batch):
        return steps.extract_json(text)
    v = wf.vote("verify", "voter", claims, 3, vprompt, vparse)
    assert dict(v) == {"C1": "supported", "C2": "unclear", "C3": "unclear"}
    assert {k: len(vs) for k, vs in v.cast.items()} == {"C1": 3, "C2": 0, "C3": 0}
    assert v.requested == {"C1": 3, "C2": 3, "C3": 3}
    assert v.result.ok and wf.dropped == 0


def test_deadline_logs_unrun_items_and_counts_them(tmp_path, fake):
    wf = workflow(tmp_path, deadline=time.time() - 1)
    res = wf.fan_out("work", "worker", items(2), prompt, echo_parse)
    assert res.rows == [] and len(res.not_run_items) == 2 and wf.not_run == 2
    assert wf.agent("one", "worker", "- X:", steps.extract_json, item="goal") is None
    assert wf.last_unit["deadline"] and wf.not_run == 3
    log = (tmp_path / "run" / "run.log").read_text(encoding="utf-8").splitlines()
    assert "work-1\tworker\t-\t0\t0\tdeadline: I1 not started" in log
    assert "one-1\tworker\t-\t0\t0\tdeadline: goal not started" in log
    assert calls(fake) == []
    assert wf.agent("late", "worker", "- X:", steps.extract_json, always=True) == [{"id": "X"}]


def test_artifacts_save_load_forget_write_report(tmp_path, fake):
    wf = workflow(tmp_path)
    wf.save("angles", [1, 2])
    assert wf.load("angles") == [1, 2] and wf.exists("angles")
    assert json.loads((tmp_path / "run" / "angles.json").read_text(encoding="utf-8")) == [1, 2]
    wf.forget("angles", "never-saved")
    assert wf.load("angles") is None and not wf.exists("angles")
    assert wf.write("patches/1.diff", "x\n").read_text(encoding="utf-8") == "x\n"
    for bad in ("../x", "/abs", "a/../../b"):
        with pytest.raises(ValueError):
            wf.write(bad, "")
    with pytest.raises(ValueError):
        wf.save("../x", 1)
    path = wf.report("# R\n")
    assert path == tmp_path / "run" / "report.md" and wf.report_path == path
    assert not list((tmp_path / "run").glob("report-round-*.md"))   # one-round: no copies
    wf.log("a\tnote")
    assert "-\tworkflow\t-\t0\t0\ta note" in (tmp_path / "run" / "run.log").read_text(encoding="utf-8")


def without_seconds(cum):
    """totals() without its seconds field: totals() reads the clock (whole seconds), so
    two calls in a row may straddle a second boundary and only that field can move."""
    return {k: v for k, v in cum.items() if k != "seconds"}


def test_totals_add_to_earlier_invocations(tmp_path, fake):
    run = tmp_path / "run"
    run.mkdir()
    (run / "totals.json").write_text(json.dumps({"agents_run": 5, "tokens": 50, "seconds": 7,
                                                 "invocations": 1}), encoding="utf-8")
    wf = workflow(tmp_path)
    wf.agent("one", "worker", "- X:", steps.extract_json)
    t = wf.totals()
    assert t["agents_run"] == 6 and t["tokens"] == 160 and t["invocations"] == 2 and t["seconds"] >= 7
    again = wf.totals()                                    # idempotent within one invocation
    assert without_seconds(again) == without_seconds(t) and again["seconds"] >= t["seconds"]
    saved = json.loads((run / "totals.json").read_text(encoding="utf-8"))
    assert without_seconds(saved) == without_seconds(t) and saved["seconds"] >= t["seconds"]


def test_steps_are_looked_up_at_call_time(tmp_path, fake, monkeypatch):
    wf = workflow(tmp_path)
    monkeypatch.setattr(steps, "merge_claims", lambda rows, cap: "patched")
    assert wf.steps.merge_claims([], 1) == "patched"
    assert wf.knob("items") == 3 and wf.knob("budget") == 100 and wf.knob("rounds") == 1
    with pytest.raises(KeyError):
        wf.knob("colour")
    with pytest.raises(api.Empty):
        wf.fail("nothing")
    wf.goal_unmet("no fix")
    wf.goal_unmet("later reason")
    assert wf.unmet == "no fix"



# ---------------------------------------------------------------- read and sandbox fences
PROBER = r"""
import json, pathlib
def answer_cwd(p, r, cwd):
    pathlib.Path(cwd, "fix.txt").write_text("fixed\n", encoding="utf-8", newline="\n")
    return 0, "```json\n" + json.dumps({"verdict": "confirmed"}) + "\n```"
"""
NONUTF8_PROBER = r"""
import json, pathlib
def answer_cwd(p, r, cwd):
    pathlib.Path(cwd, "latin.txt").write_bytes(b"caf\xe9\n")     # not valid UTF-8
    return 0, "```json\n" + json.dumps({"verdict": "confirmed"}) + "\n```"
"""
TARGET_ROLES = {"prober": {"file": "roles/prober.md", "fence": "sandbox"},
                "looker": {"file": "roles/looker.md", "fence": "read"}}


def target_workflow(tmp_path, fake, keep=False):
    if shutil.which("git") is None:
        pytest.skip("needs git")
    (fake / "prober.py").write_text(PROBER, encoding="utf-8")
    repo = git_repo(tmp_path / "repo", {"main.py": "print(1)\n"})
    folder = make_workflow(tmp_path / "wf", {"target": "required", "roles": TARGET_ROLES},
                           roles=("prober", "looker"))
    m = manifest.load(folder)
    cfg = {"goal": "g", "depth": "quick", "items": 3, "max_agents": 3, "max_items": 2,
           "timeout_per_item": 100, "retries": 0, "effort": None, "role_effort": {},
           "hours": None, "deadline": None, "rounds": 1, "target": str(repo)}
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)
    sw = swarm.Swarm([sys.executable, str(FAKE)], run, seats=2, timeout=60, backoff=0)
    return api.Workflow(m, cfg, run, sw, goal="g", keep_sandboxes=keep), repo, run


@pytest.fixture
def bash(monkeypatch):
    b = os.environ.get("TEST_BASH") or shutil.which("bash")
    if b:
        monkeypatch.setenv("QWEN_SWARM_BASH", b)


def test_sandbox_units_work_in_a_copy_and_hand_parse_the_patch(tmp_path, fake, bash):
    wf, repo, run = target_workflow(tmp_path, fake)
    res = wf.fan_out("probe", "prober", [{"id": "H1"}, {"id": "H2"}],
                     lambda batch: "probe " + batch[0]["id"],
                     lambda text, batch, patch: [{"id": batch[0]["id"], "patch": patch}],
                     max_items=1)
    assert [r["id"] for r in res.rows] == ["H1", "H2"]
    assert all("+fixed" in r["patch"] for r in res.rows)
    assert "+fixed" in (run / "agents" / "probe-1" / "patch.diff").read_text(encoding="utf-8")
    argv = calls(fake)[0]
    cwd = pathlib.Path(argv[argv.index("-C") + 1])
    assert cwd.parent == run / "sandboxes" and argv[argv.index("--toolset") + 1] == \
        "Read,Edit,Write,Bash,Glob,Grep"
    assert not (repo / "fix.txt").exists()
    assert not (run / "sandboxes" / "probe-1").exists()           # removed when the unit ended
    wt = subprocess.run(["git", "worktree", "list"], cwd=str(repo), capture_output=True,
                        text=True, check=True).stdout
    assert wt.count("\n") == 1
    check = wf.steps.run_cmd("grep -q fixed fix.txt", patch=res.rows[0]["patch"])
    assert check == {"applied": True, "rc": 0, "timed_out": False, "output_tail": ""}
    assert wf.steps.run_cmd("test -f fix.txt")["rc"] != 0          # the target never had it
    assert len(list((run / "cmds").glob("*.json"))) == 2
    assert "\trun_cmd\t0\t" in (run / "run.log").read_text(encoding="utf-8")


def test_run_cmd_results_are_cached(tmp_path, fake, bash):
    wf, repo, run = target_workflow(tmp_path, fake)
    first = wf.steps.run_cmd("echo hi; exit 3")
    (repo / "untracked.txt").write_text("x", encoding="utf-8")       # HEAD did not move
    assert wf.steps.run_cmd("echo hi; exit 3") == first
    assert (run / "run.log").read_text(encoding="utf-8").count("\trun_cmd\t") == 1


def test_non_utf8_patch_flows_through(tmp_path, fake, bash):
    # A patch whose bytes are not valid UTF-8 is carried as lone surrogates by
    # sandbox.diff(); every consumer of it (the unit's rows, an artifact, run_cmd's key
    # and its cache file) takes it, and nothing about a valid-UTF-8 patch changes.
    wf, repo, run = target_workflow(tmp_path, fake)
    (fake / "prober.py").write_text(NONUTF8_PROBER, encoding="utf-8")
    res = wf.fan_out("probe", "prober", [{"id": "H1"}], lambda batch: "probe H1",
                     lambda text, batch, patch: [{"patch": patch}])
    assert res.ok and res.dropped_items == [] and wf.dropped == 0
    (patch,) = [r["patch"] for r in res.rows]
    assert "caf\udce9" in patch                                   # the byte, as a surrogate
    assert b"caf\xe9" in (run / "agents" / "probe-1" / "patch.diff").read_bytes()
    wf.save("rows", res.rows)
    assert b"caf\xe9" in (run / "rows.json").read_bytes()          # the byte, not a substitute
    assert wf.load("rows") == res.rows
    check = wf.steps.run_cmd("exit 0", patch=patch)
    assert check == {"applied": True, "rc": 0, "timed_out": False, "output_tail": ""}
    assert wf.steps.run_cmd("exit 0", patch=patch) == check        # the cache answers it
    assert (run / "run.log").read_text(encoding="utf-8").count("\trun_cmd\t") == 1
    assert len(list((run / "cmds").glob("*.json"))) == 1


def test_keep_sandboxes_leaves_the_copy(tmp_path, fake, bash):
    wf, repo, run = target_workflow(tmp_path, fake, keep=True)
    wf.fan_out("probe", "prober", [{"id": "H1"}], lambda batch: "probe H1",
               lambda text, batch, patch: [{"patch": patch}])
    assert (run / "sandboxes" / "probe-1" / "fix.txt").exists()


def test_read_units_run_in_the_target_and_key_on_its_head(tmp_path, fake, bash):
    wf, repo, run = target_workflow(tmp_path, fake)
    wf.agent("look", "looker", "- X:", steps.extract_json)
    argv = calls(fake)[0]
    assert pathlib.Path(argv[argv.index("-C") + 1]) == repo.resolve()
    assert argv[argv.index("--toolset") + 1] == "Read,Glob,Grep"
    assert wf._fingerprint().startswith("git:")


# ---------------------------------------------------------------- the browser fence
BROWSER_ROLES = {"tester": {"file": "roles/tester.md", "fence": "browser"},
                 "writer": {"file": "roles/writer.md", "fence": "none"}}
SEES_DIR = r"""
import json, os
def answer(p, r):
    return 0, "```json\n" + json.dumps([{"dir": os.environ.get("QWEN_BROWSER_DIR")}]) + "\n```"
"""


def browser_workflow(tmp_path, fake, web_seats=1):
    """A run with one browser role and one plain role, and NO mcp.json at all: the
    browser fence is not a web fence, so such a manifest needs neither mcp nor --target.
    Every role answers with the QWEN_BROWSER_DIR its own session was given."""
    for role in ("tester", "writer"):
        (fake / ("%s.py" % role)).write_text(SEES_DIR, encoding="utf-8")
    folder = make_workflow(tmp_path / "wf", {"roles": BROWSER_ROLES}, roles=("tester", "writer"))
    m = manifest.load(folder)
    cfg = {"goal": "g", "depth": "quick", "items": 3, "max_agents": 3, "max_items": 2,
           "timeout_per_item": 100, "retries": 0, "effort": None, "role_effort": {},
           "hours": None, "deadline": None, "rounds": 1, "target": None,
           "claude_confirm": "opus"}          # wf.claude_check needs the config to allow it
    run = tmp_path / "run"
    run.mkdir(exist_ok=True)
    sw = swarm.Swarm([sys.executable, str(FAKE)], run, seats=2, timeout=60, backoff=0)
    return api.Workflow(m, cfg, run, sw, goal="g", web_seats=web_seats), run


def test_a_browser_unit_is_told_its_own_folder_under_the_run(tmp_path, fake):
    wf, run = browser_workflow(tmp_path, fake)
    res = wf.fan_out("ui", "tester", items(2), prompt,
                     lambda text, batch: steps.extract_json(text), max_items=1)
    got = [r["dir"] for r in res.rows]
    assert got == [str(run / "browser" / "ui-1"), str(run / "browser" / "ui-2")]
    for d in got:                                       # one folder per unit, inside RUN
        assert pathlib.Path(d).parent == run / "browser"
    # wf.browser_dir(unit) is the very path the session was handed, so a report can name it
    assert [str(wf.browser_dir(u)) for u in ("ui-1", "ui-2")] == got
    argv = calls(fake)[0]
    assert "--browser" in argv and "--mcp-config" not in argv


def test_only_a_browser_role_is_given_the_variable(tmp_path, fake):
    wf, run = browser_workflow(tmp_path, fake)
    res = wf.fan_out("note", "writer", items(1), prompt,
                     lambda text, batch: steps.extract_json(text))
    assert [r["dir"] for r in res.rows] == [None]       # a plain unit inherits, nothing added


def test_a_browser_role_runs_at_the_seats_and_needs_no_mcp(tmp_path, fake):
    # A UI suite runs against local URLs, so the fence is not a web fence: no search
    # preflight, no --web-seats cap. The run above was built with no mcp.json at all.
    wf, run = browser_workflow(tmp_path, fake)
    assert wf._seats("tester") is None and wf._seats("writer") is None
    assert wf.mcp is None
    assert wf.fan_out("ui", "tester", items(1), prompt,
                      lambda text, batch: steps.extract_json(text)).ok


# ---------------------------------------------------------------- the web fence's page cache
SEES_PAGE = r"""
import json, os
def answer(p, r):
    return 0, "```json\n" + json.dumps([{"cache": os.environ.get("QWEN_PAGE_CACHE")}]) + "\n```"
"""


def test_web_units_get_the_page_cache_env_and_mcp_json_stays_path_free(tmp_path, fake, monkeypatch):
    # The run's page cache dir reaches the search server through the unit's environment
    # (the `page` tool stores each fetched page under it, once per run). It is NOT in
    # mcp.json: that file is part of every web unit's cache key and must stay path-free.
    (fake / "reader.py").write_text(SEES_PAGE, encoding="utf-8")
    (fake / "worker.py").write_text(SEES_PAGE, encoding="utf-8")
    monkeypatch.setenv("QWEN_SEARCH_URL", "http://192.0.2.1:8888")
    wf = workflow(tmp_path)
    mcp = fences.mcp_config(tmp_path / "run")          # the run's real mcp.json, not "{}"
    wf.mcp = mcp
    res = wf.fan_out("read", "reader", items(1), prompt,
                     lambda text, batch: steps.extract_json(text))
    assert [r["cache"] for r in res.rows] == [str(tmp_path / "run" / "pages")]
    assert (tmp_path / "run" / "pages").is_dir()       # made before the unit started
    plain = wf.fan_out("work", "worker", items(1), prompt,
                       lambda text, batch: steps.extract_json(text))
    assert [r["cache"] for r in plain.rows] == [None]  # only a web-fence unit is given it
    mcp_text = mcp.read_text(encoding="utf-8")
    assert "QWEN_PAGE_CACHE" not in mcp_text and str(tmp_path / "run") not in mcp_text


# ---------------------------------------------------------------- depth by fence

def test_toolless_role_gets_no_subagent_switches_by_default(tmp_path, fake):
    # A fence-none role has no tools at all: depth gives it no switch -- neither the
    # review round nor the delegation nudge. A role with tools (web) keeps both, and
    # --deep on the toolless role can only give it the subagent switch (the runner
    # notes on stderr that the review round needs tools).
    wf = workflow(tmp_path)
    assert wf._deep("worker") == ()
    assert wf._deep("reader") == ("review_round", "subagents")
    wf = workflow(tmp_path, deep=["worker"])              # --deep ROLE: still no tools
    assert wf._deep("worker") == ("subagents",)


def test_toolless_role_keeps_subagents_it_lists(tmp_path, fake):
    roles = dict(ROLES, worker=dict(ROLES["worker"], deep=["subagents_push"]))
    folder = make_workflow(tmp_path / "wf2", {"roles": roles}, roles=("worker", "reader", "voter"))
    wf = workflow(tmp_path)
    wf.manifest = manifest.load(folder)
    assert wf._deep("worker") == ("subagents_push",)
    wf = workflow(tmp_path, deep=["worker"])              # --deep gives the "subagents"
    wf.manifest = manifest.load(folder)                   # switch, as a list naming it
    assert wf._deep("worker") == ("subagents",)           # would -- not the listed push


def test_role_lists_in_config_are_matched_by_name_not_substring(tmp_path, fake):
    wf = workflow(tmp_path, deep="reader,voter", shallow="workers")   # hand-edited strings
    assert wf._deep("worker") == ()                         # fence none: no switch at all
    assert wf._deep("reader") == ("review_round", "subagents")


# ---------------------------------------------------------------- atomic writes

def test_save_and_report_are_atomic(tmp_path, fake, monkeypatch):
    wf = workflow(tmp_path)
    wf.save("rows", [1])
    wf.report("# one\n")
    real = os.replace

    def torn(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", torn)
    with pytest.raises(OSError):
        wf.save("rows", [2])
    with pytest.raises(OSError):
        wf.report("# two\n")
    monkeypatch.setattr(os, "replace", real)
    assert wf.load("rows") == [1]                                   # the old file, whole
    assert (wf.run_dir / "report.md").read_text(encoding="utf-8") == "# one\n"
    assert [p.name for p in wf.run_dir.iterdir() if p.name.endswith(".tmp")] == []
    wf.report("# three\nline\n")                       # the bytes write_text used to write
    assert (wf.run_dir / "report.md").read_bytes() == \
        "# three\nline\n".replace("\n", os.linesep).encode("utf-8")


def test_atomic_write_replaces_whole_files(tmp_path):
    target = tmp_path / "x.json"
    api.atomic_write(target, b"old")
    api.atomic_write(target, b"new")
    assert target.read_bytes() == b"new"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["x.json"]


# ---------------------------------------------------------------- stage= (fixtures)
SEES_FIXTURES = r'''
import json, os
def answer_cwd(p, resumed, cwd):
    staged = os.path.join(cwd, "fixtures")
    have = sorted(os.listdir(staged)) if os.path.isdir(staged) else []
    with open(os.path.join(os.environ["FAKE_SWARM_DIR"], "seen.txt"), "a", encoding="utf-8") as fh:
        fh.write("%s %s %s\n" % ("repair" if resumed else "first", cwd, ",".join(have)))
    if not resumed:
        return 0, "I looked around but wrote no block."      # forces the repair round
    return 0, "```json\n" + json.dumps([{"files": have}]) + "\n```"
'''


def fixtures_dir(tmp_path, files=None):
    d = tmp_path / "fixtures-src"
    d.mkdir(exist_ok=True)
    for name, text in (files or {"a.txt": "one"}).items():
        (d / name).write_text(text, encoding="utf-8")
    return d


def test_stage_copies_the_folder_into_the_unit_cwd_for_every_attempt(tmp_path, fake):
    wf, run = browser_workflow(tmp_path, fake)
    (fake / "tester.py").write_text(SEES_FIXTURES, encoding="utf-8")
    src = fixtures_dir(tmp_path)
    seen_staged = []

    def staged_prompt(batch, staged):
        seen_staged.append(staged)
        return prompt(batch) + "\nfile at %s" % os.path.join(staged, "a.txt")

    res = wf.fan_out("ui", "tester", items(1), staged_prompt,
                     lambda text, batch: steps.extract_json(text), max_items=1, stage=str(src))
    assert res.ok and res.rows[0]["files"] == ["a.txt"]
    unit_dir = run / "agents" / "ui-1"
    assert seen_staged == [str(unit_dir / "fixtures")]          # native, absolute, per unit
    assert str(wf.stage_dir("ui-1")) == seen_staged[0]
    handed = (run / "agents" / "ui-1.prompt.md").read_text(encoding="utf-8")
    assert "file at %s" % (unit_dir / "fixtures" / "a.txt") in handed
    lines = (fake / "seen.txt").read_text(encoding="utf-8").splitlines()
    # the copy is there on the first attempt AND on the repair round, in the same cwd
    assert lines == ["first %s a.txt" % unit_dir, "repair %s a.txt" % unit_dir]


def test_stage_digest_joins_the_cache_key(tmp_path, fake):
    src = fixtures_dir(tmp_path)

    def go():
        wf, _ = browser_workflow(tmp_path, fake)              # a fresh Workflow = a resume
        return wf.fan_out("ui", "tester", items(1), lambda batch, staged: prompt(batch),
                          lambda text, batch: steps.extract_json(text), stage=str(src))

    assert go().ok and len(calls(fake)) == 1
    assert go().units[0]["cached"] and len(calls(fake)) == 1      # same files: cached
    (src / "a.txt").write_text("changed", encoding="utf-8")
    assert not go().units[0]["cached"] and len(calls(fake)) == 2  # a changed fixture re-runs


def test_no_stage_keeps_the_released_key_and_prompt_call(tmp_path, fake):
    wf, run = browser_workflow(tmp_path, fake)
    seen = []
    wf.fan_out("ui", "tester", items(1), lambda batch: seen.append(batch) or prompt(batch),
               lambda text, batch: steps.extract_json(text))
    assert len(seen) == 1                                       # one-argument call, as before
    assert not (run / "agents" / "ui-1" / "fixtures").exists()


def test_agent_stage_takes_a_callable_prompt(tmp_path, fake):
    wf, run = browser_workflow(tmp_path, fake)
    (fake / "tester.py").write_text(SEES_FIXTURES, encoding="utf-8")
    src = fixtures_dir(tmp_path, {"b.txt": "two"})
    got = wf.agent("one", "tester", lambda staged: "stage at %s" % staged,
                   lambda text: steps.extract_json(text), stage=str(src))
    assert got[0]["files"] == ["b.txt"]
    assert (run / "agents" / "one-1.prompt.md").read_text(encoding="utf-8") == \
        "stage at %s" % (run / "agents" / "one-1" / "fixtures")


def test_stage_is_refused_for_a_target_fence(tmp_path, fake):
    wf, repo, run = target_workflow(tmp_path, fake)
    src = fixtures_dir(tmp_path)
    with pytest.raises(ValueError, match="works in --target"):
        wf.agent("look", "looker", "p", steps.extract_json, stage=str(src))
    assert calls(fake) == [] and not (repo / "fixtures").exists()


def test_fan_out_repair_text_reaches_every_unit(tmp_path, fake):
    (fake / "worker.py").write_text(
        "def answer(p, resumed):\n"
        "    return (0, '```json\\n[]\\n```') if resumed else (0, 'prose')\n", encoding="utf-8")
    wf = workflow(tmp_path)
    res = wf.fan_out("work", "worker", items(2), prompt, lambda text, batch: steps.extract_json(text),
                     max_items=1, repair="Again please ({why}).")
    assert res.ok
    for u in ("work-1", "work-2"):
        text = (tmp_path / "run" / "agents" / ("%s.repair.md" % u)).read_text(encoding="utf-8")
        assert text.startswith("Again please (")


def test_agent_repair_text_reaches_the_unit(tmp_path, fake):
    # the same for wf.agent's repair=: the unit's own repair round gets the workflow's
    # text with the parse's reason in place of {why}, and the repaired answer is returned
    (fake / "worker.py").write_text(
        "def answer(p, resumed):\n"
        "    return (0, '```json\\n[{\"id\": \"X\"}]\\n```') if resumed else (0, 'prose')\n",
        encoding="utf-8")
    wf = workflow(tmp_path)
    assert wf.agent("one", "worker", "- X:", lambda text: steps.extract_json(text),
                    repair="Again please ({why}).") == [{"id": "X"}]
    assert wf.last_unit["ok"] and wf.last_unit["name"] == "one-1"
    text = (tmp_path / "run" / "agents" / "one-1.repair.md").read_text(encoding="utf-8")
    assert text.startswith("Again please (")
    assert "{why}" not in text                             # replaced by the parse's reason


# ---------------------------------------------------------------- browser-probe, unit_ids

def test_a_browser_probe_role_gets_its_folder_and_the_eval_flag(tmp_path, fake):
    (fake / "prober.py").write_text(SEES_DIR, encoding="utf-8")
    folder = make_workflow(tmp_path / "wf", {"roles": {
        "prober": {"file": "roles/prober.md", "fence": "browser-probe"}}}, roles=("prober",))
    m = manifest.load(folder)                                  # the manifest accepts the fence
    assert m.roles["prober"].fence == "browser-probe"
    run = tmp_path / "run"
    run.mkdir()
    sw = swarm.Swarm([sys.executable, str(FAKE)], run, seats=1, timeout=60, backoff=0)
    cfg = {"goal": "g", "depth": "quick", "items": 1, "max_agents": 2, "max_items": 1,
           "timeout_per_item": 100, "retries": 0, "effort": None, "role_effort": {},
           "hours": None, "deadline": None, "rounds": 1, "target": None,
           "claude_confirm": "opus"}          # wf.claude_check needs the config to allow it
    wf = api.Workflow(m, cfg, run, sw, goal="g")
    res = wf.fan_out("confirm", "prober", items(1), prompt,
                     lambda text, batch: steps.extract_json(text))
    assert res.rows == [{"dir": str(run / "browser" / "confirm-1")}]
    argv = calls(fake)[0]
    assert "--browser" in argv and "--browser-eval" in argv and "--mcp-config" not in argv
    assert wf._seats("prober") is None                         # not a web fence: --seats


def test_unit_ids_name_units_by_item_and_skipping_one_moves_no_other(tmp_path, fake):
    wf = workflow(tmp_path)
    rows = [{"id": "login"}, {"id": "cart-2"}, {"id": "s3"}]
    res = wf.fan_out("confirm", "worker", rows, prompt,
                     lambda text, batch: steps.extract_json(text), unit_ids=True)
    assert res.ok and sorted(unit_names(fake)) == ["confirm-cart-2", "confirm-login", "confirm-s3"]
    assert all(len(re.findall(r"^- ", (tmp_path / "run" / "agents" / ("%s.prompt.md" % u))
                              .read_text(encoding="utf-8"), re.M)) == 1
               for u in ("confirm-login", "confirm-cart-2", "confirm-s3"))   # one item each
    # one row settled elsewhere and left out: the others keep their names, so their cache
    again = workflow(tmp_path).fan_out("confirm", "worker", [rows[0], rows[2]], prompt,
                                       lambda text, batch: steps.extract_json(text), unit_ids=True)
    assert [u["name"] for u in again.units] == ["confirm-login", "confirm-s3"]
    assert all(u["cached"] for u in again.units) and len(calls(fake)) == 3


def test_unit_ids_in_waves_keep_their_names(tmp_path, fake):
    # more items than --max-agents: later waves of a unit_ids deal keep the id naming,
    # not the wave/place naming an ordinary fan_out falls back to (work-w2-1)
    wf = workflow(tmp_path)                                        # max_agents 3, 8 items
    res = wf.fan_out("confirm", "worker", items(8), prompt, echo_parse, unit_ids=True)
    assert res.ok and len(res.units) == 8
    assert [u["name"] for u in res.units] == ["confirm-I%d" % i for i in range(1, 9)]
    assert sorted(unit_names(fake)) == sorted("confirm-I%d" % i for i in range(1, 9))


def test_unit_ids_are_refused_when_they_cannot_name_files(tmp_path, fake):
    wf = workflow(tmp_path)
    parse = lambda text, batch: steps.extract_json(text)          # noqa: E731
    with pytest.raises(ValueError, match="differ by more than case"):
        wf.fan_out("confirm", "worker", [{"id": "Login"}, {"id": "login"}], prompt, parse,
                   unit_ids=True)
    with pytest.raises(ValueError, match=r"\[A-Za-z0-9._-\]"):
        wf.fan_out("confirm", "worker", [{"id": "a b"}], prompt, parse, unit_ids=True)
    assert calls(fake) == []


def test_unit_ids_refuse_a_trailing_dot(tmp_path, fake):
    # Windows strips a trailing dot from a file name: confirm-a. and confirm-a would
    # name the same unit, so an id ending in '.' is refused like an unusable character
    wf = workflow(tmp_path)
    with pytest.raises(ValueError, match=r"do not end in '\.'"):
        wf.fan_out("confirm", "worker", [{"id": "login"}, {"id": "login."}], prompt,
                   lambda text, batch: steps.extract_json(text), unit_ids=True)
    assert calls(fake) == []


def test_unit_ids_name_the_deadline_lines_too(tmp_path, fake):
    wf = workflow(tmp_path, deadline=time.time() - 1)
    res = wf.fan_out("confirm", "worker", [{"id": "login"}], prompt,
                     lambda text, batch: steps.extract_json(text), unit_ids=True)
    assert res.not_run_items == [{"id": "login"}]
    log = (tmp_path / "run" / "run.log").read_text(encoding="utf-8")
    assert "confirm-login\tworker\t-\t0\t0\tdeadline: login not started" in log


# ------------------------------------------------ one phase per fan_out call
def test_fan_out_of_no_items_makes_no_calls(tmp_path, fake, monkeypatch):
    phases = []
    real = swarm.Swarm.run_phase
    monkeypatch.setattr(swarm.Swarm, "run_phase",
                        lambda self, units, seats=None, label=None: (
                            phases.append(len(units)),
                            real(self, units, seats=seats, label=label))[1])
    wf = workflow(tmp_path)
    res = wf.fan_out("work", "worker", [], prompt, echo_parse)
    assert phases == []                                      # nothing to run: no phase at all
    assert res.rows == [] and res.units == [] and res.dropped_items == []
    assert res.not_run_items == [] and res.ok and wf.not_run == 0
    assert calls(fake) == []


SLOW_FIRST = r'''
import json, re, time
def answer(p, r):
    if "I1:" in p:                       # work-1's batch alone (round-robin: I1, I5)
        time.sleep(1.5)
    ids = re.findall(r"^- (\S+):", p, re.M)
    return 0, "```json\n" + json.dumps([{"id": i} for i in ids]) + "\n```"
'''


def test_fan_out_runs_one_phase(tmp_path, fake, monkeypatch):
    # 20 items dealt 4 agents x 2 items: three deal groups of 8+8+4 items = 12 units, and
    # exactly ONE phase for all of them. The names are the ones the old per-wave code
    # produced (name-k, then name-wW-k) -- the group number only ever names units now.
    phases = []
    real = swarm.Swarm.run_phase

    def counting(self, units, seats=None, label=None):      # the real signature it stands in for
        phases.append([u.name for u in units])
        return real(self, units, seats=seats, label=label)

    monkeypatch.setattr(swarm.Swarm, "run_phase", counting)
    wf = workflow(tmp_path, max_agents=4, max_items=2)
    res = wf.fan_out("work", "worker", items(20), prompt, echo_parse)
    assert len(phases) == 1
    assert phases[0] == ["work-1", "work-2", "work-3", "work-4",
                         "work-w2-1", "work-w2-2", "work-w2-3", "work-w2-4",
                         "work-w3-1", "work-w3-2", "work-w3-3", "work-w3-4"]
    assert res.ok and len(res.units) == 12
    assert sorted(unit_names(fake)) == phases[0]
    assert sorted(r["id"] for r in res.rows) == sorted("I%d" % i for i in range(1, 21))


def test_a_workflows_label_reaches_the_phase(tmp_path, fake, monkeypatch):
    """The three public calls that make a phase -- agent, fan_out and, through fan_out,
    vote -- hand the workflow's `label=` straight to run_phase, which puts it on the
    phase_start the watch page shows. A call that names nothing sends no keyword at all
    (api._phase leaves it out), which is both how a stand-in swarm written before labels
    keeps working and how the engine comes to number the phase "phase N" itself."""
    seen = []
    real = swarm.Swarm.run_phase

    def recording(self, units, seats=None, label="NOT GIVEN"):
        seen.append(label)
        return real(self, units, seats=seats, label=None if label == "NOT GIVEN" else label)

    monkeypatch.setattr(swarm.Swarm, "run_phase", recording)
    wf = workflow(tmp_path)
    wf.agent("plan", "worker", "- P:", steps.extract_json, label="round 1: plan")
    wf.fan_out("work", "worker", items(2), prompt, echo_parse, label="round 1: test")

    def vprompt(batch):
        return "\n".join("- %s:" % c["id"] for c, _ in batch)

    wf.vote("verify", "voter", [{"id": "C1"}, {"id": "C2"}], 2, vprompt,
            lambda text, batch: steps.extract_json(text), label="round 1: vote")
    assert seen == ["round 1: plan", "round 1: test", "round 1: vote"]
    wf.agent("alone", "worker", "- A:", steps.extract_json)             # nobody named it
    assert seen[3] == "NOT GIVEN", seen                                  # no keyword was sent
    # and the labels are what the page reads: the same words in events.jsonl, with the
    # engine numbering the phase nobody named -- over all four phases, labels included
    evs = [json.loads(x) for x in (tmp_path / "run" / "events.jsonl")
           .read_text(encoding="utf-8").splitlines()]
    assert [e["label"] for e in evs if e["kind"] == "phase_start"] == [
        "round 1: plan", "round 1: test", "round 1: vote", "phase 4"]


def test_slow_unit_does_not_hold_back_later_units(tmp_path, fake):
    # seats 2 over 8 items (max_agents 3 x max_items 2): work-1 sleeps 1.5 s, and the
    # units the old second wave queued behind it run WHILE it sleeps -- events.jsonl
    # says so. Seats are the only concurrency limit; a slow unit holds no one else up.
    (fake / "worker.py").write_text(SLOW_FIRST, encoding="utf-8")
    wf = workflow(tmp_path)
    res = wf.fan_out("work", "worker", items(8), prompt, echo_parse)
    assert res.ok and sorted(r["id"] for r in res.rows) == ["I%d" % i for i in range(1, 9)]
    done = [json.loads(x)["unit"] for x in
            (tmp_path / "run" / "events.jsonl").read_text(encoding="utf-8").splitlines()
            if json.loads(x)["kind"] == "unit_done"]
    assert {"work-w2-1", "work-w2-2"} <= set(done)
    assert done.index("work-w2-1") < done.index("work-1")
    assert done.index("work-w2-2") < done.index("work-1")


def test_deadline_marks_only_units_that_would_start_late(tmp_path, fake, monkeypatch):
    # 2 agents x 1 item, so 5 items form three deal groups (not the one the old wave
    # code saw). Seats 1, agents that hold 1.2 s, a deadline ~0.6 s into the call:
    # work-1 is cached, work-2 starts before the deadline and holds its seat through it,
    # and by the time the seat frees the deadline has passed -- yet the cached unit of
    # the SECOND group, work-w2-1, is still served and its rows count (the old code
    # skipped the whole wave, cached units included), while work-w2-2/work-w3-1 -- the
    # uncached units that would start late -- are marked deadline instead of dropped,
    # each of their items with its own run.log line and no agent call.
    warm = workflow(tmp_path, max_agents=2, max_items=1)
    # the filler item keeps work-2's real [I2] prompt out of the cache: work-2 is then
    # the one uncached unit that runs across the deadline. The deadline is 2x under the
    # 1.2 s an agent holds its seat, so the crossings are not near a coin-flip.
    assert warm.fan_out("work", "worker", [{"id": "I1"}, {"id": "X"}, {"id": "I3"}],
                        prompt, echo_parse).ok
    monkeypatch.setenv("FAKE_SWARM_SLEEP", "1.2")
    calls_before = len(calls(fake))
    wf = workflow(tmp_path, deadline=time.time() + 0.6, max_agents=2, max_items=1)
    wf.sw.seats = 1
    res = wf.fan_out("work", "worker", items(5), prompt, echo_parse)
    assert [u["name"] for u in res.units] == ["work-1", "work-2", "work-w2-1",
                                               "work-w2-2", "work-w3-1"]
    assert res.units[0]["cached"] and res.units[1]["ok"] and not res.units[1]["cached"]
    assert res.units[2]["cached"] and res.units[2]["ok"]     # served past the deadline
    assert res.units[3]["deadline"] and res.units[4]["deadline"]
    assert res.not_run_items == [{"id": "I4"}, {"id": "I5"}] and wf.not_run == 2
    assert not res.dropped_items and wf.dropped == 0
    assert [r["id"] for r in res.rows] == ["I1", "I2", "I3"]  # the served unit's rows count
    assert len(calls(fake)) == calls_before + 1               # only work-2 ever ran
    log = (tmp_path / "run" / "run.log").read_text(encoding="utf-8")
    for line in ("work-w2-2\tworker\t-\t0\t0\tdeadline: I4 not started",
                 "work-w3-1\tworker\t-\t0\t0\tdeadline: I5 not started"):
        assert log.count(line) == 1                          # one deadline line per item
