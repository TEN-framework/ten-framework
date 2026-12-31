#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""Callbacks from a connection that is no longer the live one change nothing.

A replaced connection cannot be made to call back through the TEN boundary,
because the next one is opened only after the last callback of the previous
one. These cases call the extension directly to hold that guard in place.
"""

import asyncio
from unittest.mock import AsyncMock, MagicMock

from ..extension import Reson8ASRExtension


def make_extension() -> tuple[Reson8ASRExtension, MagicMock]:
    extension = Reson8ASRExtension("reson8_asr_python")
    extension.ten_env = MagicMock()
    extension.send_asr_error = AsyncMock()  # type: ignore[method-assign]
    extension.send_asr_result = AsyncMock()  # type: ignore[method-assign]
    extension.on_disconnected = AsyncMock()  # type: ignore[method-assign]
    live = MagicMock()
    extension._live = live
    extension._connection = live
    return extension, MagicMock()


def test_a_close_from_a_replaced_connection_is_ignored() -> None:
    async def run() -> None:
        extension, stale = make_extension()
        live = extension._live
        await extension._on_closed(stale, 1011, "internal_error", False)
        assert extension._live is live
        assert extension._connection is live
        assert extension._reconnect_task is None
        extension.send_asr_error.assert_not_awaited()  # type: ignore[attr-defined]
        extension.on_disconnected.assert_not_awaited()  # type: ignore[attr-defined]

    asyncio.run(run())


def test_a_transcript_from_a_replaced_connection_is_ignored() -> None:
    async def run() -> None:
        extension, stale = make_extension()
        extension.session = MagicMock(reported_language="en-US")
        await extension._on_message(
            stale, {"type": "transcript", "text": "late", "is_final": True}
        )
        extension.send_asr_result.assert_not_awaited()  # type: ignore[attr-defined]

    asyncio.run(run())
