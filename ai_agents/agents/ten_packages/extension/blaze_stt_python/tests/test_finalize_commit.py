#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
"""A commit that cannot be sent while finalizes are pending.

The socket has to fail between a finalize being queued and its commit being
sent, which the TEN-boundary harness cannot time reliably, so this drives
_commit_due directly with a connection whose sends fail.
"""

import asyncio
from collections import deque
from types import SimpleNamespace

from ..extension import BlazeSTTExtension, _Finalize


class _DeadConnection:
    def __init__(self) -> None:
        self.commits = 0

    async def commit(self) -> bool:
        self.commits += 1
        return False


def test_failed_commits_end_every_due_finalize_once() -> None:
    entries = [_Finalize(f"f-{i}", {}, target=0) for i in range(3)]
    ended: list[str | None] = []

    async def complete(entry: _Finalize) -> None:
        # What _complete does to the queue, without the TEN send.
        entry.done = True
        if entry in host._pending:
            host._pending.remove(entry)
        ended.append(entry.finalize_id)

    host = SimpleNamespace(
        _pending=deque(entries), _frames_sent=0, _complete=complete
    )
    connection = _DeadConnection()

    asyncio.run(BlazeSTTExtension._commit_due(host, connection))  # type: ignore[arg-type]

    assert ended == ["f-0", "f-1", "f-2"]
    assert connection.commits == 3
    assert not host._pending
