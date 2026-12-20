"""Regression test for the #1695 teardown-freeze fail-fast.

The CI freeze: an xdist worker's main thread stuck inside ``gc.collect()``
during the config-cleanup phase of session teardown, with pytest-timeout no
longer armed, so the job sat until its 20-minute timeout. The fix is the
teardown watchdog in ``_ci_teardown_watchdog.py`` (armed at
``pytest_unconfigure``, ``exit=True``): a teardown that blocks must dump every
thread's stack to the real stderr and hard-exit the process.

This test runs a child pytest process with the same harness and a teardown
that blocks in a config cleanup — the same window the freeze occupies — and
asserts the child dies quickly with the dump on stderr instead of hanging.
"""

from __future__ import annotations

import os
import subprocess
import sys
import time
from pathlib import Path

_TESTS_DIR = Path(__file__).resolve().parent

# The child's conftest installs the same watchdogs tests/conftest.py installs
# under CI; {block} adds a cleanup that blocks session teardown in a config
# cleanup — cleanups run after all pytest_unconfigure hooks, exactly where the
# freeze was caught.
_CHILD_CONFTEST = """\
import sys
import time

sys.path.insert(0, {tests_dir!r})
from _ci_teardown_watchdog import arm_in_run_watchdog, arm_teardown_watchdog

arm_in_run_watchdog()


def pytest_unconfigure(config):
    arm_teardown_watchdog()


def pytest_configure(config):
    {block}
"""

_BLOCKING_CLEANUP = "config.add_cleanup(lambda: time.sleep(600))"

_CHILD_TEST = """\
def test_ok():
    assert True
"""


def _write_child(tmp_path: Path, block: str = "pass") -> None:
    (tmp_path / "conftest.py").write_text(
        _CHILD_CONFTEST.format(tests_dir=str(_TESTS_DIR), block=block)
    )
    (tmp_path / "test_ok.py").write_text(_CHILD_TEST)


def test_frozen_teardown_dumps_stack_and_exits_fast(tmp_path: Path) -> None:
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
    # (subprocess's stderr pipe), and the hard exit fails the run.
    assert "Timeout (0:00:02)" in proc.stderr, (
        f"no teardown dump on stderr (rc={proc.returncode}); "
        f"stderr tail:\n{proc.stderr[-2000:]}"
    )
    assert proc.returncode != 0, (
        f"child exited 0 — a frozen teardown would fail no CI job; "
        f"stderr tail:\n{proc.stderr[-2000:]}"
    )
    # Fast-fail: the blocked teardown cannot hold the job for minutes.
    assert elapsed < 60, f"child took {elapsed:.1f}s to die; watchdog did not fire"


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
