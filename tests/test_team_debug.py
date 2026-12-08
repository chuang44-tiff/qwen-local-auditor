"""Debugger episodes (spec 5.4): two read-only turns in parallel, then admission in the
episode's worker; strikes once per round; the episode cap stops the part."""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import sys
import threading
import time

import pytest

from lib.team import agents, judge, loop
from test_team_loop import _HEAD, _make, nt_skip

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

# api edits a file every round but never writes done.txt (so it fails the same check
# and is "stuck"); ui is done on its first call. The coder saves every prompt it saw.
_CODER = _HEAD + '''
def answer_cwd(prompt, resumed, cwd):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    pid = os.path.basename(cwd.rstrip("/"))
    call = _calls(d, "coder-calls-" + pid)
    with open(os.path.join(cwd, "src", pid, "log.txt"), "a") as fh:
        fh.write("attempt " + str(call) + "\\n")
    if pid != "api":
        _done(cwd, pid)
    with open(d / ("prompt-%s-%d" % (pid, call)), "w") as fh:
        fh.write(prompt)
    return 0, "wrote " + pid
'''

_CAND = ("import pathlib\\n\\n\\ndef test_%s():\\n"
         "    assert pathlib.Path('src/api/done.txt').exists()\\n")


def _debugger(d1_body, d2_body):
    """A team-debugger behaviour: d1's prompt names a candidate directory (CANDIDATES:),
    d2's does not."""
    return _HEAD + '''
def answer(prompt, resumed):
    d = pathlib.Path(os.environ["FAKE_SWARM_DIR"])
    k = 1 if "CANDIDATES:" in prompt else 2
    m_cand = re.search(r"ONLY under (\\S+) --", prompt)
    if k == 1:
''' + d1_body + '''    else:
''' + d2_body


_PLAIN = _debugger("        return 0, 'DIAGNOSIS: d1 says the code is wrong\\nCANDIDATES: none'\n",
                   "        return 0, 'd2 says the check is wrong'\n")


def _go(tmp_path, monkeypatch, debugger=_PLAIN, judge_src=None, **kw):
    roles = {"team-coder": _CODER, "team-debugger": debugger}
    if judge_src:
        roles["team-judge"] = judge_src
    return _make(tmp_path, monkeypatch, roles=roles,
                 knobs=loop.Knobs(roles=True, **kw))


def _calls_of(fake, role):
    f = fake / "calls.jsonl"
    out = []
    for line in f.read_text().splitlines():
        argv = json.loads(line)
        if pathlib.Path(argv[argv.index("--role-file") + 1]).stem == role:
            out.append(argv)
    return out


# -------------------------------------------------------------------------- argv
def _launcher(tmp_path):
    return agents.Launcher([sys.executable, "-c", "pass"], str(tmp_path / "root"),
                           str(tmp_path / "repo"), 600, 900)


def test_debugger_argv_d1_edits_only_its_candidate_dir(tmp_path):
    L = _launcher(tmp_path)
    cand = str(tmp_path / "cand")
    argv = L.debugger_argv(types_part(), str(tmp_path / "clone"), cand, "p.md", 1)
    assert argv[argv.index("--role-file") + 1] == os.path.join(L.roles_dir,
                                                               "team-debugger.md")
    assert "Edit(" in argv[argv.index("-t") + 1] and "cand" in argv[argv.index("-t") + 1]
    assert argv[argv.index("-D") + 1] == cand
    assert "--resume" not in argv and argv[-2:] == ["-D", cand]
    assert argv[argv.index("-f") + 1] == "p.md"
    assert os.path.isfile(os.path.join(L.roles_dir, "team-debugger.md"))


def test_debugger_argv_d2_is_read_only(tmp_path):
    L = _launcher(tmp_path)
    argv = L.debugger_argv(types_part(), str(tmp_path / "clone"), None, "p.md", 2)
    assert argv[argv.index("--toolset") + 1] == "Read,Glob,Grep"
    assert argv[argv.index("-t") + 1] == "Read,Glob,Grep"
    assert "-D" not in argv and "--resume" not in argv


def types_part():
    import types
    return types.SimpleNamespace(id="api", owns=["src/api/"])


