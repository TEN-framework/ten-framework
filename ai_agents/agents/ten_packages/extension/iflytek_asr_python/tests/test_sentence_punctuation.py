"""Replay vendor frames through TEN and assert the emitted subtitles."""

import asyncio
import json
import threading
import time

from ten_runtime import AsyncExtensionTester, TenError, TenErrorCode
from websockets.sync.server import serve


def frame(
    text,
    sn,
    *,
    status=1,
    sid="test",
    segment=1,
    kind=None,
    duration=0,
    speaker=0,
    message="sentence",
    last=None,
):
    word = {"w": text, "rl": speaker}
    if kind is not None:
        word["wp"] = kind
    result = {
        "msgtype": message,
        "sn": sn,
        "segId": segment,
        "bg": 100,
        "ed": 100 + duration,
        "ws": [{"cw": [word]}],
    }
    if last is not None:
        result["ls"] = last
    return {
        "header": {"status": status, "sid": sid},
        "payload": {"result": result},
    }


class SubtitleCapture(AsyncExtensionTester):
    def __init__(self):
        super().__init__()
        self.subtitles = []

    async def on_start(self, env):
        self.timeout = asyncio.get_running_loop().call_later(
            15,
            env.stop_test,
            TenError.create(
                TenErrorCode.ErrorCodeGeneric, "Timed out waiting for replay"
            ),
        )

    async def on_stop(self, env):
        self.timeout.cancel()

    async def on_data(self, env, data):
        if data.get_name() == "asr_result":
            raw, error = data.get_property_to_json(None)
            assert error is None
            result = json.loads(raw)
            if result["metadata"]["asr_info"]["sid"] == "end-of-replay":
                env.stop_test()
            else:
                self.subtitles.append(result)


def replay(scenarios, **params):
    """每次建立一条真实 WebSocket 连接；最后一条独立会话确认所有前序结果已送达。"""
    sessions = iter(scenarios)
    sentinel = frame("回放完成。", 1, status=2, sid="end-of-replay")

    def vendor(socket):
        frames, _ = next(sessions, ([(0, sentinel)], []))
        for delay_ms, packet in frames:
            time.sleep(delay_ms / 1000)
            socket.send(json.dumps(packet))

    tester = SubtitleCapture()
    with serve(vendor, "127.0.0.1", 0) as server:
        port = server.socket.getsockname()[1]
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        params.update(url=f"ws://127.0.0.1:{port}", reconnect_delay=0.05)
        tester.set_test_mode_single(
            "iflytek_asr_python", json.dumps({"params": params})
        )
        try:
            error = tester.run()
            assert error is None, error.error_message()
        finally:
            server.shutdown()
            thread.join()

    actual = [
        (row["text"], row["final"], row["duration_ms"])
        for row in tester.subtitles
    ]
    expected = [
        subtitle for _, subtitles in scenarios for subtitle in subtitles
    ]
    assert actual == expected, (actual, expected)
    for row in tester.subtitles:
        assert row["id"]
        assert row["text"] == "".join(word["word"] for word in row["words"])
    return tester.subtitles


def test_sentence_punctuation():
    body = frame("今天开会", 1, duration=560, speaker=1)
    tail = frame("。", 2, status=2)
    first = ("今天开会", True, 560)
    full = ("今天开会。", True, 560)
    separate = [first, ("。", True, 0)]
    empty = {"header": {"status": 2, "sid": "test"}}
    cases = [
        ([(0, body), (340, tail)], [full]),
        ([(0, body), (0, body), (5, tail)], [full]),
        (
            [(0, body), (5, frame("。", 2, last=True, kind="p", duration=10))],
            [full],
        ),
        ([(0, body), (650, tail)], separate),
        ([(0, body), (0, empty)], [first]),
        ([(0, body)], [first]),
        (
            [
                (0, frame("今天", 0, message="Progressive")),
                (0, body),
                (0, tail),
            ],
            [("今天", False, 0), full],
        ),
    ]
    for fields in (
        {"kind": "g"},
        {"kind": "n"},
        {"speaker": 2},
        {"sid": "other"},
        {"segment": 2},
    ):
        cases.append(
            ([(0, body), (0, frame("。", 2, status=2, **fields))], separate)
        )
    cases.append(([(0, body), (0, frame("。", 3, status=2))], separate))
    replay(cases)


def test_disable_punctuation_wait():
    packets = [(0, frame("原样输出", 1)), (5, frame("？", 2, status=2))]
    replay(
        [(packets, [("原样输出", True, 0), ("？", True, 0)])],
        punctuation_wait_ms=0,
    )
