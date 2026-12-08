NEAR_OFFSET = 35
FAR_OFFSET = 15
MAX_BASELINE = 180
MAX_RISE = 48
MAX_SPREAD = 8
STABLE_SECONDS = 30


class Calibration:
    def __init__(self, baseline):
        self.original = self.baseline = baseline
        self.reset_window()

    def reset_window(self):
        self.since = None

    def observe(self, now, proximity, state):
        # Only learn a modest rise in CLEAR. Never learn during a gesture or cooldown.
        rising = (state == 'CLEAR' and self.baseline + FAR_OFFSET < proximity
                  <= min(self.original + MAX_RISE, MAX_BASELINE))
        returning = (state in ('CLEAR', 'READY') and self.baseline != self.original
                     and proximity <= self.original + FAR_OFFSET)
        if not rising and not returning:
            self.reset_window()
            return False
        if (self.since is None or rising != self.rising
                or max(self.high, proximity) - min(self.low, proximity) > MAX_SPREAD):
            self.since, self.rising = now, rising
            self.low = self.high = proximity
            return False
        self.low = min(self.low, proximity)
        self.high = max(self.high, proximity)
        if now - self.since < STABLE_SECONDS:
            return False
        self.baseline = (self.low + self.high) // 2 if rising else self.original
        self.reset_window()
        return True
