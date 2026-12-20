"""CI-only faulthandler watchdogs for the pytest (3.13) teardown freeze.

#1695: the CI ``test (3.13)`` job intermittently froze with an xdist worker's
main thread inside ``gc.collect()`` during session cleanup
(``_pytest/unraisableexception.gc_collect_harder``, run from the config-cleanup
phase of ``_ensure_unconfigure``). That window is covered by nothing:

- ``pytest-timeout`` (``--timeout=90 --timeout-method=signal``) cancels its
  alarm after the last test, and a SIGALRM cannot interrupt a C-level
  ``gc.collect()`` anyway;
- the in-run watchdog armed at conftest import dumps stacks but (with
  ``repeat=True``, no ``exit``) cannot fail the job.

The result was a job that sat silently until the 20-minute ``timeout-minutes``
cancel, blocking the merge queue. ``faulthandler.dump_traceback_later`` is the
right tool for the window because it runs on its own thread, needs no signal,
and does not need the GIL — it can dump stacks even while the main thread is
stuck inside C code.

Two watchdogs, both armed only under CI (GitHub Actions sets ``CI``):

1. **In-run** (:func:`arm_in_run_watchdog`) — dumps every thread's stack every
   240 s while tests run, without failing. It names a stuck test; kept from the
   apx-wy7d diagnostic whose dump located the freeze.
2. **Teardown** (:func:`arm_teardown_watchdog`) — armed at
   ``pytest_unconfigure``, i.e. after the last test, one-shot with
   ``exit=True``: a teardown that outlives the timeout dumps every thread's
   stack to the real stderr and hard-exits the process, so xdist reports the
   worker as crashed and the job fails in minutes with the stack, instead of
   sitting until the job timeout.

The teardown timeout is overridable via ``APX_TEARDOWN_DUMP_TIMEOUT`` (seconds)
so the regression test can exercise the hard-exit path quickly.
"""

from __future__ import annotations

import faulthandler
import os

IN_RUN_DUMP_SECONDS = 240
TEARDOWN_DUMP_SECONDS = 90
TEARDOWN_TIMEOUT_ENV = "APX_TEARDOWN_DUMP_TIMEOUT"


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


def arm_in_run_watchdog() -> None:
    """Dump stacks every :data:`IN_RUN_DUMP_SECONDS` during the run, repeat."""
    faulthandler.dump_traceback_later(IN_RUN_DUMP_SECONDS, repeat=True)


def arm_teardown_watchdog() -> None:
    """Arm a one-shot hard-exit watchdog for the session-teardown window.

    Called from the ``pytest_unconfigure`` hookimpl in ``tests/conftest.py``,
    which runs before the config-cleanup phase where the #1695 freeze lives.
    """
    timeout = float(os.environ.get(TEARDOWN_TIMEOUT_ENV, TEARDOWN_DUMP_SECONDS))
    faulthandler.dump_traceback_later(timeout, file=stderr_fd(), exit=True)
