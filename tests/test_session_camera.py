"""Deterministic policy/integration regressions without Raspberry Pi hardware."""
from concurrent.futures import Future
from dataclasses import dataclass

import pytest

from services.session_camera import SessionCameraScheduler, PresenceSessionCoordinator
from services.presence_controller import PresenceController
from services.display_light_controller import DisplayLightController

NO_FACE = {"ok": True, "found_face": False}
OTHER = {"ok": True, "found_face": True, "is_authorized_user": False}
AUTHORIZED = {"ok": True, "found_face": True, "is_authorized_user": True}
ERROR = {"ok": False, "error": "timeout"}
WAKE = {"doorway_detail": {"ok": True, "motion": True}}
NO_WAKE = {"doorway_detail": {"ok": True, "motion": False}}


class ManualExecutor:
    """Simulates an in-flight camera until an explicit completion."""
    def __init__(self):
        self.calls = []
    def submit(self, fn, purpose, cancel):
        future = Future()
        self.calls.append((purpose, cancel, future))
        return future
    def shutdown(self, **kw):
        pass


@dataclass
class System:
    presence: PresenceController
    display: DisplayLightController
    camera: SessionCameraScheduler
    coordinator: PresenceSessionCoordinator
    executor: ManualExecutor
    logs: list

    def step(self, now, pir=False):
        return self.coordinator.step(now, pir)

    def pulse(self, t):
        assert not self.presence.update_pir(t, True)
        self.step(t)
        motion = self.presence.update_pir(t + .7, True)
        assert motion
        decision = self.step(t + .7, motion)
        assert not self.presence.update_pir(t + .8, False)
        self.step(t + .8)
        return decision

    def complete(self, now, result):
        assert self.camera.future is not None
        self.camera.future.set_result(result)
        return self.step(now)

    def wake(self):
        assert self.step(1, True).light_command is None
        assert self.executor.calls[-1][0] == "wake_motion"
        decision = self.complete(2, WAKE)
        assert decision.light_command == "ON"
        assert self.executor.calls[-1][0] == "pir_recognition"
        return decision


def make_system(*, gap=30, preserve=True, initial_state="ON"):
    logs = []
    p = PresenceController(0)
    d = DisplayLightController(0, initial_state=initial_state,
                               preserve_authorized_deadline=preserve)
    camera = SessionCameraScheduler(lambda purpose, cancel: None,
                                    min_interval_sec=gap, log=logs.append)
    camera.executor.shutdown(wait=True)
    executor = ManualExecutor()
    camera.executor = executor
    coordinator = PresenceSessionCoordinator(p, d, camera)
    return System(p, d, camera, coordinator, executor, logs)


def test_short_pulse_and_sustained_high_do_not_repeat_camera():
    s = make_system()
    s.step(1, s.presence.update_pir(1, True))
    s.step(1.3, s.presence.update_pir(1.3, False))
    assert s.executor.calls == []
    s.step(2, s.presence.update_pir(2, True))
    s.step(2.7, s.presence.update_pir(2.7, True))
    assert len(s.executor.calls) == 1
    for t in (3, 4, 5):
        assert not s.presence.update_pir(t, True)
        s.step(t)
    assert s.camera.pending is None


@pytest.mark.parametrize("gap,expected", [(0, 120), (30, 20), (60, 10)])
def test_ten_minute_repeated_pir_updates_all_motion_and_caps_starts(gap, expected):
    s = make_system(gap=gap)
    # Confirm entrance once and finish its first recognition before measuring.
    s.wake()
    s.complete(3, NO_FACE)
    baseline = len(s.executor.calls)
    # Start measurement after the first interval, preserve immediate PIR updates.
    start = 70
    s.presence.touch(start)  # measurement begins with a recently active session
    for t in range(start, start + 600, 5):
        s.pulse(t)
        assert s.presence.last_motion == t + .7
        assert s.display.deadline == t + .7 + 300
        if s.camera.future is not None:
            s.complete(t + .9, NO_FACE)
    assert len(s.executor.calls) - baseline == expected
    assert len(s.executor.calls) - baseline <= 120
    assert any("camera_schedule=coalesced" in line for line in s.logs) == (gap > 0)


