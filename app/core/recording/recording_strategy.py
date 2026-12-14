import asyncio
import os
import re
import time
from contextlib import suppress
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from ...models.recording.recording_status_model import RecordingStatus
from ...utils.logger import logger
from .output_paths import recording_output_files, reserve_output_stem

LIMITS = {"minutes_30": 1800, "minutes_60": 3600, "hourly": 600}
PART_NAME = re.compile(r"\.streamcap-[a-f0-9]{32}(?:_[0-9]+)?\.[a-z0-9]+")


class RecordingStrategy:
    def __init__(self, recorder):
        self.recorder = recorder
        self.recording = recorder.recording
        self.manager = recorder.services.recording_manager
        self.state = self.recording.strategy_state
        self.limit = None
        self.hourly = False

    async def _save(self):
        if not await self.manager.persist_recordings():
            raise OSError("Cannot save recording progress")

    async def prepare(self, live):
        rec = self.recording
        mode = rec.recording_strategy
        if mode == "inherit":
            mode = self.recorder.user_config.get("recording_strategy", "full")
        if not live or rec.only_notify_no_record:
            mode = "full"
        state = self.state
        if current := state.get("current"):
            # Only an interrupted process leaves a capture without a final progress reading.
            files = recording_output_files(current["path"], current["segmented"])
            last_write = max((os.path.getmtime(f) for f in files), default=0)
            await self._commit(max(0, last_write - current["started"]))

        if state and (mode != state["mode"] or rec.url != state["url"]):
            await self._merge(final=True)
            state.clear()
            self.manager.cancel_strategy_check(rec)
            await self._save()
        if mode not in LIMITS:
            return True

        self.hourly = mode == "hourly"
        if not state:
            state.update(mode=mode, url=rec.url, elapsed=0, start=time.time())
        if self.hourly:
            await self._merge()
            now = time.time()
            periods = int((now - state["start"]) // 3600)
            if periods > 0:
                state["start"] += periods * 3600
                state["elapsed"] = 0
            self.manager.schedule_strategy_check(rec, state["start"] + 3600)
            if now >= state["start"] + 600:
                rec.status_info = RecordingStatus.STRATEGY_PAUSED
                return False
        self.limit = LIMITS[mode] - state["elapsed"]
        if self.limit <= 0:
            rec.status_info = RecordingStatus.STRATEGY_PAUSED if self.hourly else RecordingStatus.STRATEGY_COMPLETE
            return False
        return True

    async def begin(self, path, preferred, target):
        if self.hourly:
            path = str(preferred.parent.resolve() / f".streamcap-{uuid4().hex}.{self.recorder.save_format}")
            size = max(1, int(self.recording.segment_time or 1800)) if self.recording.segment_record else 0
            fmt = target or self.recorder.save_format
            if self.state.get("parts") and (
                fmt != self.state["format"] or size != self.state["size"]
                or self.recorder.save_format != self.state["capture"]
            ):
                await self._merge(final=True)
            if not self.state.get("parts"):
                self.state.update(
                    preferred=str(preferred.absolute()), format=fmt, size=size, capture=self.recorder.save_format
                )
        self.state["current"] = {
            "path": path, "started": time.time(), "segmented": self.recorder.segment_record, "limit": self.limit,
        }
        await self._save()
        return path

    async def _commit(self, duration):
        current = self.state.pop("current")
        duration = min(duration, current["limit"])
        if duration > 0:
            self.state["elapsed"] += duration
            if self.state["mode"] == "hourly":
                self.state.setdefault("parts", []).append({"path": current["path"], "seconds": duration})
        await self._save()

    async def finish(self, duration):
        rec = self.recording
        if self.limit - duration < 1 and duration > 0:
            duration = self.limit
        await self._commit(duration)
        rec.last_duration = timedelta(seconds=self.state["elapsed"])
        if self.hourly and self.recorder.services.recording_enabled:
            await self._merge()
        if self.recorder.should_stop or not rec.monitor_status or rec.paused_today:
            return
        if duration >= self.limit:
            rec.status_info = RecordingStatus.STRATEGY_PAUSED if self.hourly else RecordingStatus.STRATEGY_COMPLETE
        else:
            rec.status_info = RecordingStatus.MONITORING if duration else RecordingStatus.RECORDING_ERROR
            if duration > self.recorder.min_valid_recording_duration and self.recorder.services.recording_enabled:
                self.manager.schedule_strategy_check(rec, time.time() + 2)
        self.recorder.services.broadcast_card_update(rec)
        self.recorder.services.broadcast_pubsub("update", rec)

    async def _merge(self, final=False):
        state = self.state
        parts = state.get("parts")
        if not parts:
            return
        total = sum(p["seconds"] for p in parts)
        size = state["size"]
        if not final and (not size or total < size):
            return

        preferred = Path(state["preferred"])
        preferred.parent.mkdir(parents=True, exist_ok=True)
        fmt = state["format"]
        paths = [Path(p["path"]) for p in parts]
        if not all(PART_NAME.fullmatch(p.name) and p.is_file() for p in paths):
            raise OSError("Missing interval recording part")
        manifest = []
        for path in paths:
            escaped = path.as_posix().replace("'", "'\\''")
            manifest.append(f"file 'file:{escaped}'")
        split = bool(size and total > size)
        # A carried segment must have the same time base as the next capture.
        container = state["capture"] if split else fmt
        prefix = preferred.parent / f".streamcap-{uuid4().hex}"
        output = str(prefix) + ("_%03d" if split else "") + "." + container
        cmd = [
            "ffmpeg", "-n", "-v", "error", "-xerror", "-protocol_whitelist", "pipe,file",
            "-f", "concat", "-safe", "0", "-i", "pipe:0", "-map", "0", "-c", "copy",
        ]
        if split:
            cmd.extend(["-f", "segment", "-segment_time", str(size), "-reset_timestamps", "1"])
            output_arg = str(prefix).replace("%", "%%") + "_%03d." + container
        else:
            output_arg = output
        duration = await self._run_ffmpeg([*cmd, output_arg], ("\n".join(manifest) + "\n").encode())
        outputs = [Path(p) for p in recording_output_files(output, split)]
        if not outputs or duration < total - max(2, len(parts)) or any(not p.stat().st_size for p in outputs):
            raise OSError("Incomplete interval merge, keeping source files")

        # Keep only the unfinished file when a ten-minute sample crosses a file boundary.
        pending = []
        if split and not final and total % size and len(outputs) > int(total // size):
            pending.append({"path": str(outputs.pop()), "seconds": total % size})
        if container != fmt:
            converted = []
            for path in outputs:
                dest = path.with_suffix("." + fmt)
                await self._run_ffmpeg(self.recorder._build_conversion_command(str(path), fmt, str(dest)))
                if not dest.stat().st_size:
                    raise OSError("Empty interval conversion")
                converted.append(dest)
            paths.extend(outputs)
            outputs = converted
        saved = []
        for path in outputs:
            with reserve_output_stem(preferred, {fmt}, False) as stem:
                dest = Path(f"{stem}.{fmt}")
                path.rename(dest)
                saved.append(dest)
        state["parts"] = pending
        await self._save()
        for path in paths:
            with suppress(OSError):
                path.unlink()
        config = self.recorder.user_config
        if config.get("execute_custom_script") and config.get("custom_script_command"):
            for path in saved:
                self.recorder.custom_script_execute(
                    config["custom_script_command"], self.recording.streamer_name, str(path), fmt, False, fmt == "mp4"
                )

    async def _run_ffmpeg(self, command, manifest=None):
        process = await asyncio.create_subprocess_exec(
            command[0], "-nostdin", "-progress", "pipe:1", *command[1:],
            stdin=asyncio.subprocess.PIPE if manifest else asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE, startupinfo=self.recorder.subprocess_start_info,
        )
        self.recorder.services.process_manager.add_process(process)
        try:
            progress, errors = await process.communicate(manifest)
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        readings = re.findall(rb"out_time_us=(\d+)", progress)
        if process.returncode or not readings:
            logger.error("Interval merge failed, keeping source files: {}", errors.decode(errors="replace")[-500:])
            raise OSError("Interval merge failed")
        return int(readings[-1]) / 1_000_000
