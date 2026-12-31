"""Phase 1 regression checks requiring only Python's standard library.

Run: PYTHONPATH=app python3 -m unittest discover -s tests -p test_phase1_portable.py -v
No camera, GPIO, HDMI, network, models or live service are accessed.
"""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import Future
from pathlib import Path
from unittest.mock import patch

from services.camera_process import CameraCancelled, run_camera_command
from services.display_light_controller import DisplayLightController
from services.presence_controller import PresenceController
from services.session_camera import PresenceSessionCoordinator, SessionCameraScheduler
from services.tv_controller import TvPowerDelivery

NO_FACE = {"ok": True, "found_face": False}
OTHER = {"ok": True, "found_face": True, "is_authorized_user": False}
AUTH = {"ok": True, "found_face": True, "is_authorized_user": True}
WAKE = {"doorway_detail": {"ok": True, "motion": True}}


class ManualExecutor:
    def __init__(self):
        self.calls = []

    def submit(self, fn, purpose, cancel):
        f = Future()
        self.calls.append((purpose, cancel, f))
        return f

    def shutdown(self, **kwargs):
        pass


class SessionFixture:
    def __init__(self, gap=30, preserve=True):
        self.logs = []
        self.presence = PresenceController(0, log=self.logs.append)
        self.display = DisplayLightController(0, preserve_authorized_deadline=preserve)
        self.camera = SessionCameraScheduler(lambda purpose, cancel: None,
                                             min_interval_sec=gap, log=self.logs.append)
        self.camera.executor.shutdown()
        self.executor = ManualExecutor()
        self.camera.executor = self.executor
        self.session = PresenceSessionCoordinator(self.presence, self.display, self.camera)

    def step(self, now, pir=False):
        return self.session.step(now, pir)

    def complete(self, now, result):
        self.camera.future.set_result(result)
        return self.step(now)

    def wake(self):
        self.step(1, True)
        return self.complete(2, WAKE)


