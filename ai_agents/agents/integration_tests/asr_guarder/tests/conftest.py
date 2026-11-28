#
# This file is part of TEN Framework, an open source project.
# Licensed under the Apache License, Version 2.0.
# See the LICENSE file for more information.
#
import asyncio
import json
import sys
import threading
from pathlib import Path
from typing import Any
from typing_extensions import override
from _pytest.config import Notset
import pytest
from ten_runtime import (
    App,
    TenEnv,
)

from .asr_guarder_profile import (
    AsrGuarderProfile,
    get_asr_guarder_profile,
)

# AsyncExtensionTester creates its callback loop with asyncio.run(). On the
# platforms where ten_runtime_python depends on uvloop, use that supported loop
# so callbacks and stop_test() execute correctly. The runtime requirements do
# not install uvloop on Windows.
if sys.platform != "win32":
    import uvloop

    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())


class FakeApp(App):
    def __init__(self):
        super().__init__()
        self.event: threading.Event | None = None

    # In the case of a fake app, we use `on_init` to allow the blocked testing
    # fixture to continue execution, rather than using `on_configure`. The
    # reason is that in the TEN runtime C core, the relationship between the
    # addon manager and the (fake) app is bound after `on_configure_done` is
    # called. So we only need to let the testing fixture continue execution
    # after this action in the TEN runtime C core, and at the upper layer
    # timing, the earliest point is within the `on_init()` function of the upper
    # TEN app. Therefore, we release the testing fixture lock within the user
    # layer's `on_init()` of the TEN app.
    @override
    def on_init(self, ten_env: TenEnv) -> None:
        assert self.event
        self.event.set()

        ten_env.on_init_done()

    @override
    def on_configure(self, ten_env: TenEnv) -> None:
        ten_env.init_property_from_json(
            json.dumps(
                {
                    "ten": {
                        "log": {
                            "handlers": [
                                {
                                    "matchers": [{"level": "debug"}],
                                    "formatter": {
                                        "type": "plain",
                                        "colored": True,
                                    },
                                    "emitter": {
                                        "type": "console",
                                        "config": {"stream": "stdout"},
                                    },
                                }
                            ]
                        }
                    }
                }
            ),
        )

        ten_env.on_configure_done()


class FakeAppCtx:
    def __init__(self, event: threading.Event):
        self.fake_app: FakeApp | None = None
        self.event = event


def run_fake_app(fake_app_ctx: FakeAppCtx):
    app = FakeApp()
    app.event = fake_app_ctx.event
    fake_app_ctx.fake_app = app
    app.run(False)


@pytest.fixture(scope="session", autouse=True)
def global_setup_and_teardown():
    event = threading.Event()
    fake_app_ctx = FakeAppCtx(event)

    fake_app_thread = threading.Thread(
        target=run_fake_app, args=(fake_app_ctx,)
    )
    fake_app_thread.start()

    event.wait()

    assert fake_app_ctx.fake_app is not None

    # Yield control to the test; after the test execution is complete, continue
    # with the teardown process.
    yield

    # Teardown part.
    fake_app_ctx.fake_app.close()
    fake_app_thread.join()


def pytest_addoption(parser: pytest.Parser) -> None:
    """Add command line options for the test."""
    parser.addoption(
        "--extension_name",
        action="store",
        required=True,
        help="name of the extension to test",
    )
    parser.addoption(
        "--config_dir",
        action="store",
        required=True,
        help="path to the config directory",
    )


@pytest.fixture
def extension_name(request: pytest.FixtureRequest) -> Any | Notset:
    return request.config.getoption("--extension_name")


@pytest.fixture
def config_dir(request: pytest.FixtureRequest) -> Any | Notset:
    return request.config.getoption("--config_dir")


@pytest.fixture
def asr_profile(extension_name: str) -> AsrGuarderProfile:
    return get_asr_guarder_profile(extension_name)


@pytest.fixture
def asr_config(
    config_dir: str, asr_profile: AsrGuarderProfile
) -> dict[str, Any]:
    config_path = asr_profile.resolve_config_file(config_dir)
    with open(config_path, "r", encoding="utf-8") as config_file:
        return json.load(config_file)


@pytest.fixture
def asr_audio_file(asr_profile: AsrGuarderProfile) -> str:
    test_data_dir = Path(__file__).parent / "test_data"
    return asr_profile.resolve_audio_file(str(test_data_dir))
