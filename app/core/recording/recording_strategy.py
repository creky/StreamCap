import asyncio
import os
import re
import time
from contextlib import asynccontextmanager, suppress
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from ...models.recording.recording_status_model import RecordingStatus
from ...scripts.ffmpeg_install import ffmpeg_executable
from ...utils import utils
from ...utils.logger import logger
from .mp4_timeline import PartTiming, aligned_audio
from .output_paths import recording_output_files, reserve_output_stem

LIMITS = {"minutes_30": 1800, "minutes_60": 3600, "hourly": 600}
PART_NAME = re.compile(r"\.streamcap-[a-f0-9]{32}(?:_[0-9]+)?\.[a-z0-9]+")
# Carry the correction across packets, shifting PTS and DTS equally to preserve B-frame ordering.
DTS_SHIFT = "if(eq(N,0),0,PREV_OUTDTS-if(lte(DTS,PREV_INDTS),DTS-max(1,DURATION),PREV_INDTS))"
CORRECT_TIMESTAMPS = f"setts=pts='PTS+{DTS_SHIFT}':dts='DTS+{DTS_SHIFT}'"
VERIFY_AUDIO = [
    "-xerror", "-abort_on", "empty_output_stream",
    "-af", "astats=measure_perchannel=none:measure_overall=Number_of_samples",
]
VERIFY_MEDIA = [
    *VERIFY_AUDIO,
    "-fps_mode", "passthrough", "-enc_time_base:v", "demux",
]


async def retry_file_operation(operation, *args):
    for delay in (0.2, 0.5, 1, 2, 4, 8):
        try:
            return operation(*args)
        except OSError as exc:
            if getattr(exc, "winerror", None) != 32:
                raise
            await asyncio.sleep(delay)
    return operation(*args)


@asynccontextmanager
async def interval_workspace(folder):
    work = TemporaryDirectory(dir=folder, prefix=".streamcap-")
    try:
        yield work.name
    finally:
        try:
            await retry_file_operation(work.cleanup)
        except OSError as exc:
            # A temporary file lock must not turn a published recording into a failed batch.
            if getattr(exc, "winerror", None) != 32:
                raise
            logger.warning("临时录像目录仍被占用，跳过清理 {}：{}", work.name, exc)


