#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Bounded exponential backoff reconnect manager for Spero ASR."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from ten_ai_base.message import (
    ModuleError,
    ModuleErrorCode,
    ModuleErrorVendorInfo,
)

from .const import MODULE_NAME_ASR


class ReconnectManager:
    """Manages bounded reconnection attempts with exponential backoff."""

    def __init__(
        self,
        base_delay: float = 0.5,
        max_delay: float = 4.0,
        max_attempts: int = 4,
        logger=None,
    ):
        self.base_delay = base_delay
        self.max_delay = max_delay
        self.max_attempts = max_attempts
        self.logger = logger
        self.attempts = 0
        self._connection_successful = False

    def _reset_counter(self) -> None:
        self.attempts = 0
        if self.logger:
            self.logger.log_debug("Reconnect counter reset")

    def mark_connection_successful(self) -> None:
        """Reset retry counter after a successful connection."""
        self._connection_successful = True
        self._reset_counter()

    def get_attempts_info(self) -> dict[str, int]:
        """Return current and maximum retry counts."""
        return {
            "current_attempts": self.attempts,
            "max_attempts": self.max_attempts,
        }

    def can_retry(self) -> bool:
        """Return True if another retry attempt is allowed."""
        return self.attempts < self.max_attempts

    async def handle_reconnect(
        self,
        connection_func: Callable[[], Awaitable[None]],
        error_handler: Callable[..., Awaitable[None]] | None = None,
        vendor_name: str | None = None,
        vendor_code: str = "connect_failed",
    ) -> bool:
        """Wait with exponential backoff and attempt a single reconnect."""
        self._connection_successful = False
        self.attempts += 1

        delay = min(
            self.base_delay * (2 ** (self.attempts - 1)), self.max_delay
        )
        if self.logger:
            self.logger.log_warn(
                f"Attempting reconnection #{self.attempts} "
                f"after {delay:.2f} seconds delay..."
            )

        try:
            await asyncio.sleep(delay)
            await connection_func()
            if self.logger:
                self.logger.log_debug(
                    "Connection function completed for attempt "
                    f"#{self.attempts}"
                )
            return True
        except Exception as exc:
            is_fatal = self.attempts >= self.max_attempts
            if self.logger:
                self.logger.log_error(
                    f"Reconnection attempt #{self.attempts} failed: {exc}. "
                    f"{'Giving up.' if is_fatal else 'Will retry...'}"
                )
            if error_handler:
                error = ModuleError(
                    module=MODULE_NAME_ASR,
                    code=(
                        ModuleErrorCode.FATAL_ERROR.value
                        if is_fatal
                        else ModuleErrorCode.NON_FATAL_ERROR.value
                    ),
                    message=(
                        f"Reconnection attempt #{self.attempts} failed: {exc}"
                    ),
                )
                vendor_info = (
                    ModuleErrorVendorInfo(
                        vendor=vendor_name,
                        code=vendor_code,
                        message=str(exc),
                    )
                    if vendor_name
                    else None
                )
                if vendor_info is not None:
                    await error_handler(error, vendor_info)
                else:
                    await error_handler(error)
            return False
