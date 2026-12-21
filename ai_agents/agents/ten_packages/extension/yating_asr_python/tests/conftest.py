import asyncio
import json
import sys
from pathlib import Path
import threading

import pytest
from ten_runtime import App, TenEnv
from typing_extensions import override

sys.path.insert(0, str(Path(__file__).parents[2]))

# AsyncExtensionTester creates its callback loop with asyncio.run(). On the
# platforms where ten_runtime_python depends on uvloop, use that supported loop
# so callbacks and stop_test() execute correctly. The runtime requirements do
# not install uvloop on Windows.
if sys.platform != "win32":
    import uvloop

    asyncio.set_event_loop_policy(uvloop.EventLoopPolicy())


class _StandaloneTestApp(App):
    def __init__(self) -> None:
        super().__init__()
        self.initialized: threading.Event | None = None

    @override
    def on_configure(self, ten_env: TenEnv) -> None:
        ten_env.init_property_from_json(
            json.dumps(
                {
                    "ten": {
                        "log": {
                            "handlers": [
                                {
                                    "matchers": [{"level": "warn"}],
                                    "formatter": {"type": "plain"},
                                    "emitter": {
                                        "type": "console",
                                        "config": {"stream": "stderr"},
                                    },
                                }
                            ]
                        }
                    }
                }
            )
        )
        ten_env.on_configure_done()

    @override
    def on_init(self, ten_env: TenEnv) -> None:
        assert self.initialized is not None
        self.initialized.set()
        ten_env.on_init_done()


@pytest.fixture(scope="session")
def ten_runtime_app():
    """Run the smallest TEN app needed by AsyncExtensionTester."""
    initialized = threading.Event()
    app_holder: dict[str, _StandaloneTestApp] = {}

    def run_app() -> None:
        app = _StandaloneTestApp()
        app.initialized = initialized
        app_holder["app"] = app
        app.run(False)

    thread = threading.Thread(
        target=run_app,
        name="yating-standalone-test-app",
    )
    thread.start()
    assert initialized.wait(timeout=5), "TEN standalone app did not initialize"
    app = app_holder["app"]

    yield app

    app.close()
    thread.join(timeout=5)
    assert not thread.is_alive(), "TEN standalone app did not stop"
