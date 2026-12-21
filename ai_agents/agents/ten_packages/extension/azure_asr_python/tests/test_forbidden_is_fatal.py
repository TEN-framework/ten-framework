import json
import threading
from types import SimpleNamespace

import azure.cognitiveservices.speech as speechsdk
from typing_extensions import override
from ten_runtime import AsyncExtensionTester, AsyncTenEnvTester, Data

# We must import it, which means this test fixture will be automatically executed
from .mock import patch_azure_ws  # noqa: F401


class FirstErrorTester(AsyncExtensionTester):
    def __init__(self):
        super().__init__()
        self.error: dict | None = None

    @override
    async def on_data(
        self, ten_env_tester: AsyncTenEnvTester, data: Data
    ) -> None:
        if data.get_name() != "error" or self.error is not None:
            return
        self.error = json.loads(data.get_property_to_json()[0])
        ten_env_tester.stop_test()


def test_forbidden_is_fatal(patch_azure_ws):
    """403 means the subscription is disabled or its quota is used up."""

    def fake_start_continuous_recognition():
        def trigger_canceled():
            patch_azure_ws.event_handlers["canceled"](
                SimpleNamespace(
                    cancellation_details=SimpleNamespace(
                        code=speechsdk.CancellationErrorCode.Forbidden,
                        reason=speechsdk.CancellationReason.Error,
                        error_details="quota exceeded",
                    )
                )
            )

        threading.Timer(0.2, trigger_canceled).start()

    recognizer = patch_azure_ws.recognizer_instance
    recognizer.start_continuous_recognition.side_effect = (
        fake_start_continuous_recognition
    )
    recognizer.stop_continuous_recognition.side_effect = lambda: None

    tester = FirstErrorTester()
    tester.set_test_mode_single(
        "azure_asr_python",
        json.dumps({"params": {"key": "fake_key", "region": "fake_region"}}),
    )
    err = tester.run()
    assert err is None, f"test_forbidden_is_fatal err: {err}"
    assert tester.error is not None
    assert tester.error["code"] == -1000