# ------------------------------------------------------------------- loop wiring
@nt_skip
def test_episode_runs_two_debuggers_parallel(tmp_path, monkeypatch):
    both = _debugger(
        "        (d / 'dbg-start-1').write_text('x')\n"
        "        t = time.time() + 8\n"
        "        while not (d / 'dbg-start-2').exists() and time.time() < t:\n"
        "            time.sleep(0.02)\n"
        "        (d / 'dbg-saw-2').write_text(str((d / 'dbg-start-2').exists()))\n"
        "        return 0, 'DIAGNOSIS: one\\nCANDIDATES: none'\n",
        "        (d / 'dbg-start-2').write_text('x')\n"
        "        t = time.time() + 8\n"
        "        while not (d / 'dbg-start-1').exists() and time.time() < t:\n"
        "            time.sleep(0.02)\n"
        "        (d / 'dbg-saw-1').write_text(str((d / 'dbg-start-1').exists()))\n"
        "        return 0, 'two'\n")
    run, _root, _repo, fake = _go(tmp_path, monkeypatch, both, debug_episodes=1)
    assert run.build() == "parts stopped"
    assert (fake / "dbg-saw-2").read_text() == "True"
    assert (fake / "dbg-saw-1").read_text() == "True"
    assert run.parts["api"].episodes == 1


@nt_skip
def test_d2_has_no_candidate_dir_and_no_edit_grant(tmp_path, monkeypatch):
    run, root, _repo, fake = _go(tmp_path, monkeypatch, debug_episodes=1)
    run.build()
    calls = [a for a in _calls_of(fake, "team-debugger")
             if os.path.basename(a[a.index("-C") + 1]) == "api"]
    assert len(calls) == 2
    d1 = [a for a in calls if "-D" in a]
    d2 = [a for a in calls if "-D" not in a]
    assert len(d1) == 1 and len(d2) == 1
    assert d1[0][d1[0].index("-D") + 1].endswith("-d1") and "api-" in d1[0][d1[0].index("-D") + 1]
    assert d2[0][d2[0].index("-t") + 1] == "Read,Glob,Grep"
    assert "Edit" not in d2[0][d2[0].index("--toolset") + 1]
    assert all("--resume" not in a for a in calls)
    jd = root / "parts" / "api" / "judge"
    assert list(jd.glob("*-d1/reply.md")) and list(jd.glob("*-d2/reply.md"))
    assert not list((root / "judge-cand").glob("api-*-d2"))


@nt_skip
def test_admission_in_worker_and_capped(tmp_path, monkeypatch):
    cands = _debugger(
        "        p = pathlib.Path(m_cand.group(1))\n"
        "        p.mkdir(parents=True, exist_ok=True)\n"
        "        for name in ('a', 'b', 'c'):\n"
        "            (p / ('test_%s.py' % name)).write_text(CAND % name)\n"
        "        return 0, 'DIAGNOSIS: never done\\nCANDIDATES: test_a.py test_b.py test_c.py'\n",
        "        return 0, 'fine'\n").replace("def answer(", "CAND = '''" + _CAND.replace(
            "\\n", "\\n") + "'''\n\ndef answer(", 1)
    seen = []
    real = judge.admit

    def spy(*args, **kw):
        seen.append((threading.current_thread().name, kw.get("max_admit")))
        return real(*args, **kw)
    monkeypatch.setattr(judge, "admit", spy)
    run, _root, _repo, _fake = _go(tmp_path, monkeypatch, cands, debug_episodes=1,
                                   judge_candidates=1)
    run.build()
    assert seen and all(name != "MainThread" for name, _cap in seen)
    assert (threading.main_thread().name, 1) not in seen
    ep = run.debug_runs
    assert len(ep) == 1
    assert sum(1 for a in ep[0]["admissions"] if a.admitted) == 1
    assert len(ep[0]["admissions"]) == 3
    assert any(cap == 1 for _n, cap in seen)


@nt_skip
def test_diagnoses_scrubbed(tmp_path, monkeypatch):
    dbg = _debugger(
        "        return 0, ('DIAGNOSIS: <thinking>SECRETONE</thinking> the logic is wrong\\n'\n"
        "                   'CANDIDATES: none')\n",
        "        return 0, ('<thinking>SECRETTWO</thinking> a peer lacks the export\\n'\n"
        "                   'REQUEST: src/ui/x.py | export Y | api needs it')\n")
    judge_think = _HEAD + '''
def answer(prompt, resumed):
    return 0, "DIAGNOSIS: <thinking>SECRETJUDGE</thinking> judged\\nCANDIDATES: none"
'''
    run, _root, _repo, fake = _go(tmp_path, monkeypatch, dbg, judge_src=judge_think,
                                  debug_episodes=1)
    run.build()
    text = (fake / "prompt-api-3").read_text()
    assert "Debugger diagnosis" in text
    assert "the logic is wrong" in text and "a peer lacks the export" in text
    assert "export Y" in text
    assert "SECRETONE" not in text and "SECRETTWO" not in text
    assert all("<thinking>" not in d and "SECRETJUDGE" not in d
               for d in run.parts["api"].diagnoses)


