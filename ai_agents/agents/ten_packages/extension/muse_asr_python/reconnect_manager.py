class ReconnectBudget:
    """Reconnect attempts with exponential backoff.

    A max_attempts of 0 or less retries for ever. The count restarts after
    every successful handshake.
    """

    def __init__(
        self, max_attempts: int, base_delay_s: float, max_delay_s: float
    ):
        self.max_attempts = max_attempts
        self.base_delay_s = base_delay_s
        self.max_delay_s = max_delay_s
        self.attempts = 0

    def can_retry(self) -> bool:
        return self.max_attempts <= 0 or self.attempts < self.max_attempts

    def next_delay(self) -> float:
        self.attempts += 1
        # The exponent is capped: unlimited retries would overflow a float.
        exponent = min(self.attempts - 1, 32)
        return min(self.base_delay_s * (2**exponent), self.max_delay_s)

    def refill(self) -> None:
        self.attempts = 0