class RecordingStrategy:
    def __init__(self, recorder):
        self.recorder = recorder
        self.recording = recorder.recording
        self.manager = recorder.services.recording_manager
        self.state = self.recording.strategy_state
        self.limit = None
        self.hourly = False
        self.mode = self.effective_mode()

    def effective_mode(self):
        mode = self.recording.recording_strategy
        return self.recorder.user_config.get("recording_strategy", "full") if mode == "inherit" else mode

    async def _save(self):
        if not await self.manager.persist_recordings():
            raise OSError("Cannot save recording progress")

    async def prepare(self, live, *, restart=False):
        rec = self.recording
        mode = self.mode if live else "full"
        restart = restart and live and not rec.only_notify_no_record
        state = self.state
        if current := state.get("current"):
            # Only an interrupted process leaves a capture without a final progress reading.
            files = recording_output_files(current["path"], current["segmented"])
            last_write = max((os.path.getmtime(f) for f in files), default=0)
            await self._commit(max(0, last_write - current["started"]))

        # Only a manual start grants a fresh time budget within the same broadcast.
        elapsed = 0
        if not restart and state:
            elapsed = state.get("total", state["elapsed"]) if rec.url == state["url"] else 0
        elif not restart and rec.is_live:
            elapsed = rec.cumulative_duration.total_seconds()
        if state and (restart or mode != state["mode"] or rec.url != state["url"]):
            if not live and state.get("parts"):
                logger.info("间隔录制确认下播，准备合并：主播={}，片段数={}", rec.streamer_name, len(state["parts"]))
            await self._merge(final=True)
            state.clear()
            self.manager.cancel_strategy_check(rec)
            await self._save()
        rec.cumulative_duration = timedelta(seconds=elapsed if live else 0)
        if mode not in LIMITS or rec.only_notify_no_record:
            return True

        self.hourly = mode == "hourly"
        if not state:
            offset = elapsed % 3600 if self.hourly else 0
            state.update(mode=mode, url=rec.url, elapsed=offset if self.hourly else elapsed, start=time.time() - offset)
            if self.hourly:
                state["total"] = elapsed
            if elapsed:
                await self._save()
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
                or preferred.absolute().parent != Path(self.state["preferred"]).parent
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
            if self.state["mode"] == "hourly":
                self.state["total"] = self.state.get("total", self.state["elapsed"]) + duration
            self.state["elapsed"] += duration
            if self.state["mode"] == "hourly":
                self.state.setdefault("parts", []).append({"path": current["path"], "seconds": duration})
        await self._save()

    async def finish(self, duration, *, switching_source=False):
        rec = self.recording
        if self.limit - duration < 1 and duration > 0:
            duration = self.limit
        await self._commit(duration)
        rec.last_duration = timedelta(seconds=self.state.get("total", self.state["elapsed"]))
        if switching_source:
            self.limit -= duration
            return duration
        if self.hourly and self.recorder.services.recording_enabled:
            await self._merge(final=self.recorder.recheck_after_edit)
            if parts := self.state.get("parts"):
                logger.info(
                    "间隔录制等待下一段或确认下播：主播={}，片段数={}，末段={}",
                    rec.streamer_name, len(parts), parts[-1]["path"],
                )
        if self.recorder.should_stop or not rec.monitor_status or rec.paused_today:
            return min(self.limit, duration)
        if duration >= self.limit:
            rec.status_info = RecordingStatus.STRATEGY_PAUSED if self.hourly else RecordingStatus.STRATEGY_COMPLETE
        else:
            rec.status_info = RecordingStatus.MONITORING if duration else RecordingStatus.RECORDING_ERROR
            if duration > self.recorder.min_valid_recording_duration and self.recorder.services.recording_enabled:
                self.manager.schedule_strategy_check(rec, time.time() + 2)
        self.recorder.services.broadcast_card_update(rec)
        self.recorder.services.broadcast_pubsub("update", rec)
        return min(self.limit, duration)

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
        fmt = state["format"]
        paths = [Path(p["path"]) for p in parts]
        preferred = paths[0].parent / preferred.name
        split = bool(size and total > size)
        # A carried segment must have the same time base as the next capture.
        container = state["capture"] if split and fmt != "mp4" else fmt
        pending = []
        saved = []
        try:
            missing = [p for p in paths if not PART_NAME.fullmatch(p.name) or not p.is_file()]
            if missing:
                logger.warning("间隔录制缺少片段，单独恢复其余片段：{}", missing)
                raise OSError("Missing interval recording part")
            originals = [p.stat() for p in paths]
            preferred.parent.mkdir(parents=True, exist_ok=True)
            async with interval_workspace(preferred.parent) as work:
                outputs, timings = await merge_parts(
                    self.recorder.services, paths, work, container, size if split else 0,
                    expected_progress=total if fmt != "mp4" else None,
                )

                # Carry the unfinished segment in the original capture format.
                tail = outputs.pop() if split and not final and total % size and len(outputs) > total // size else None
                if container != fmt:
                    for index, path in enumerate(outputs):
                        dest = path.with_suffix("." + fmt)
                        command = self.recorder._build_conversion_command(str(path), fmt, str(dest))
                        dest, _ = await write_media(self.recorder.services, command)
                        if not dest.stat().st_size:
                            raise OSError("Empty interval conversion")
                        outputs[index] = dest
                if fmt == "mp4":
                    durations = []
                    for path in outputs + ([tail] if tail else []):
                        _, progress, info = await run_ffmpeg(self.recorder.services, [
                            "ffmpeg", "-hide_banner", "-nostats", "-threads", "1", "-i", str(path),
                            "-map", "0:v:0", "-map", "0:a:0?", *VERIFY_MEDIA, "-f", "null", "-",
                        ])
                        durations.append((audio_duration(info), media_duration(info), frame_count(progress)))
                    check_merged_media(timings, durations)
                if not all(source_unchanged(p, stat) for p, stat in zip(paths, originals, strict=True)):
                    raise OSError("Interval recording changed during merge")
                for path in outputs:
                    with reserve_output_stem(preferred, {fmt}, False) as stem:
                        dest = Path(f"{stem}.{fmt}")
                        await retry_file_operation(path.rename, dest)
                        saved.append(dest)
                if tail:
                    dest = preferred.parent / f".streamcap-{uuid4().hex}.{container}"
                    await retry_file_operation(tail.rename, dest)
                    pending.append({"path": str(dest), "seconds": durations[-1][1] if fmt == "mp4" else total % size})
                    state["capture"] = container
        except (OSError, ValueError) as exc:
            # Keep the originals, but do not let this batch block future checks or join the next recording.
            logger.error("Interval merge failed: {}. Retaining original parts: {}", exc, paths)
            self.manager.log.add(self.recording, "error", "merge_failed")
            state["parts"] = []
            await self._save()
            if fmt == "mp4" and not saved:
                author = utils.clean_name(self.recording.streamer_name, preferred.parent.name)
                self.manager.schedule_recovery(paths, author=author, preferred_name=preferred.name)
            self.recorder.services.broadcast_snack(
                self.manager._["interval_merge_failed"].format(name=self.recording.streamer_name), duration=5000
            )
            return
        state["parts"] = pending
        await self._save()
        logger.info(
            "间隔录像合并完成：主播={}，片段数={}，输出={}",
            self.recording.streamer_name, len(paths), [str(path) for path in saved],
        )
        for path, stat in zip(paths, originals, strict=True):
            try:
                if source_unchanged(path, stat):
                    await retry_file_operation(path.unlink)
            except OSError as exc:
                logger.warning("间隔录像已合并，未能清理原片 {}：{}", path, exc)
        config = self.recorder.user_config
        if config.get("execute_custom_script") and config.get("custom_script_command"):
            for path in saved:
                self.recorder.custom_script_execute(
                    config["custom_script_command"], self.recording.streamer_name, str(path), fmt, False, fmt == "mp4"
                )