@nt_skip
def test_episode_cap_stops_part(tmp_path, monkeypatch):
    run, root, _repo, fake = _go(tmp_path, monkeypatch, debug_episodes=2, max_rounds=12)
    assert run.build() == "parts stopped"
    # a part-local stop: the run-level stop stays empty, the part says why, every
    # episode is counted and the round after it said the checks still failed
    import json
    data = json.loads((root / "state.json").read_text(encoding="utf-8"))
    assert data["stop"] == "" and data["debug_runs"] == 2
    assert data["parts"]["api"]["stopped"] == "debug episodes api"
    assert data["parts"]["api"]["state"] == "stopped"
    assert data["parts"]["api"]["episodes"] == 2
    assert [e["fixed"] for e in run.debug_runs if e["part"] == "api"] == [False, False]
    st = run.parts["api"]
    assert st.stopped == "debug episodes api" and st.state == "stopped"
    assert st.episodes == 2
    assert run.parts["ui"].ready
    assert len(_calls_of(fake, "team-debugger")) == 4
    assert (fake / "coder-calls-api").read_text() == "6"


@nt_skip
def test_strikes_once_per_round(tmp_path, monkeypatch):
    run, _root, _repo, fake = _go(tmp_path, monkeypatch, debug_episodes=1)
    run.build()
    judges = [a for a in _calls_of(fake, "team-judge")
              if os.path.basename(a[a.index("-C") + 1]) == "api"]
    assert len(_calls_of(fake, "team-debugger")) == 2
    assert judges
    assert run.parts["api"].strikes == {"api.1": len(judges)}


@nt_skip
def test_interrupt_during_debug_episode(tmp_path, monkeypatch):
    hang = _debugger(
        "        (d / 'dbg-hang-1').write_text('x')\n"
        "        time.sleep(20)\n        return 0, ''\n",
        "        (d / 'dbg-hang-2').write_text('x')\n"
        "        time.sleep(20)\n        return 0, ''\n")
    calls = []
    real = judge.admit
    monkeypatch.setattr(judge, "admit", lambda *a, **k: (calls.append(1) if k.get("max_admit") else None) or real(*a, **k))
    run, _root, _repo, fake = _go(tmp_path, monkeypatch, hang, debug_episodes=1)

    def stopper():
        end = time.time() + 20
        while not ((fake / "dbg-hang-1").exists() and (fake / "dbg-hang-2").exists()):
            if time.time() > end:
                return
            time.sleep(0.02)
        run.interrupt()
    threading.Thread(target=stopper, daemon=True).start()
    started = time.time()
    assert run.build() == "interrupted"
    assert time.time() - started < 15
    assert not run.parts["api"].ready and run.parts["api"].busy == ""
    assert calls == []                      # no admission after an interrupt


@nt_skip
def test_debug_prompt_names_admitted_test_ids(tmp_path, monkeypatch):
    """Spec 5.4: the next coder prompt carries the newly admitted tests."""
    cands = _debugger(
        "        p = pathlib.Path(m_cand.group(1))\n"
        "        p.mkdir(parents=True, exist_ok=True)\n"
        "        (p / 'test_a.py').write_text(CAND % 'a')\n"
        "        return 0, 'DIAGNOSIS: never done\\nCANDIDATES: test_a.py'\n",
        "        return 0, 'fine'\n").replace("def answer(", "CAND = '''" + _CAND + "'''\n\ndef answer(", 1)
    run, _root, _repo, fake = _go(tmp_path, monkeypatch, cands, debug_episodes=1)
    run.build()
    ids = [a.check_id for a in run.debug_runs[0]["admissions"] if a.admitted]
    assert ids
    text = (fake / "prompt-api-3").read_text()
    assert "pin this" in text and ids[0] in text
    assert ids[0] not in " ".join(t for _a, t in run.debug_runs[0]["diagnoses"])


@nt_skip
def test_diagnoses_drop_stray_reasoning_tags(tmp_path, monkeypatch):
    """M1: a closing tag with no opener takes everything before it out of a debugger
    diagnosis and out of the roles judge diagnosis."""
    dbg = _debugger(
        "        return 0, 'LEAKONE</think>DIAGNOSIS: the logic is wrong\\nCANDIDATES: none'\n",
        "        return 0, 'LEAKTWO</think>a peer lacks the export'\n")
    judge_think = _HEAD + '''
def answer(prompt, resumed):
    return 0, "LEAKJUDGE</think>DIAGNOSIS: judged\\nCANDIDATES: none"
'''
    run, _root, _repo, fake = _go(tmp_path, monkeypatch, dbg, judge_src=judge_think,
                                  debug_episodes=1)
    run.build()
    text = (fake / "prompt-api-3").read_text()
    assert "the logic is wrong" in text and "a peer lacks the export" in text
    assert "LEAKONE" not in text and "LEAKTWO" not in text
    assert all("LEAKJUDGE" not in d for d in run.parts["api"].diagnoses)
