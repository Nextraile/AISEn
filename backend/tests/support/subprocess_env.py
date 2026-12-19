"""Child-process runner for tests that spawn `python` in its own process.

Both `cwd` and `PYTHONPATH` must point at `backend/`: `python -c` does not put
the working directory on `sys.path` the way `python -m` does, and the tests
moved into nested packages (`tests/ingestion/...`) no longer sat at `backend/`
to resolve it relative to their own file. One helper so the four call sites
cannot drift apart again.
"""

import os
import subprocess
import sys
from pathlib import Path

BACKEND_ROOT = Path(__file__).resolve().parents[2]


def backend_root() -> Path:
    """Return the `backend/` directory the service runs from."""
    return BACKEND_ROOT


def run_python(*args, timeout=None) -> subprocess.CompletedProcess:
    """Run `python *args` with `backend/` as cwd and on `PYTHONPATH`."""
    env = {key: value for key, value in os.environ.items() if key != "PYTHONPATH"}
    env["PYTHONPATH"] = str(BACKEND_ROOT)
    return subprocess.run(
        [sys.executable, *args],
        cwd=str(BACKEND_ROOT),
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
    )