def test_idle_and_pir_coalesce_when_simultaneously_due():
    s = make_system()
    s.wake()
    s.complete(3, NO_FACE)
    s.step(63, True)  # periodic check was due before this new PIR
    assert s.executor.calls[-1][0] == "pir_recognition"
    assert s.camera.pending is None
    s.complete(64, NO_FACE)
    assert len(s.executor.calls) == 3


def test_busy_pir_only_one_pending_and_not_started_on_completion():
    s = make_system()
    s.wake()
    for t in (7, 12, 17):
        s.step(t, True)
        assert s.presence.last_motion == t
    assert len(s.executor.calls) == 2
    assert s.camera.pending.purpose == "pir_recognition"
    s.complete(18, NO_FACE)
    assert len(s.executor.calls) == 2
    s.step(31.9)
    assert len(s.executor.calls) == 2
    s.step(32)
    assert len(s.executor.calls) == 3


def test_pending_idle_is_revalidated_and_upgraded_by_pir():
    s = make_system(gap=90)
    s.wake()
    s.complete(3, NO_FACE)
    s.step(63)
    assert s.camera.pending.purpose == "idle"
    s.step(64, True)
    assert s.camera.pending.purpose == "pir_recognition"
    s.step(92)
    assert s.executor.calls[-1][0] == "pir_recognition"


def test_pending_idle_dropped_if_touch_invalidates_idle_condition():
    s = make_system(gap=90)
    s.wake()
    s.complete(3, NO_FACE)
    s.step(63)
    assert s.camera.pending.purpose == "idle"
    s.presence.touch(91)
    s.step(92)
    assert s.camera.pending is None
    assert len(s.executor.calls) == 2


@pytest.mark.parametrize("initial", ["ON", "OFF"])
def test_startup_or_off_false_doorway_cannot_send_on(initial):
    s = make_system(initial_state=initial)
    assert s.step(1, True).light_command is None
    d = s.complete(2, NO_WAKE)
    assert d.light_command is None and d.display_command is None
    assert s.coordinator.wake_confirmation_required
    assert not s.display.light_on
    s.step(3, True)
    d = s.complete(4, WAKE)
    assert d.light_command == "ON"
    assert d.display_command == ("ON" if initial == "OFF" else None)


def test_wake_preempts_startup_idle_and_discards_its_authorized_result():
    s = make_system()
    s.step(30)
    assert s.executor.calls[-1][0] == "idle"
    assert s.step(31, True).light_command is None
    assert s.executor.calls[-1][1].is_set()
    assert s.camera.pending.purpose == "wake_motion"
    assert len(s.executor.calls) == 1
    s.camera.request(31.5, "pir_recognition")  # cannot overwrite wake
    s.complete(32, AUTHORIZED)
    assert s.display.deadline == 300
    assert s.executor.calls[-1][0] == "wake_motion"
    assert s.complete(33, WAKE).light_command == "ON"


def test_wake_kept_across_startup_expiry():
    s = make_system()
    s.step(329, True)
    assert s.step(330).display_state == "OFF"
    assert not s.executor.calls[-1][1].is_set()
    assert s.complete(331, WAKE).display_command == "ON"


def test_fading_pir_immediately_restores_and_bypasses_gap_with_new_generation():
    s = make_system(gap=1000)
    s.wake()
    s.complete(3, NO_FACE)
    assert s.step(302).display_state == "FADING"
    generation = s.camera.generation
    d = s.step(310, True)
    assert d.display_state == "ON" and d.brightness == 1 and d.light_command is None
    assert s.display.deadline == 610
    assert s.camera.generation == generation + 1
    assert s.executor.calls[-1][0] == "pir_recognition"


def test_fading_recovery_invalidates_completed_but_unpolled_old_result():
    s = make_system()
    s.wake()
    s.complete(3, NO_FACE)
    s.step(301)  # starts periodic job
    s.step(302)  # enters fading
    assert s.display.state == "FADING"
    s.camera.future.set_result(AUTHORIZED)
    d = s.step(303, True)
    assert d.display_state == "ON"
    assert s.display.deadline == 603  # old authorization not applied
    assert s.executor.calls[-1][0] == "pir_recognition"


@pytest.mark.parametrize("result", [NO_FACE, OTHER, ERROR])
def test_non_authorized_or_error_never_extends_to_600(result):
    s = make_system()
    s.wake()
    s.complete(3, result)
    assert s.display.deadline == 302
    assert s.display.authorized_deadline is None


