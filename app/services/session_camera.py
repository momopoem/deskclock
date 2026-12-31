"""Single-camera scheduler for display/light sessions (renderer thread only).

The executor handles capture, never policy. All request state is mutated on
the renderer thread. Cancellation means the capture function must return only
after its subprocess has been reaped; a new capture cannot start before then.
"""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from threading import Event
from math import isfinite


@dataclass
class CameraRequest:
    request_id: int
    generation: int
    purpose: str
    urgent: bool = False
    cancel: Event = field(default_factory=Event)
    started_at: float | None = None


class SessionCameraScheduler:
    def __init__(self, recognize, *, min_interval_sec=30.0, log=lambda message: None):
        if not isfinite(min_interval_sec) or min_interval_sec < 0:
            raise ValueError("camera interval must be finite and nonnegative")
        self.recognize = recognize
        self.min_interval_sec = float(min_interval_sec)
        self.log = log
        self.executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="presence-camera")
        self.generation = 0
        self.sequence = 0
        self.next_face_at = float("-inf")
        self.pending = None
        self.active = None
        self.future = None
        self.suppressed = 0
        self.next_summary = None
        self.closed = False

    def _event(self, action, job, detail=""):
        self.log(f"camera_schedule={action} request_id={job.request_id} "
                 f"generation={job.generation} purpose={job.purpose}{detail}")

    def _suppress(self, now):
        self.suppressed += 1
        if self.next_summary is None:
            self.next_summary = now + 60

    def _flush_summary(self, now):
        if self.next_summary is not None and now >= self.next_summary:
            self.log(f"camera_schedule=coalesced count={self.suppressed} "
                     "reason=duplicate_or_cooldown")
            self.suppressed = 0
            self.next_summary = None

    def reset(self):
        """Invalidate old results AND queued requests before a new session."""
        self.generation += 1
        self.next_face_at = float("-inf")
        if self.pending is not None:
            self._event("discarded", self.pending, " reason=session_changed")
        self.pending = None
        if self.active is not None:
            self.active.cancel.set()

    def has_wake(self):
        return any(job is not None and job.generation == self.generation
                   and job.purpose == "wake_motion" and not job.cancel.is_set()
                   for job in (self.active, self.pending))

    def request(self, now, purpose="idle", *, urgent=False):
        """Coalesce ordinary requests; never replace wake with a face request."""
        if self.closed:
            return
        if purpose not in {"idle", "pir_recognition", "wake_motion"}:
            raise ValueError("unknown camera purpose")
        if purpose != "wake_motion" and self.has_wake():
            self._suppress(now)
            return
        if purpose == "wake_motion":
            if self.active is not None and self.active.purpose != "wake_motion":
                if not self.active.cancel.is_set():
                    self._event("cancel", self.active, " reason=wake_priority")
                    self.active.cancel.set()
            if self.pending is not None and self.pending.purpose != "wake_motion":
                self._event("discarded", self.pending, " reason=wake_priority")
                self.pending = None
        if self.pending is not None:
            # A PIR observation remains necessary even if the idle condition
            # later becomes false. Upgrade idle; never downgrade PIR/urgency.
            if purpose == "pir_recognition" and self.pending.purpose == "idle":
                self.pending.purpose = purpose
            self.pending.urgent |= urgent
            self._suppress(now)
            return
        if (purpose == "idle" and self.active is not None
                and self.active.generation == self.generation
                and not self.active.cancel.is_set()):
            self._suppress(now)
            return
        self.sequence += 1
        self.pending = CameraRequest(self.sequence, self.generation, purpose, urgent)
        reason = ("cooldown" if purpose != "wake_motion" and not urgent
                  and now < self.next_face_at else "ready_or_busy")
        self._event("pending", self.pending, f" reason={reason}")

    def advance(self, now, *, normal_allowed, idle_due):
        """Re-evaluate pending work at start time, rather than after completion."""
        self._flush_summary(now)
        job = self.pending
        if self.closed or job is None:
            return None
        if job.purpose != "wake_motion":
            if not normal_allowed or (job.purpose == "idle" and not idle_due):
                self._event("discarded", job, " reason=no_longer_needed")
                self.pending = None
                return None
            if not job.urgent and now < self.next_face_at:
                return None
        if self.future is not None:
            return None
        self.pending = None
        self.active = job
        job.started_at = now
        if job.purpose != "wake_motion":
            self.next_face_at = now + self.min_interval_sec
        self.future = self.executor.submit(self.recognize, job.purpose, job.cancel)
        self._event("started", job)
        return job.purpose

    def poll(self, now):
        if self.future is None or not self.future.done():
            return None
        future, self.future = self.future, None
        job, self.active = self.active, None
        try:
            result = future.result()
            if not isinstance(result, dict):
                result = {"ok": False, "error": "invalid_result"}
        except Exception as exc:
            result = {"ok": False, "error": type(exc).__name__}
            if job.purpose == "wake_motion":
                result = {"doorway_detail": result}
        stale = job.generation != self.generation or job.cancel.is_set()
        if stale:
            status = "discarded"
        elif job.purpose == "wake_motion":
            # Only the doorway CLI's typed, nested response can confirm entry.
            # A malformed response must not become a wake via the controller's
            # legacy top-level fallback (nor be logged as an ordinary miss).
            detail = result.get("doorway_detail")
            if (not isinstance(detail, dict)
                    or type(detail.get("ok")) is not bool
                    or (detail["ok"] and type(detail.get("motion")) is not bool)):
                detail = {"ok": False, "error": "invalid_result"}
            result = {"doorway_detail": detail}
            if detail["ok"]:
                status = "motion" if detail["motion"] else "no_motion"
            else:
                status = ("timeout" if detail.get("error") in ("timeout", "doorway_timeout")
                          else "error")
        else:
            # The face CLI uses JSON booleans. Truthy strings or missing flags
            # must never grant a 600-second authorization or count as no-face.
            if (type(result.get("ok")) is not bool
                    or (result["ok"] and (
                        type(result.get("found_face")) is not bool
                        or (result["found_face"]
                            and type(result.get("is_authorized_user")) is not bool)
                        or (not result["found_face"]
                            and result.get("is_authorized_user", False) is not False)))):
                result = {"ok": False, "error": "invalid_result"}
            if not result["ok"]:
                status = "timeout" if result.get("error") == "timeout" else "error"
            elif result["found_face"]:
                status = "authorized" if result["is_authorized_user"] else "face"
            else:
                status = "no_face"
        self._event("completed", job,
                    f" wall_sec={now-job.started_at:.3f} result={status}")
        if stale:
            return None
        return dict(result, _purpose=job.purpose, _request_id=job.request_id,
                    _generation=job.generation)

    def close(self):
        self.closed = True
        self.reset()
        # The capture worker observes cancellation and reaps its subprocess.
        self.executor.shutdown(wait=True, cancel_futures=True)


