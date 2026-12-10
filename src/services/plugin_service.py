import asyncio
import os
from typing import List

from ..config.config_models import PluginConfig
from ..infrastructure.ffmpeg import build_plugin_stream_command
from ..infrastructure.process_manager import terminate_process
from ..models import resolve_rtsp_url
from ..utils.url_utils import redact_url

# Seconds the plugin may keep running after the stream ended (EOF on its stdin),
# to drain what it already received, before it is terminated.
PLUGIN_EXIT_GRACE_SECONDS = 10


async def pump_stream(src, dst) -> None:
    """Copy bytes from stream reader `src` into process stdin `dst` until EOF.

    A plugin that exits early surfaces as BrokenPipeError/ConnectionResetError
    and simply ends the pump. The stdin is closed either way so the plugin
    sees EOF.
    """
    try:
        while True:
            chunk = await src.read(65536)
            if not chunk:
                break
            dst.write(chunk)
            await dst.drain()
    except (BrokenPipeError, ConnectionResetError):
        pass
    finally:
        try:
            dst.close()
        except Exception:
            pass


class PluginServiceMixin:
    async def plugin_feeder(self, plugin: PluginConfig, cam_id: str):
        """Feed one camera's live stream to one plugin process, restarting as needed.

        Runs a dedicated ffmpeg per plugin x camera that pipes the camera stream
        (MPEG-TS) into the plugin's stdin (`plugin.command` via /bin/sh -c), in
        parallel with the normal capture/upload pipeline. Restarts both after
        `plugin.restart_delay` seconds whenever either side ends.
        """
        cam = self.camera_states[cam_id].config
        tag = f"[{cam_id}|{plugin.name}]"
        waiting_logged = False

        while self.running:
            try:
                rtsp_url = resolve_rtsp_url(cam)
            except ValueError as exc:
                self.logger.error(f"{tag} {exc}")
                await asyncio.sleep(10)
                continue

            # Wait until the first token refresh provides a real URL.
            if "{token}" in rtsp_url:
                if not waiting_logged:
                    self.logger.warning(f"{tag} Waiting for the first token refresh")
                    waiting_logged = True
                await asyncio.sleep(2)
                continue
            waiting_logged = False

            command = plugin.command.replace("{camera_id}", cam_id)
            env = dict(os.environ)
            env["SENTINEL_CAMERA_ID"] = cam_id
            env["SENTINEL_PLUGIN_NAME"] = plugin.name

            self.logger.info(
                f"{tag} Starting plugin (streams={plugin.streams}): {redact_url(command)}"
            )
            self.logger.info(f"{tag} Feeding stream from {redact_url(rtsp_url)}")

            stream_cmd = build_plugin_stream_command(cam, rtsp_url, plugin.streams)
            ffmpeg_proc = None
            plugin_proc = None
            helpers: List[asyncio.Task] = []
            try:
                plugin_proc = await asyncio.create_subprocess_exec(
                    "/bin/sh", "-c", command,  # Linux-only project
                    stdin=asyncio.subprocess.PIPE,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
                ffmpeg_proc = await asyncio.create_subprocess_exec(
                    *stream_cmd,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )

                async def log_pipe(pipe, prefix, level):
                    async for raw in pipe:
                        line = raw.decode(errors="replace").strip()
                        if line:
                            level(f"{tag} {prefix}: {redact_url(line)}")

                helpers = [
                    asyncio.create_task(pump_stream(ffmpeg_proc.stdout, plugin_proc.stdin)),
                    asyncio.create_task(log_pipe(plugin_proc.stdout, "out", self.logger.info)),
                    asyncio.create_task(log_pipe(plugin_proc.stderr, "err", self.logger.warning)),
                ]

                # End when either side exits: ffmpeg dying closes the stream (the
                # plugin sees EOF), a plugin dying breaks the pipe.
                waiters = [
                    asyncio.create_task(ffmpeg_proc.wait()),
                    asyncio.create_task(plugin_proc.wait()),
                ]
                await asyncio.wait(waiters, return_when=asyncio.FIRST_COMPLETED)
                for w in waiters:
                    w.cancel()

                if ffmpeg_proc.returncode is None:
                    # The plugin ended first - its stream ffmpeg is useless now.
                    await terminate_process(ffmpeg_proc)
                if plugin_proc.returncode is None:
                    # The stream ended - give the plugin a grace period to drain
                    # its stdin before stopping it.
                    try:
                        await asyncio.wait_for(plugin_proc.wait(), PLUGIN_EXIT_GRACE_SECONDS)
                    except asyncio.TimeoutError:
                        self.logger.warning(
                            f"{tag} Plugin did not exit {PLUGIN_EXIT_GRACE_SECONDS}s "
                            "after the stream ended - stopping it"
                        )
                        await terminate_process(plugin_proc)

                self.logger.info(
                    f"{tag} Ended (ffmpeg exit {ffmpeg_proc.returncode}, "
                    f"plugin exit {plugin_proc.returncode})"
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.logger.exception(f"{tag} Plugin feeder error: {exc}")
            finally:
                for t in helpers:
                    t.cancel()
                for proc in (plugin_proc, ffmpeg_proc):
                    if proc is not None and proc.returncode is None:
                        try:
                            await terminate_process(proc)
                        except asyncio.CancelledError:
                            try:
                                proc.kill()
                            except ProcessLookupError:
                                pass
                            raise

            if self.running and plugin.restart_delay:
                await asyncio.sleep(plugin.restart_delay)
