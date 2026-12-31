"""Exercise actual non-camera child processes, including cancellation and reap."""
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from services.camera_process import run_camera_command, CameraCancelled


def test_child_success_drains_both_pipes():
    result = run_camera_command(
        [sys.executable, "-c", "import sys; print('ok'); print('x'*200000,file=sys.stderr)"],
        timeout=3, env=os.environ, cancel=threading.Event())
    assert result.strip() == "ok"


@pytest.mark.parametrize("cancelled", [False, True])
def test_child_killed_and_reaped_on_timeout_or_cancel(tmp_path, cancelled):
    pidfile = tmp_path / "pid"
    command = [sys.executable, "-c",
               "import os,time,sys; from pathlib import Path; "
               "Path(sys.argv[1]).write_text(str(os.getpid())); time.sleep(60)",
               str(pidfile)]
    cancel = threading.Event()
    timer = None
    if cancelled:
        def cancel_when_started():
            deadline = time.monotonic() + 2
            while not pidfile.exists() and time.monotonic() < deadline:
                time.sleep(.01)
            cancel.set()
        timer = threading.Thread(target=cancel_when_started)
        timer.start()
    before = time.monotonic()
    try:
        with pytest.raises(CameraCancelled if cancelled else subprocess.TimeoutExpired):
            run_camera_command(command, timeout=1 if not cancelled else 4,
                               env=os.environ, cancel=cancel)
    finally:
        if timer:
            timer.join()
    assert time.monotonic() - before < 3
    pid = int(pidfile.read_text())
    with pytest.raises(ProcessLookupError):
        os.kill(pid, 0)
    with pytest.raises(ChildProcessError):
        os.waitpid(pid, os.WNOHANG)


def test_pre_cancel_prevents_process_spawn(tmp_path):
    marker = tmp_path / "marker"
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(CameraCancelled):
        run_camera_command([sys.executable, "-c", f"open({str(marker)!r},'w').close()"],
                           timeout=2, env=os.environ, cancel=cancel)
    assert not marker.exists()
