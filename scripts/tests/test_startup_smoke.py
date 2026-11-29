"""Smoke-test the full application startup path without network or provider I/O.

Regression: a leftover name reference in compute_trends() raised NameError
inside _startup(), which crashed the live service on hot-reload while every
unit test still passed. The startup path must execute end to end with
MW_DISABLE_TESTS=1 and an isolated data directory.
"""
import asyncio


def test_startup_and_shutdown_complete():
    from backend import main

    async def _run():
        await main._startup()
        await main._shutdown()

    asyncio.run(_run())
