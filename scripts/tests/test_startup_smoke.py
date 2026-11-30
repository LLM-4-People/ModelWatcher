"""Smoke-test the full application startup path without network or provider I/O.

Regression: a leftover name reference in compute_trends() raised NameError
inside _startup(), which crashed the live service on hot-reload while every
unit test still passed. The startup path must execute end to end with
MW_DISABLE_TESTS=1 and an isolated data directory.

Ordering regression: `_shutdown()` sets `st._shutting_down = True`. Without the
autouse `isolate_process_globals` fixture in conftest.py, that flag leaked into
the next test, so `/livez` answered 503 and `run_test` broke out of its attempt
loop before the first stream. The pair below runs the shutdown first and then
reads the clean-process surfaces the leak used to break.
"""
import asyncio
import json


def test_startup_and_shutdown_complete():
    from backend import main
    from backend import state as st

    async def _run():
        await main._startup()
        assert st._shutting_down is False, "startup must clear a previous shutdown flag"
        await main._shutdown()
        # Intentional mutation: shutdown owns the flag. The autouse fixture in
        # conftest.py restores the pre-test value when this test returns, and
        # the next test proves the process is clean again.
        assert st._shutting_down is True, "shutdown did not mark the process as shutting down"

    asyncio.run(_run())


def test_process_is_clean_after_a_shutdown_test():
    """The next test in file order must see a live process, not the shutdown one.

    Fails without the autouse fixture: the previous test leaves
    `_shutting_down = True`, so liveness reports 503 and every stream test
    short-circuits.
    """
    from backend import routes
    from backend import state as st

    assert st._shutting_down is False, (
        "the shutdown flag leaked out of the previous test; process globals are "
        "not isolated"
    )
    assert st._scheduler_task is None, "a scheduler task handle leaked between tests"
    assert st._config_watcher_task is None, "a config-watcher task handle leaked between tests"
    assert st.config_changed is None, "the config-changed event leaked between tests"
    assert st._wake_event is None, "the scheduler wake event leaked between tests"

    response = routes.liveness_check()
    assert response.status_code == 200, response.body
    assert json.loads(response.body)["status"] == "alive"