async def video_timing(services, path):
    _, packets, _ = await run_ffmpeg(services, [
        "ffmpeg", "-v", "error", "-protocol_whitelist", "file", "-fflags", "+genpts", "-i", str(path),
        "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy", "-avoid_negative_ts", "disabled", "-f", "framecrc", "pipe:1",
    ])
    return PartTiming.from_packets(packets)


async def merge_parts(services, paths, work, container, size=0, *, expected_progress=None, repair=False):
    lines = []
    timings = []
    if container == "mp4":
        timings = [await video_timing(services, path) for path in paths]
    mixed_clocks = len({t.video_clock for t in timings}) > 1
    for index, path in enumerate(paths):
        if mixed_clocks and timings[index].video_clock != 90000:
            # Old MP4s can have a different track timescale than TS and new MP4 recordings.
            video = Path(work) / f"video-{index}.mp4"
            await run_ffmpeg(services, [
                "ffmpeg", "-v", "error", "-n", "-protocol_whitelist", "file", "-i", str(path),
                "-map", "0:v:0", "-c:v", "copy", "-video_track_timescale", "90000", str(video),
            ])
            path = video
        escaped = path.as_posix().replace("'", "'\\''")
        lines.append(f"file 'file:{escaped}'")
        if timings:
            lines.append(f"duration {timings[index].seconds:.9f}")
    manifest = ("\n".join(lines) + "\n").encode()
    cmd = ["ffmpeg", "-n", "-v", "error"]
    if not timings:
        cmd.append("-xerror")
    cmd.extend(["-protocol_whitelist", "pipe,file", "-f", "concat", "-safe", "0", "-i", "pipe:0"])
    if timings:
        cmd.extend(aligned_audio(paths, timings))
        if repair:
            cmd.extend(["-fps_mode", "passthrough", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                        "-threads:v", "2"])
        else:
            cmd.extend(["-c:v", "copy", "-bsf:v", CORRECT_TIMESTAMPS])
        cmd.extend(["-abort_on", "empty_output_stream"])
        if size:
            cmd.extend(["-segment_format_options", "video_track_timescale=90000"])
        else:
            cmd.extend(["-video_track_timescale", "90000"])
    else:
        cmd.extend(["-map", "0", "-c", "copy"])
    if size:
        cmd.extend(["-f", "segment", "-segment_time", str(size), "-reset_timestamps", "1"])
    suffix = ("_%03d." if size else ".") + container
    cmd.append(str(Path(work) / (("repaired" if repair else "merged") + suffix)))
    output, duration = await write_media(services, cmd, manifest, segmented=bool(size))
    outputs = [Path(p) for p in recording_output_files(str(output), bool(size))]
    # FFmpeg progress may end at the last audio packet. MP4 callers verify actual file durations instead.
    short = expected_progress is not None and duration < expected_progress - max(2, len(paths))
    if not outputs or short or any(not p.stat().st_size for p in outputs):
        raise OSError("Incomplete interval merge")
    return outputs, timings


def source_unchanged(path, stat):
    current = path.stat(follow_symlinks=False)
    return (
        os.path.samestat(current, stat)
        and current.st_size == stat.st_size
        and current.st_mtime_ns == stat.st_mtime_ns
    )


def frame_count(progress):
    frames = re.findall(rb"(?m)^frame=(\d+)", progress)
    if not frames or not int(frames[-1]):
        raise OSError("Cannot verify video frame count")
    return int(frames[-1])