class PortablePhase1Tests(unittest.TestCase):
    def test_600s_motion_rate_and_immediate_refresh(self):
        for gap, expected in ((0, 120), (30, 20), (60, 10)):
            with self.subTest(gap=gap):
                s = SessionFixture(gap=gap)
                self.assertEqual(s.wake().light_command, "ON")
                s.complete(3, NO_FACE)
                base = len(s.executor.calls)
                s.presence.touch(70)
                for t in range(70, 670, 5):
                    for now, high in ((t, True), (t + .7, True), (t + .8, False)):
                        s.step(now, s.presence.update_pir(now, high))
                    self.assertEqual(s.presence.last_motion, t + .7)
                    self.assertEqual(s.display.deadline, t + .7 + 300)
                    if s.camera.future is not None:
                        s.complete(t + .9, NO_FACE)
                self.assertEqual(len(s.executor.calls) - base, expected)

    def test_malformed_doorway_cannot_wake(self):
        for result in (
            {"ok": True, "motion": True},
            {"doorway_detail": {"ok": "false", "motion": True}},
            {"doorway_detail": {"ok": True, "motion": "true"}},
            {"doorway_detail": {"ok": True}},
            {"doorway_detail": None},
            None,
        ):
            with self.subTest(result=result):
                s = SessionFixture()
                self.assertIsNone(s.step(1, True).light_command)
                d = s.complete(2, result)
                self.assertIsNone(d.light_command)
                self.assertIsNone(d.display_command)
                self.assertTrue(s.session.wake_confirmation_required)
                self.assertFalse(s.display.light_on)
                self.assertTrue(any("result=error" in line for line in s.logs))
                self.assertEqual(len(s.executor.calls), 1)

    def test_malformed_face_never_grants_authorization_or_counts_as_miss(self):
        for result in (
            {"ok": "false", "found_face": True, "is_authorized_user": True},
            {"ok": True, "found_face": "false", "is_authorized_user": "false"},
            {"ok": True, "found_face": True, "is_authorized_user": "false"},
            {"ok": True, "found_face": True},
            {"ok": True}, {"ok": True, "found_face": False, "is_authorized_user": True},
            None,
        ):
            with self.subTest(result=result):
                s = SessionFixture()
                s.wake()
                s.complete(3, result)
                self.assertEqual(s.display.deadline, 302)
                self.assertIsNone(s.display.authorized_deadline)
                self.assertEqual(s.presence.misses, 0)
                self.assertTrue(any("camera=error error=invalid_result" in line for line in s.logs))
                self.assertTrue(any("result=error" in line for line in s.logs))

    def test_normal_face_results_remain_distinct(self):
        for result, status, expected_deadline, misses in (
            (NO_FACE, "no_face", 302, 1),
            (OTHER, "face", 302, 0),
            (AUTH, "authorized", 603, 0),
            ({"ok": False, "error": "timeout"}, "timeout", 302, 0),
        ):
            with self.subTest(status=status):
                s = SessionFixture()
                s.wake()
                s.complete(3, result)
                self.assertEqual(s.display.deadline, expected_deadline)
                self.assertEqual(s.presence.misses, misses)
                self.assertTrue(any(f"result={status}" in line for line in s.logs))

    def test_doorway_timeout_then_fresh_motion_recovers(self):
        s = SessionFixture()
        s.step(1, True)
        d = s.complete(2, {"doorway_detail": {"ok": False, "error": "doorway_timeout"}})
        self.assertIsNone(d.light_command)
        self.assertTrue(any("result=timeout" in line for line in s.logs))
        s.step(3, True)
        self.assertEqual(s.complete(4, WAKE).light_command, "ON")

    def test_wake_prioritizes_over_idle_and_rejects_stale_auth(self):
        s = SessionFixture()
        s.step(30)
        self.assertEqual(s.executor.calls[-1][0], "idle")
        s.step(31, True)
        self.assertTrue(s.executor.calls[-1][1].is_set())
        self.assertEqual(s.camera.pending.purpose, "wake_motion")
        self.assertEqual(len(s.executor.calls), 1)
        self.assertIsNone(s.complete(32, AUTH).light_command)
        self.assertEqual(s.display.deadline, 300)
        self.assertEqual(s.executor.calls[-1][0], "wake_motion")
        self.assertEqual(s.complete(33, WAKE).light_command, "ON")

    def test_preservation_is_optional_not_an_automatic_renewal(self):
        for preserve, expected in ((False, 307), (True, 603)):
            with self.subTest(preserve=preserve):
                s = SessionFixture(preserve=preserve)
                s.wake()
                s.complete(3, AUTH)
                s.step(7, True)
                self.assertEqual(s.display.deadline, expected)
                s.step(32)
                s.complete(33, NO_FACE)
                self.assertEqual(s.display.deadline, expected)
                s.step(500, True)
                if preserve:
                    self.assertEqual(s.display.deadline, 800)

    def test_late_face_does_not_resurrect_expired_session(self):
        s = SessionFixture()
        s.wake()
        s.complete(3, NO_FACE)
        s.step(302)
        s.camera.future.set_result(AUTH)
        d = s.step(332)
        self.assertEqual((d.display_command, d.light_command), ("OFF", "OFF"))
        self.assertEqual(s.display.state, "OFF")
        self.assertIsNone(s.display.authorized_deadline)

    def test_cli_drains_stdout_and_stderr(self):
        out = run_camera_command(
            [sys.executable, "-c", "import sys; print('ok'); print('x'*200000, file=sys.stderr)"],
            timeout=3, env=os.environ, cancel=threading.Event())
        self.assertEqual(out.strip(), "ok")

    def test_cli_timeout_reaps_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "pid"
            with self.assertRaises(subprocess.TimeoutExpired):
                run_camera_command(
                    [sys.executable, "-c",
                     "import os,time,sys; from pathlib import Path;"
                     "Path(sys.argv[1]).write_text(str(os.getpid()));time.sleep(30)",
                     str(marker)], timeout=1, env=os.environ, cancel=threading.Event())
            pid = int(marker.read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
            with self.assertRaises(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)

    def test_cli_cancel_reaps_running_child(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "pid"
            cancel = threading.Event()

            def cancel_after_start():
                deadline = time.monotonic() + 3
                while not marker.exists() and time.monotonic() < deadline:
                    time.sleep(.01)
                cancel.set()

            waiter = threading.Thread(target=cancel_after_start)
            waiter.start()
            try:
                with self.assertRaises(CameraCancelled):
                    run_camera_command(
                        [sys.executable, "-c",
                         "import os,time,sys; from pathlib import Path;"
                         "Path(sys.argv[1]).write_text(str(os.getpid()));time.sleep(30)",
                         str(marker)], timeout=5, env=os.environ, cancel=cancel)
            finally:
                waiter.join(timeout=4)
            self.assertFalse(waiter.is_alive())
            pid = int(marker.read_text())
            with self.assertRaises(ProcessLookupError):
                os.kill(pid, 0)
            with self.assertRaises(ChildProcessError):
                os.waitpid(pid, os.WNOHANG)

    def test_wake_exception_becomes_camera_error(self):
        s = SessionFixture()
        s.step(1, True)
        s.camera.future.set_exception(RuntimeError("test"))
        self.assertIsNone(s.step(2).light_command)
        self.assertTrue(s.session.wake_confirmation_required)
        self.assertTrue(any("wake=rejected reason=camera_error error=RuntimeError" in line
                            for line in s.logs))

    def test_cli_pre_cancel_never_spawns(self):
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp) / "spawned"
            cancel = threading.Event()
            cancel.set()
            with self.assertRaises(CameraCancelled):
                run_camera_command(
                    [sys.executable, "-c", f"open({str(marker)!r}, 'w').close()"],
                    timeout=2, env=os.environ, cancel=cancel)
            self.assertFalse(marker.exists())

    def test_tv_slow_start_still_sends_only_one_toggle(self):
        sent, messages = [], []
        samples = iter([False, False] + [False] * 9 + [None, True, True])
        tv = TvPowerDelivery(lambda command: sent.append(command) or True,
                             lambda: next(samples), settle_reads=3,
                             on_settle_reads=12, log=messages.append)
        with patch("services.tv_controller.time.sleep"):
            tv._deliver(True)
        self.assertEqual(sent, ["turnOn"])
        self.assertEqual(messages[-1], "[TV] command=ON verification=confirmed attempts=1")


if __name__ == "__main__":
    unittest.main()