def test_authorized_deadline_preserved_only_when_enabled_and_not_regranted():
    s = make_system(preserve=True)
    s.wake()
    s.complete(3, AUTHORIZED)
    assert s.display.deadline == 603
    s.step(7, True)
    assert s.display.deadline == 603
    s.step(32)
    s.complete(33, OTHER)
    assert s.display.deadline == 603
    s.step(500, True)
    assert s.display.deadline == 800  # motion 5 minutes, not 10
    assert s.display.authorized_deadline == 603
    legacy = make_system(preserve=False)
    legacy.wake()
    legacy.complete(3, AUTHORIZED)
    legacy.step(7, True)
    assert legacy.display.deadline == 307


def test_authorized_stationary_idle_checks_extend_session():
    s = make_system()
    s.wake()
    s.complete(3, AUTHORIZED)
    for t in (63, 124, 185, 246, 307, 368, 429, 490, 551, 612):
        s.step(t)
        assert s.executor.calls[-1][0] == "idle"
        d = s.complete(t + 1, AUTHORIZED)
        assert d.display_state == "ON"
        assert s.display.deadline == t + 601


def test_off_cancels_old_job_and_pending_never_controls_new_session():
    s = make_system()
    s.wake()
    s.complete(3, NO_FACE)
    s.step(302)
    assert s.display.state == "FADING"
    # A stalled camera result comes after the entire fade.
    s.camera.future.set_result(AUTHORIZED)
    d = s.step(332)
    assert d.display_state == "OFF"
    assert d.display_command == "OFF" and d.light_command == "OFF"
    assert s.display.authorized_deadline is None
    s.step(333, True)
    assert s.executor.calls[-1][0] == "wake_motion"
    assert s.complete(334, NO_WAKE).display_state == "OFF"


def test_camera_failure_does_not_block_pir_or_extend_and_can_recover():
    s = make_system()
    s.wake()
    s.complete(3, ERROR)
    assert s.step(5, True).display_state == "ON"
    assert s.display.deadline == 305
    s.step(32)
    s.complete(33, AUTHORIZED)
    assert s.display.deadline == 633


def test_threaded_scheduler_cancels_and_reaps_before_wake_starts(tmp_path):
    import os
    import sys
    import time
    from services.camera_process import run_camera_command, CameraCancelled

    marker = tmp_path / "recognition-pid"
    calls = []

    def recognize(purpose, cancel):
        calls.append(purpose)
        if purpose == "wake_motion":
            pid = int(marker.read_text())
            with pytest.raises(ProcessLookupError):
                os.kill(pid, 0)
            return WAKE
        try:
            run_camera_command([sys.executable, "-c",
                                "import os,sys,time; from pathlib import Path;"
                                "Path(sys.argv[1]).write_text(str(os.getpid()));time.sleep(60)",
                                str(marker)], timeout=12, env=os.environ, cancel=cancel)
        except CameraCancelled:
            return {"ok": False, "error": "cancelled"}
        return AUTHORIZED

    c = SessionCameraScheduler(recognize, min_interval_sec=30)
    try:
        c.request(0, "idle")
        assert c.advance(0, normal_allowed=True, idle_due=True) == "idle"
        deadline = time.monotonic() + 3
        while not marker.exists() and time.monotonic() < deadline:
            time.sleep(.01)
        assert marker.exists()
        c.request(1, "wake_motion")
        assert c.advance(1, normal_allowed=True, idle_due=True) is None
        c.future.result(timeout=2)
        assert c.poll(2) is None
        assert c.advance(2, normal_allowed=True, idle_due=True) == "wake_motion"
        c.future.result(timeout=2)
        assert c.poll(3)["doorway_detail"]["motion"] is True
        assert calls == ["idle", "wake_motion"]
    finally:
        c.close()


def test_off_and_confirmed_wake_do_not_reuse_startup_face_deadline():
    s = make_system()
    s.step(30)
    s.complete(31, AUTHORIZED)
    assert s.display.deadline == 631
    assert s.coordinator.wake_confirmation_required
    s.step(32, True)
    s.complete(33, WAKE)
    assert s.display.deadline == 333
    assert s.display.authorized_deadline is None
