"""Subprocess lifecycle helpers."""

import asyncio
import signal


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


async def stop_process_gracefully(process, grace: float = 10.0, term: float = 5.0) -> None:
    """Stop FFmpeg so it can finalise the open MP4 segment (writes the moov atom).

    SIGINT first (FFmpeg's clean-stop signal), SIGTERM if it hangs - typically in the RTSP
    TEARDOWN of a dead cloud session - and SIGKILL only as the last resort, because a killed
    FFmpeg leaves the segment it was writing unplayable.
    """
    if process.returncode is not None:
        return
    for sig, wait in ((signal.SIGINT, grace), (signal.SIGTERM, term)):
        try:
            process.send_signal(sig)
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(asyncio.shield(process.wait()), wait)
            return
        except asyncio.TimeoutError:
            continue
    try:
        process.kill()
    except ProcessLookupError:
        pass
