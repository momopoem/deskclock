"""Run camera CLI commands with an interruptible deadline and deterministic reap."""
import subprocess
import time


class CameraCancelled(Exception):
    pass


def run_camera_command(command, *, timeout, env, cancel=None):
    # Preserve direct callers' original subprocess.run behaviour.
    if cancel is None:
        return subprocess.run(command, capture_output=True, text=True,
                              timeout=timeout, check=False, env=env).stdout
    if cancel.is_set():
        raise CameraCancelled()
    deadline = time.monotonic() + timeout
    # Both pipes are drained by communicate, including during cancellation.
    # The scripts use OpenCV threads, not independent subprocesses.
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          text=True, env=env) as process:
        try:
            while True:
                if cancel.is_set():
                    raise CameraCancelled()
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise subprocess.TimeoutExpired(command, timeout)
                try:
                    stdout, _stderr = process.communicate(timeout=min(0.1, remaining))
                    return stdout
                except subprocess.TimeoutExpired:
                    continue
        finally:
            if process.poll() is None:
                process.kill()
            # Reap and drain before the single-worker slot can be reused.
            process.communicate()