class PresenceSessionCoordinator:
    """Apply camera results and PIR decisions before returning display commands.

    Startup is readable but not a confirmed session. FADING + active PIR is a
    new recovery cycle. A gated PIR never switches external devices on by
    itself, and a camera result from an invalidated cycle is never applied.
    """
    def __init__(self, presence, display_light, camera, log=lambda message: None):
        self.presence = presence
        self.display_light = display_light
        self.camera = camera
        self.log = log
        self.wake_confirmation_required = True

    def step(self, now, motion_detected):
        p, d, camera = self.presence, self.display_light, self.camera
        session = None
        # If a stalled render loop missed the entire fade, expire the old
        # generation BEFORE accepting either a late camera result or PIR.
        if d.state != "OFF" and now >= d.deadline + d.fade_sec:
            session = d.step(now)
            if session.display_state == "OFF":
                self.wake_confirmation_required = True
                if not camera.has_wake():
                    camera.reset()
        if motion_detected:
            if self.wake_confirmation_required or d.state == "OFF":
                camera.request(now, "wake_motion")
                self.log("wake=candidate source=pir camera=doorway")
            else:
                recovering = d.state == "FADING" or now >= d.deadline
                if recovering:
                    camera.reset()
                p.accept_active_pir(now)
                session = d.motion(now)
                self.log("session=active source=pir timer=300")
                camera.request(now, "pir_recognition", urgent=recovering)
        result = camera.poll(now)
        if result is not None:
            if result["_purpose"] == "wake_motion":
                if p.confirm_wake_motion(now, result):
                    self.wake_confirmation_required = False
                    camera.reset()
                    # Readable startup is not the confirmed entrance session.
                    d.authorized_deadline = None
                    session = d.motion(now)
                    self.log("session=wake source=pir+doorway timer=300")
                    camera.request(now, "pir_recognition", urgent=True)
            elif d.state != "OFF" and p.record_camera(now, result):
                d.authorized_face(now)
                self.log("authorized_user=true timer=600")
        if session is None:
            was_off = d.state == "OFF"
            session = d.step(now)
            if session.display_state == "OFF" and not was_off:
                self.wake_confirmation_required = True
                # Keep an actual doorway candidate crossing startup's expiry.
                if not camera.has_wake():
                    camera.reset()
        idle_due = p.check_due(now, d.state)
        if idle_due and not camera.has_wake() and camera.pending is None and camera.future is None:
            camera.request(now, "idle")
        started = camera.advance(now, normal_allowed=d.state != "OFF", idle_due=idle_due)
        if started in {"idle", "pir_recognition"}:
            p.next_check = now + p.settings.check_interval_sec
        return session
