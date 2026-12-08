"""Subprocess lifecycle helpers."""

import asyncio


async def terminate_process(process, timeout: float = 5.0) -> None:
    """Terminate a child process, killing it if it does not stop before timeout."""
    try:
        process.terminate()
        await asyncio.wait_for(process.wait(), timeout=timeout)
    except (ProcessLookupError, asyncio.TimeoutError):
        try:
            process.kill()
        except ProcessLookupError:
            pass
    except Exception:
        pass
