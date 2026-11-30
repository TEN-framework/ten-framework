class ReconnectBudget:
    """Bounded reconnect attempts with exponential backoff.

    The budget refills only when a session has stayed up long enough to count
    as a recovery, so a vendor that accepts and then drops every session
    cannot keep the extension reconnecting for ever.
    """

    def __init__(
        self, max_attempts: int, base_delay_s: float, max_delay_s: float
    ):
        self.max_attempts = max_attempts
        self.base_delay_s = base_delay_s
        self.max_delay_s = max_delay_s
        self.attempts = 0

    def can_retry(self) -> bool:
        return self.attempts < self.max_attempts

    def next_delay(self) -> float:
        self.attempts += 1
        return min(
            self.base_delay_s * (2 ** (self.attempts - 1)), self.max_delay_s
        )

    def refill(self) -> None:
        self.attempts = 0