def media_duration(info):
    duration = re.search(rb"Duration: (\d+):(\d+):([\d.]+)", info.partition(b"Stream mapping:")[0])
    if not duration:
        raise OSError("Cannot verify interval duration")
    return int(duration[1]) * 3600 + int(duration[2]) * 60 + float(duration[3])


def audio_duration(info):
    header = info.partition(b"Stream mapping:")[0]
    if not re.search(rb"Stream #0:\d+.*?: Audio:", header):
        return
    rate = re.search(rb"Audio: .*?(\d+) Hz", header)
    samples = re.search(rb"Number of samples: (\d+)", info)
    if not rate or not samples or not int(rate[1]) or not int(samples[1]):
        raise OSError("Cannot verify interval audio duration")
    return int(samples[1]) / int(rate[1])


class MediaMismatchError(OSError):
    pass


def check_merged_media(timings, outputs):
    expected_frames = sum(t.frames for t in timings)
    frames = sum(count for _, _, count in outputs)
    if frames != expected_frames:
        raise MediaMismatchError(f"Interval frame count mismatch: {frames}, source {expected_frames}")
    if any(audio is None for audio, _, _ in outputs):
        raise MediaMismatchError("Missing interval audio stream")
    audio = sum(seconds for seconds, _, _ in outputs)
    video = sum(t.seconds for t in timings)
    if abs(audio - video) > 0.1 * len(outputs):
        raise MediaMismatchError(f"Aligned audio mismatch: {audio:.2f}s, video {video:.2f}s")
    logger.info("按视频轨合并完成：视频={:.3f}s，音频={:.3f}s，帧数={}", video, audio, frames)


class FFmpegError(OSError):
    def __init__(self, code, errors, progress=b""):
        self.errors = errors
        self.progress = progress
        detail = errors.decode(errors="replace").strip()
        if len(detail) > 8192:
            detail = detail[:4096] + "\n...\n" + detail[-4096:]
        super().__init__(f"FFmpeg exit={code}: {detail}")


async def write_media(services, command, manifest=None, *, segmented=False):
    output = Path(command[-1])
    correct_dts = encode_audio = False
    while True:
        cmd = command[:-1]
        if encode_audio:
            # Allow isolated bad audio packets through the decoder. Validate the result before publishing.
            if "-xerror" in cmd:
                cmd.remove("-xerror")
            cmd.extend(["-c:a", "aac", "-abort_on", "empty_output_stream"])
        if correct_dts:
            cmd.extend(["-bsf:v", CORRECT_TIMESTAMPS])
            if not encode_audio:
                cmd.extend(["-bsf:a", CORRECT_TIMESTAMPS])
        parent = str(output.parent).replace("%", "%%") if segmented else output.parent
        cmd.append(str(Path(parent) / output.name))
        try:
            seconds, _, _ = await run_ffmpeg(services, cmd, manifest)
            return output, seconds
        except FFmpegError as exc:
            errors = exc.errors
            if not correct_dts and b"Non-monotonic DTS" in errors:
                correct_dts = True
                retry = "dts"
            elif not encode_audio and output.suffix in (".mp4", ".ts") and (
                (correct_dts and re.search(rb"\[aost#\d+:\d+/copy\b[^\n]*Non-monotonic DTS", errors))
                or (
                    output.suffix == ".mp4" and b"Invalid data found when processing input" in errors
                    and (re.search(rb"\[aost#\d+:\d+/copy\b", errors) or b"aac_adtstoasc" in errors)
                )
            ):
                encode_audio = True
                retry = "aac"
            else:
                raise
            logger.warning("FFmpeg 写入重试：方式={}，文件={}，原因={}", retry, output, exc)
            # A failed muxer may have already written a partial file or several segments.
            output = output.with_name(f"{retry}-{output.name}")


async def run_ffmpeg(services, command, manifest=None):
    process = await asyncio.create_subprocess_exec(
        ffmpeg_executable(), "-nostdin", "-progress", "pipe:1", *command[1:],
        stdin=asyncio.subprocess.PIPE if manifest else asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE, startupinfo=services.subprocess_start_up_info,
    )
    services.process_manager.add_process(process)
    try:
        progress, errors = await process.communicate(manifest)
    finally:
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
            await process.wait()
        with suppress(ValueError):
            services.process_manager.ffmpeg_processes.remove(process)
    readings = re.findall(rb"out_time_us=(\d+)", progress)
    if process.returncode or not readings:
        raise FFmpegError(process.returncode, errors, progress)
    return int(readings[-1]) / 1_000_000, progress, errors
