"""Regression tests for the #1695 teardown-freeze fail-fast.

The CI freeze: the xdist controller stops progressing after the last test —
first in ``gc.collect()`` during session cleanup, later idle in the execnet
shutdown handshake — and #1698's unconfigure-armed, one-process ``exit=True``
watchdog left the job hanging until the 20-minute timeout (stacks dumped,
orphan uv/pytest/python processes killed by the runner at cleanup). The fix
is the quiet-time watchdog in ``_ci_teardown_watchdog.py``: over
``APX_TEARDOWN_DUMP_TIMEOUT`` (default 120 s) with no test report, dump every
thread's stack and SIGKILL the whole process group.

These tests run child processes with a short quiet timeout: a blocked
teardown dies fast with the dump on stderr, a healthy teardown is untouched,
and the kill takes every process in the group — the one-process exit that
left siblings holding the job open is the #1698 failure mode this must not
regress to.
"""

from __future__ import annotations

import contextlib
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

_TESTS_DIR = Path(__file__).resolve().parent

# The child's conftest mirrors the controller-side wiring in tests/conftest.py
# (report-driven re-arm). os.setsid() puts the child in its own process group
# so the watchdog's SIGKILL cannot reach the pytest process running these
# tests. {block} adds a config cleanup that blocks session teardown — cleanups
# run after all pytest_unconfigure hooks, exactly where the freeze was caught,
# and after the last report, so the quiet watchdog covers the window.
_CHILD_CONFTEST = """\
import os
import sys
import time

os.setsid()

sys.path.insert(0, {tests_dir!r})
from _ci_teardown_watchdog import arm_progress_watchdog


def pytest_runtest_logreport(report):
    arm_progress_watchdog()


def pytest_configure(config):
    {block}
"""

_BLOCKING_CLEANUP = "config.add_cleanup(lambda: time.sleep(600))"

_CHILD_TEST = """\
def test_ok():
    assert True
"""

# A child that arms the watchdog directly (no pytest) next to a sibling
# process in the same group, to prove the kill is a group kill.
_GROUP_KILL_CHILD = """\
import os
import subprocess
import sys
import time

os.setsid()

sleeper = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(300)"])
with open({pidfile!r}, "w") as f:
    f.write(str(sleeper.pid))

sys.path.insert(0, {tests_dir!r})
from _ci_teardown_watchdog import arm_progress_watchdog

arm_progress_watchdog()
time.sleep(300)
"""


def _write_child(tmp_path: Path, block: str = "pass") -> None:
    (tmp_path / "conftest.py").write_text(
        _CHILD_CONFTEST.format(tests_dir=str(_TESTS_DIR), block=block)
    )
    (tmp_path / "test_ok.py").write_text(_CHILD_TEST)


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="POSIX process groups")
def test_frozen_teardown_dumps_stack_and_kills_group(tmp_path: Path) -> None:
    _write_child(tmp_path, block=_BLOCKING_CLEANUP)

    env = dict(os.environ, CI="1", APX_TEARDOWN_DUMP_TIMEOUT="2")
    started = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    elapsed = time.monotonic() - started

    # The watchdog fired: the faulthandler dump header is on the real stderr
    # (subprocess's stderr pipe), and the kill fails the run by signal.
    assert "Timeout (0:00:02)" in proc.stderr, (
        f"no teardown dump on stderr (rc={proc.returncode}); "
        f"stderr tail:\n{proc.stderr[-2000:]}"
    )
    assert proc.returncode == -signal.SIGKILL, (
        f"child exited {proc.returncode}, not SIGKILL — a frozen teardown "
        f"would fail no CI job; stderr tail:\n{proc.stderr[-2000:]}"
    )
    # Fast-fail: the blocked teardown cannot hold the job for minutes.
    assert elapsed < 60, f"child took {elapsed:.1f}s to die; watchdog did not fire"


@pytest.mark.skipif(not hasattr(os, "killpg"), reason="POSIX process groups")
def test_group_kill_takes_sibling_processes(tmp_path: Path) -> None:
    pidfile = tmp_path / "sleeper.pid"
    script = tmp_path / "child.py"
    script.write_text(
        _GROUP_KILL_CHILD.format(tests_dir=str(_TESTS_DIR), pidfile=str(pidfile))
    )

    env = dict(os.environ, APX_TEARDOWN_DUMP_TIMEOUT="2")
    proc = subprocess.run(
        [sys.executable, str(script)],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )

    assert "Timeout (0:00:02)" in proc.stderr, (
        f"no dump on stderr (rc={proc.returncode}); stderr tail:\n{proc.stderr[-2000:]}"
    )
    assert proc.returncode == -signal.SIGKILL, f"child exited {proc.returncode}"

    # The sibling in the same group must be gone: #1698's exit=True left it
    # alive holding the step's output pipes, which is what held the job.
    sleeper_pid = int(pidfile.read_text())
    try:
        for _ in range(50):  # up to ~5s for the reaper to collect the orphan
            try:
                os.kill(sleeper_pid, 0)
            except ProcessLookupError:
                break
            time.sleep(0.1)
        else:
            pytest.fail(f"sibling process {sleeper_pid} outlived the group kill")
    finally:
        with contextlib.suppress(ProcessLookupError):
            os.kill(sleeper_pid, signal.SIGKILL)


def test_healthy_teardown_is_untouched(tmp_path: Path) -> None:
    """Same harness, nothing blocking: the watchdog must not fire."""
    _write_child(tmp_path)

    env = dict(os.environ, CI="1", APX_TEARDOWN_DUMP_TIMEOUT="2")
    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    assert proc.returncode == 0, f"healthy run failed:\n{proc.stderr[-2000:]}"
    assert "Timeout" not in proc.stderr
