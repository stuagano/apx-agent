"""CI-only faulthandler watchdog for pytest freezes (#1695).

#1695: the CI ``test (3.13)`` job intermittently froze after the last test —
first with a worker's main thread inside ``gc.collect()`` during session
cleanup, later with every thread idle in execnet/MLflow/OTel background waits
— and sat silently until the 20-minute ``timeout-minutes`` cancel, blocking
the merge queue. The #1698 watchdog (armed at ``pytest_unconfigure``,
``exit=True``) did not end the job: the controller can freeze before reaching
``unconfigure`` so the watchdog never arms, and a one-process ``_exit`` leaves
the rest of the tree (xdist workers, uv) holding the step's output pipes — the
#1694 run dumped stacks at 89% and was still killed at 20 minutes with orphan
uv/pytest/python processes.

The fix is a quiet-time watchdog armed in the xdist controller (or the single
process of a non-xdist run): every ``pytest_runtest_logreport`` re-arms
``faulthandler.dump_traceback_later`` for :data:`QUIET_SECONDS`. A gap that
long cannot be healthy — ``pytest-timeout`` (``--timeout=90``) bounds any
single test — so a freeze in a test, session teardown or the xdist
controller↔worker shutdown handshake dumps every thread's stack to the real
stderr and then SIGKILLs the whole process group, so no orphan can hold the
job open. The dump runs on faulthandler's C watchdog thread (works even with
the GIL held by a stuck thread); the kill runs on a Python timer (all
observed freezes had a free GIL).

Workers never arm it: a worker that merely finished its share early can sit
idle for minutes while slower siblings run, and must not fire anything. The
watchdog is armed only under CI (GitHub Actions sets ``CI``), so local runs
are unaffected. The quiet timeout is overridable via
``APX_TEARDOWN_DUMP_TIMEOUT`` (seconds) so the regression tests can exercise
the dump and group-kill paths quickly.
"""

from __future__ import annotations

import faulthandler
import os
import signal
import threading

# > pytest-timeout's --timeout=90 per-test cap: the only legitimate quiet gap
# is a test running to its timeout (~90.5 s to the failure report).
QUIET_SECONDS = 120
# Let the faulthandler dump reach stderr before the SIGKILL.
KILL_GRACE_SECONDS = 2
TEARDOWN_TIMEOUT_ENV = "APX_TEARDOWN_DUMP_TIMEOUT"

_kill_timer: threading.Timer | None = None


def stderr_fd() -> int:
    """The real stderr fd, not pytest's capture target.

    xdist workers replace ``sys.stderr`` with a non-fd capture object (the
    same reason ``_pytest.faulthandler.get_stderr_fileno`` falls back to
    ``sys.__stderr__``). Dumps must reach the runner's log, so resolve through
    ``sys.__stderr__`` and fall back to fd 2.
    """
    import sys

    stderr = sys.__stderr__
    if stderr is not None:
        try:
            return stderr.fileno()
        except (AttributeError, ValueError):
            pass
    return 2


def arm_progress_watchdog() -> None:
    """(Re)arm the quiet-time watchdog; called on every test report.

    Idempotent: each call cancels the pending dump and kill timer and
    schedules fresh ones, so the watchdog fires only after
    :data:`QUIET_SECONDS` pass with no test report at all.
    """
    global _kill_timer
    seconds = float(os.environ.get(TEARDOWN_TIMEOUT_ENV, QUIET_SECONDS))
    faulthandler.cancel_dump_traceback_later()
    if _kill_timer is not None:
        _kill_timer.cancel()
    faulthandler.dump_traceback_later(seconds, file=stderr_fd())
    _kill_timer = threading.Timer(seconds + KILL_GRACE_SECONDS, _kill_tree)
    _kill_timer.daemon = True
    _kill_timer.start()


def _kill_tree() -> None:
    """SIGKILL the whole process group so no orphan holds the job open.

    SIGKILL, not a graceful signal: the teardown paths themselves are what
    hangs. On platforms without process groups, fall back to a bare hard exit
    of this process.
    """
    if hasattr(os, "killpg"):
        os.killpg(os.getpgrp(), signal.SIGKILL)
    else:
        os._exit(1)
