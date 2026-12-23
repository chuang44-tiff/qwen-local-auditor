"""What an agent leaves running ends with its run on Windows (lib/leftovers.py)."""
import contextlib
import json
import os
import pathlib
import subprocess
import sys
import time

import pytest
from test_messaging_wiring import (
    AGENT,
    BASH,
    _base_env,
    base_url,
    fake_dirs,
    posix,
    server,  # noqa: F401
    stream_env,
    watch_cache,
    witness_fake,
)
from test_stream_driver import Run

from lib import leftovers, notes
from lib.team import relay

pytestmark = pytest.mark.skipif(os.name != "nt", reason="Windows Job Objects")

SLEEP = "import time; time.sleep(300)"
# waits for a file, then starts a sleeper and writes its pid: a server's late worker
LATE = ("import os,subprocess,sys,time\n"
        "while not os.path.exists(sys.argv[1]): time.sleep(.05)\n"
        "p = subprocess.Popen([sys.executable, '-c', %r])\n"
        "open(sys.argv[1] + '.tmp', 'w').write(str(p.pid))\n"
        "os.replace(sys.argv[1] + '.tmp', sys.argv[1] + '.pid')\n"
        "time.sleep(300)" % SLEEP)


def gone(pid, timeout=10):
    deadline = time.monotonic() + timeout
    while notes.pid_alive(pid):
        if time.monotonic() > deadline:
            return False
        time.sleep(0.05)
    return True


def stop(*pids):
    for pid in pids:
        with contextlib.suppress(OSError):
            os.kill(pid, 9)


@pytest.fixture
def sleeper():
    p = subprocess.Popen([sys.executable, "-c", SLEEP])
    yield p
    p.kill()
    p.wait()


def test_a_killed_driver_takes_everything_with_it(tmp_path):
    run = Run(tmp_path, mode="spawn_child")
    try:
        run.marker("m_tool_waited")
        pids = run.pids()
        run.p.kill()                                  # what --timeout does on Windows
        run.p.wait()
        assert gone(pids["pid"]) and gone(pids["child_pid"])
    finally:
        stop(pids["child_pid"])
        run.cleanup()


def test_a_leftover_lives_between_calls_and_ends_with_the_run(tmp_path):
    run = Run(tmp_path, mode="spawn_child", gated=False)
    child = None
    try:
        assert run.p.wait(60) == 0                    # not wait(): the child has its stderr
        child = run.pids()["child_pid"]
        assert notes.pid_alive(child)                 # a review or next round may need it
        notes.close_inbox(str(run.inbox), "run_ended")
        assert gone(child)
    finally:
        if child:
            stop(child)
        run.cleanup()


@pytest.mark.parametrize("extra_args", [[], ["--review-round"]], ids=["plain", "review"])
def test_nothing_is_left_after_a_qwen_agent_run(tmp_path, server, extra_args):   # noqa: F811
    fake, _witness = witness_fake(tmp_path)
    pid_file = tmp_path / "fake.pid"
    extra = {"QWEN_WATCH": "1", "QWEN_WATCH_NOSERVE": "1", "TMPDIR": posix(tmp_path),
             "XDG_CACHE_HOME": posix(watch_cache(tmp_path)),
             "QWEN_BASE_URL": base_url(server), "QWEN_CLAUDE_BIN": posix(fake)}
    extra.update(stream_env(*fake_dirs(tmp_path), gated=False))
    extra.update(FAKE_STREAM_MODE="spawn_child", FAKE_PID_FILE=str(pid_file))
    p = subprocess.run([BASH, posix(AGENT), "--warn-denials", *extra_args, "fix the thing"],
                       env=_base_env(tmp_path, extra), stdout=subprocess.PIPE,
                       stderr=subprocess.PIPE, encoding="utf-8", errors="replace",
                       cwd=str(tmp_path), timeout=90)
    assert p.returncode == 0, p.stdout + p.stderr
    child = json.loads(pid_file.read_text())["child_pid"]
    assert child and gone(child, 1)
    assert not list(tmp_path.glob("qwen-agent.*"))            # its files are free again


def test_the_list_that_cannot_be_written_ends_them_at_once(tmp_path):
    run = Run(tmp_path, mode="spawn_child", gated=False, start=False)
    (run.inbox / leftovers.FILE).mkdir()
    try:
        run.launch()
        assert run.wait() == 0, run.stderr
        assert gone(run.pids()["child_pid"])
    finally:
        run.cleanup()


def test_a_job_that_is_left_reports_its_members(tmp_path, sleeper):
    job = leftovers.Job()
    job.add(sleeper)
    job.leave(str(tmp_path))
    assert sleeper.poll() is None
    assert (tmp_path / leftovers.FILE).read_text().split()[0] == str(sleeper.pid)
    leftovers.end(str(tmp_path))
    assert sleeper.wait(10) is not None
    assert not (tmp_path / leftovers.FILE).exists()


def test_a_reused_pid_is_not_touched(tmp_path, sleeper):
    born = leftovers.started(sleeper.pid)
    (tmp_path / leftovers.FILE).write_text("%d %d\njunk\n-4 x\n0 0\n" % (sleeper.pid, born - 1))
    leftovers.end(str(tmp_path))
    time.sleep(0.5)
    assert sleeper.poll() is None


def test_what_a_leftover_started_later_ends_too(tmp_path):
    flag = tmp_path / "go"
    p = subprocess.Popen([sys.executable, "-c", LATE, str(flag)])
    late = None
    try:
        job = leftovers.Job()
        job.add(p)
        job.leave(str(tmp_path))
        flag.touch()
        pid_file = pathlib.Path(str(flag) + ".pid")
        deadline = time.monotonic() + 20
        while not pid_file.exists():
            assert time.monotonic() < deadline
            time.sleep(0.05)
        late = int(pid_file.read_text())
        leftovers.end(str(tmp_path))
        assert p.wait(10) is not None and gone(late)
    finally:
        p.kill()
        if late:
            stop(late)


def test_an_older_process_with_a_stale_parent_pid_is_no_child():
    # (pid, parent pid, started): 30 is a child of 10; 20 names a dead parent whose
    # number 10 has now; 40 is 30's child
    table = [(10, 1, 100), (20, 10, 50), (30, 10, 150), (40, 30, 160), (50, 2, 170)]
    assert leftovers.tree({10: 100}, table) == {10: 100, 30: 150, 40: 160}


def test_the_team_ends_its_agents_leftovers(tmp_path, sleeper):
    team = relay.TeamRelay(str(tmp_path), "run")
    team.add_agent("coder")
    job = leftovers.Job()
    job.add(sleeper)
    job.leave(team.inbox("coder"))
    team.stop()
    assert sleeper.wait(10) is not None
