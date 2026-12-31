"""Single source of truth for display presence and room-light control."""
from dataclasses import dataclass


@dataclass(frozen=True)
class DisplayLightDecision:
    display_state: str
    brightness: float
    display_command: str | None = None
    light_command: str | None = None


class DisplayLightController:
    """PIR starts a five-minute session; an authorized face extends it to ten.

    The room light is commanded only when a display session wakes or finishes.
    """
    def __init__(self, now: float, *, motion_sec: float = 300.0,
                 authorized_face_sec: float = 600.0, fade_sec: float = 30.0,
                 initial_state: str = "ON", preserve_authorized_deadline: bool = False):
        self.motion_sec = float(motion_sec)
        self.authorized_face_sec = float(authorized_face_sec)
        self.fade_sec = float(fade_sec)
        if initial_state not in {"ON", "OFF"}:
            raise ValueError("initial_state must be ON or OFF")
        self.state = initial_state
        self.deadline = float(now) + self.motion_sec
        self.fade_started = None
        self.preserve_authorized_deadline = preserve_authorized_deadline
        self.authorized_deadline = None
        self.light_on = False
        self.light_off_pending = False

    def motion(self, now: float) -> DisplayLightDecision:
        was_off = self.state == "OFF"
        self.state = "ON"
        self.deadline = float(now) + self.motion_sec
        if self.authorized_deadline is not None:
            if was_off or self.authorized_deadline <= now:
                self.authorized_deadline = None
            elif self.preserve_authorized_deadline:
                self.deadline = max(self.deadline, self.authorized_deadline)
        self.fade_started = None
        display_command = "ON" if was_off else None
        # An unverified OFF must be cancelled by an explicit ON, because the
        # physical light may already have turned off while BH1750 was sampled.
        light_command = "ON" if (not self.light_on or self.light_off_pending) else None
        self.light_on = True
        self.light_off_pending = False
        return DisplayLightDecision("ON", 1.0, display_command, light_command)

    def confirm_light_off(self) -> None:
        """Record OFF only after the delivery layer observed a lux decrease."""
        self.light_on = False
        self.light_off_pending = False

    def restore_light_on_from_measurement(self) -> None:
        """Adopt a verified ON state after the process has restarted.

        The service deliberately starts with a readable display without
        commanding external devices.  A fresh BH1750 sample can nevertheless
        prove that the room light was already on when the previous process was
        stopped.  Retaining that fact ensures its eventual OFF transition is
        delivered and verified instead of being silently skipped.
        """
        self.light_on = True

    def authorized_face(self, now: float) -> None:
        if self.state != "OFF":
            self.authorized_deadline = float(now) + self.authorized_face_sec
            self.deadline = self.authorized_deadline
            self.fade_started = None
            self.state = "ON"

    def step(self, now: float) -> DisplayLightDecision:
        now = float(now)
        if self.state == "OFF":
            return DisplayLightDecision("OFF", 0.0)
        if self.fade_started is None and now >= self.deadline:
            self.state = "FADING"
            # Use the scheduled deadline, not the polling instant, so a slow
            # frame cannot silently extend the requested 30-second fade.
            self.fade_started = self.deadline
        if self.state == "FADING":
            progress = (now - self.fade_started) / self.fade_sec
            if progress >= 1.0:
                self.state = "OFF"
                self.authorized_deadline = None
                light_command = "OFF" if self.light_on else None
                self.light_off_pending = bool(light_command)
                return DisplayLightDecision("OFF", 0.0, "OFF", light_command)
            return DisplayLightDecision("FADING", max(0.0, 1.0 - progress))
        return DisplayLightDecision("ON", 1.0)


class LightOnDelivery:
    """Deliver ON and confirm it with BH1750 before reporting physical ON."""
    def __init__(self, *, repeat_sec: float = 3.0, max_attempts: int = 3):
        self.repeat_sec = float(repeat_sec)
        self.max_attempts = int(max_attempts)
        self.active = False
        self.failed = False
        self.confirmed = False
        self.attempts = 0
        self.next_action = 0.0
        self.baseline_lux = None

    def start(self, now: float, baseline_lux: float | None) -> str:
        self.active = True
        self.failed = False
        self.confirmed = False
        self.attempts = 1
        self.baseline_lux = baseline_lux
        self.next_action = float(now) + self.repeat_sec
        return "ON"

    def cancel(self) -> None:
        self.active = False

    def step(self, now: float, *, confirmed: bool) -> str | None:
        if not self.active or float(now) < self.next_action:
            return None
        if confirmed:
            self.confirmed = True
            self.cancel()
            return None
        if self.attempts < self.max_attempts:
            self.attempts += 1
            self.next_action = float(now) + self.repeat_sec
            return "ON"
        self.active = False
        self.failed = True
        return None


class LightOffDelivery:
    """Deliver and verify OFF without declaring the physical light off early."""
    def __init__(self, *, repeat_sec: float = 3.0, max_attempts: int = 3):
        self.repeat_sec = float(repeat_sec)
        self.max_attempts = int(max_attempts)
        self.active = False
        self.failed = False
        self.confirmed = False
        self.attempts = 0
        self.next_action = 0.0
        self.baseline_lux = None

    def start(self, now: float, baseline_lux: float | None) -> str:
        self.active = True
        self.failed = False
        self.confirmed = False
        self.attempts = 1
        self.baseline_lux = baseline_lux
        self.next_action = float(now) + self.repeat_sec
        return "OFF"

    def cancel(self) -> None:
        self.active = False

    def step(self, now: float, *, confirmed: bool) -> str | None:
        if not self.active or float(now) < self.next_action:
            return None
        if confirmed:
            self.confirmed = True
            self.cancel()
            return None
        if self.attempts < self.max_attempts:
            self.attempts += 1
            self.next_action = float(now) + self.repeat_sec
            return "OFF"
        self.active = False
        self.failed = True
        return None
