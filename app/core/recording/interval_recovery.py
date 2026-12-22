import asyncio
import os
import re
import shutil
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from ...utils import utils
from ...utils.logger import logger
from .output_paths import SEGMENT_NUMBER, reserve_output_stem
from .platform_directories import PLATFORM_FOLDERS
from .recording_strategy import (
    PART_NAME,
    VERIFY_MEDIA,
    FFmpegError,
    MediaMismatchError,
    audio_duration,
    check_durations,
    frame_count,
    interval_workspace,
    media_duration,
    merge_parts,
    retry_file_operation,
    run_ffmpeg,
    source_unchanged,
)


@dataclass
class Clip:
    path: Path
    stat: os.stat_result
    seconds: float
    frames: int
    keys: tuple[bytes, ...]
    streams: tuple
    audio_seconds: float | None = None
    duplicates: list = field(default_factory=list)

    @property
    def start(self):
        return self.stat.st_mtime - self.seconds

    def unchanged(self):
        return source_unchanged(self.path, self.stat)

    def overlaps(self, other):
        if min(len(self.keys), len(other.keys)) == 1:
            return self.keys[0] in other.keys or other.keys[0] in self.keys
        pairs = set(zip(self.keys, self.keys[1:], strict=False))
        return not pairs.isdisjoint(zip(other.keys, other.keys[1:], strict=False))

    async def packets(self, services):
        # Keyframes are only a prefilter. Compare the complete ordered packet payloads for both streams.
        codecs = dict(self.streams[1])
        cmd = [
            "ffmpeg", "-v", "error", "-xerror", "-protocol_whitelist", "file", "-i", str(self.path),
            "-map", "0:v:0", "-map", "0:a:0?", "-c", "copy",
        ]
        # Normalize start codes and access unit delimiters without dropping picture or SEI payloads.
        if codecs.get(b"Video") == b"h264":
            cmd.extend(["-bsf:v", "h264_mp4toannexb,filter_units=remove_types=9"])
        elif codecs.get(b"Video") == b"hevc":
            cmd.extend(["-bsf:v", "hevc_mp4toannexb,filter_units=remove_types=35"])
        if codecs.get(b"Audio") == b"aac":
            cmd.extend(["-bsf:a", "aac_adtstoasc"])
        _, data, _ = await run_ffmpeg(services, [*cmd, "-f", "framehash", "pipe:1"])
        packets = (bytearray(), bytearray())
        for stream, digest in re.findall(rb"(?m)^([01]),(?:[^,\n]*,){4}\s*([0-9a-f]{64})", data):
            packets[int(stream)].extend(bytes.fromhex(digest.decode()))
        if len(packets[0]) != 32 * self.frames or bool(packets[1]) != (b"Audio" in codecs):
            raise OSError("无法完整比对音视频数据包")
        return packets

    async def contains(self, services, other):
        if (
            self.frames < other.frames or self.streams != other.streams or not self.overlaps(other)
            or len(dict(self.streams[1])) != len(self.streams[1])
        ):
            return False
        try:
            large = await self.packets(services)
            small = await other.packets(services)
            return all((offset := a.find(b)) >= 0 and offset % 32 == 0 for a, b in zip(large, small, strict=True))
        except OSError as exc:
            logger.warning("无法确认重复，单独处理 {}：{}", other.path, exc)
            return False

    async def cleanup(self, keep_original=False):
        try:
            if not self.unchanged():
                return
            if keep_original:
                originals = self.path.parent / "original"
                originals.mkdir(exist_ok=True)
                await retry_file_operation(_publish, self.path, originals / self.path.name)
            else:
                await retry_file_operation(self.path.unlink)
            for duplicate in self.duplicates:
                await duplicate.cleanup()
        except OSError as exc:
            logger.warning("MP4 已生成，未能处理原片 {}：{}", self.path, exc)


def _scan(roots, owners, protected, started):
    folders = []
    sources = []
    is_junction = getattr(os.path, "isjunction", None)
    platforms = set(PLATFORM_FOLDERS.values()) | {"快手"}
    for root in sorted(roots, key=lambda p: len(p.parts)):
        if (
            root.name.casefold() == "original" or root.name.startswith(".streamcap-")
            or not root.is_dir() or root.is_symlink() or (is_junction and is_junction(root))
        ):
            continue
        for parent, dirs, names in os.walk(root):
            folder = Path(parent)
            temporary = []
            for name in dirs:
                if not re.fullmatch(r"\.streamcap-[a-z0-9_]{8}", name):
                    continue
                work = folder / name
                if work.is_symlink() or (is_junction and is_junction(work)):
                    continue
                try:
                    if work.stat().st_mtime_ns < started:
                        temporary.append(work)
                except OSError as exc:
                    logger.warning("读取遗留录像目录失败 {}：{}", work, exc)
            dirs[:] = [
                d for d in dirs if d.casefold() != "original" and not d.startswith(".streamcap-")
                and folder / d not in roots
                and not (is_junction and is_junction(folder / d))
            ]
            has_intervals = bool(temporary) or any(PART_NAME.fullmatch(name) for name in names)
            if not has_intervals and not any(name.lower().endswith(".ts") for name in names):
                continue
            present = {name.casefold() for name in names}
            parts, existing = [], []
            for name in names:
                path = folder / name
                ext = path.suffix.lower()
                if ext != ".ts" and not (has_intervals and ext == ".mp4"):
                    continue
                try:
                    if path.is_symlink() or not path.is_file():
                        continue
                    if PART_NAME.fullmatch(name):
                        if path not in protected and path.stat().st_mtime_ns < started:
                            parts.append(path)
                        continue
                    if has_intervals and ext == ".mp4" and not name.startswith(".streamcap-"):
                        existing.append(path)
                    if ext != ".ts" or path in protected:
                        continue
                    family = SEGMENT_NUMBER.sub("", path.stem)
                    if f".{family}.streamcap-lock".casefold() in present:
                        continue
                    if family != path.stem and folder / f"{family}_%03d.ts" in protected:
                        continue
                    if path.stat().st_mtime_ns < started:
                        sources.append(path)
                except OSError:
                    continue
            if not parts and not temporary:
                continue
            authors = owners.get(folder, set())
            platform = folder.parent.name
            if authors == {None}:
                authors = set()
            if not authors and (
                f"{folder.name}.txt" in names or platform in platforms
                or any(platform.startswith(name) and re.fullmatch("[A-Z]+", platform[len(name):]) for name in platforms)
            ):
                authors = {folder.name}
            if not authors:
                authors = {
                    path.stem[:match.start()] for path in existing
                    if (match := re.search(r"_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}", path.stem))
                }
            author = next(iter(authors)) if len(authors) == 1 else None
            if not author:
                logger.warning("无法确定唯一主播，按目录名单独恢复片段 {}", folder)
            folders.append((folder, author, parts, existing, temporary))
    return folders, sources


def _publish(source, dest):
    if os.name == "nt":
        source.rename(dest)
    else:
        os.link(source, dest)
        source.unlink()


async def _move_workspace(work, author, started):
    moved = []
    try:
        for path in work.iterdir():
            if path.is_symlink() or not path.is_file():
                continue
            stat = path.stat()
            if stat.st_mtime_ns >= started:
                continue
            stem = path.stem
            if re.fullmatch(r"(?:(?:aac|dts)-)*(?:merged|segment|repaired)(?:_\d+)?|\d+|\.streamcap-.*", stem):
                stamp = datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d_%H-%M-%S")
                stem = f"{author}_{stamp}"
            try:
                with reserve_output_stem(work.parent / stem, {path.suffix[1:]}, False) as base:
                    dest = Path(f"{base}{path.suffix}")
                    if source_unchanged(path, stat):
                        await retry_file_operation(_publish, path, dest)
                        moved.append(dest)
                        logger.info("移回遗留录像：{} -> {}", path, dest)
            except OSError as exc:
                logger.warning("移回遗留文件失败，保留原件 {}：{}", path, exc)
        if not any(work.iterdir()):
            work.rmdir()
    except OSError as exc:
        logger.warning("清理遗留目录失败 {}：{}", work, exc)
    return moved


async def inspect_clip(services, path, *, verify=False):
    # Packet counts plus decoded keyframes survive TS/MP4 remuxing and timestamp correction.
    stat = path.stat()
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-threads", "1", "-protocol_whitelist", "file",
        "-probesize", "32M", "-analyzeduration", "30000000",
    ]
    if not verify:
        cmd.extend(["-skip_frame", "nokey"])
    cmd.extend(["-i", str(path), "-map", "0:v:0", "-map", "0:a:0?"])
    cmd.extend(VERIFY_MEDIA if verify else ["-c", "copy"])
    cmd.extend(["-f", "null", "-", "-map", "0:v:0"])
    # The checksum output needs a monotonic sequence even when the source timestamps jump backwards.
    cmd.extend(["-vf", "select=key,setpts=N" if verify else "setpts=N"])
    cmd.extend(["-fps_mode", "passthrough", "-f", "framemd5", "pipe:1"])
    _, data, info = await run_ffmpeg(services, cmd)
    header = info.partition(b"Stream mapping:")[0]
    streams = re.findall(rb"Stream #0:\d+.*?: (Video|Audio): (\w+)", header)
    size = re.search(rb"#dimensions 0: (\d+x\d+)", data)
    keys = tuple(re.findall(rb"(?m)^0,.*?,\s*([a-f0-9]{32})\s*$", data))
    if not size or not keys or not streams:
        raise OSError("无法确认视频完整性")
    seconds = media_duration(info)
    clip = Clip(path, stat, seconds, frame_count(data), keys, (size[1], tuple(streams)))
    if verify:
        clip.audio_seconds = audio_duration(info)
    if not clip.unchanged() or seconds <= 0:
        raise OSError("文件仍在变动或时长无效")
    return clip


async def verify_conversion(services, clips, output, *, repair=False):
    seconds = sum(clip.seconds for clip in clips)
    result = await inspect_clip(services, output, verify=True)
    if repair:
        # Re-encoding changes the keyframes. Check dimensions and stream types as well as frame and sample counts.
        same_video = result.streams[0] == clips[0].streams[0] and (
            sorted(kind for kind, _ in result.streams[1]) == sorted(kind for kind, _ in clips[0].streams[1])
        )
    else:
        same_video = result.streams == clips[0].streams and result.keys == tuple(
            key for clip in clips for key in clip.keys
        )
    if not same_video or result.frames != sum(clip.frames for clip in clips):
        raise MediaMismatchError("转换结果与原片不一致")
    await check_durations(
        services, [clip.path for clip in clips], [(result.audio_seconds, result.seconds, result.frames)], seconds,
        repair=repair, tolerance=max(1, len(clips) * 0.25), keys_match=not repair,
    )
    if not all(clip.unchanged() for clip in clips):
        raise OSError("转换过程中原片发生变化")


def _output_name(source, author, preferred_name):
    if author is None:
        return source.stem
    return preferred_name or f"{author}_{datetime.now():%Y-%m-%d_%H-%M-%S}"


async def _salvage(manager, source, stat, author, preferred_name):
    services = manager.services
    if not services.recording_enabled or manager._deferred_checks is not None or not source_unchanged(source, stat):
        return
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-protocol_whitelist", "file",
        "-probesize", "64M", "-analyzeduration", "60000000", "-err_detect", "ignore_err",
        "-i", str(source), "-map", "0:v?", "-map", "0:a?", "-fps_mode", "passthrough",
    ]
    # An input or muxer failure alone never proves that the original is unrecoverable.
    try:
        _, packets, info = await run_ffmpeg(services, [*cmd, "-max_error_rate", "1", "-f", "framecrc", "pipe:1"])
    except FFmpegError as exc:
        packets, info = exc.progress, exc.errors
    if b"Input #0, mpegts," not in info or re.search(
        rb"Permission denied|Input/output error|No space left|Cannot allocate|Error reading|Error opening|"
        rb"not supported|not found|Conversion failed|Immediate exit requested", info, re.IGNORECASE,
    ):
        return
    if not re.search(rb"(?m)^\d+,\s*-?\d+,", packets):
        failures = re.findall(
            rb"error while decoding|error submitting packet to decoder|error decoding|"
            rb"invalid data found when processing input|decode_slice_header error", info, re.IGNORECASE,
        )
        if (
            len(failures) >= 10 and b"progress=end" in packets and b"Output file is empty" in info
            and services.recording_enabled and manager._deferred_checks is None and source_unchanged(source, stat)
        ):
            await retry_file_operation(source.unlink)
            logger.warning("删除无法恢复的 TS：{}，解码错误={}，无可用音视频帧", source, len(failures))
        return
    if not services.recording_enabled or manager._deferred_checks is not None:
        return
    reserve = float(services.settings_config.user_config.get("recording_space_threshold") or 0) * 1024**3
    if shutil.disk_usage(source.parent).free < reserve + stat.st_size:
        raise OSError("磁盘可用空间不足")
    async with interval_workspace(source.parent) as work:
        output = Path(work) / "repaired.mp4"
        await run_ffmpeg(services, [
            *cmd, "-n", "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-threads:v", "2",
            "-c:a", "aac", "-abort_on", "empty_output", str(output),
        ])
        await run_ffmpeg(services, [
            "ffmpeg", "-v", "error", "-xerror", "-i", str(output), "-map", "0:v?", "-map", "0:a?",
            "-abort_on", "empty_output+empty_output_stream", "-f", "null", "-",
        ])
        if not services.recording_enabled or manager._deferred_checks is not None or not source_unchanged(source, stat):
            return
        preferred = source.parent / _output_name(source, author, preferred_name)
        with reserve_output_stem(preferred, {"mp4"}, False) as stem:
            dest = Path(f"{stem}.mp4")
            await retry_file_operation(_publish, output, dest)
        logger.info("抢救可解码内容，保留原片：{} -> {}", source, dest)
        originals = source.parent / "original"
        originals.mkdir(exist_ok=True)
        if source_unchanged(source, stat):
            await retry_file_operation(_publish, source, originals / source.name)


async def _read_source(manager, path, author, preferred_name=None):
    stat = path.stat()
    try:
        return await inspect_clip(manager.services, path)
    except OSError as exc:
        if path.suffix.lower() != ".ts" or exc.errno is not None:
            raise
        logger.warning("无法正常读取 TS，检查可恢复内容 {}：{}", path, exc)
        async with manager.recovery_lock:
            await _salvage(manager, path, stat, author, preferred_name)
        return None


async def _recover_group(services, clips, *, author=None, keep_original=False, preferred_name=None):
    source = clips[0].path
    folder = source.parent
    required = sum(clip.stat.st_size for clip in clips)
    mixed = len({clip.path.suffix for clip in clips}) > 1
    reserve = float(services.settings_config.user_config.get("recording_space_threshold") or 0) * 1024**3
    if shutil.disk_usage(folder).free < reserve + required * (2 if mixed else 1):
        raise OSError("磁盘可用空间不足")
    async with interval_workspace(folder) as work:
        paths = []
        for index, clip in enumerate(clips):
            path = clip.path
            if mixed and path.suffix == ".mp4":
                # The concat demuxer requires matching time bases.
                path = Path(work) / f"{index}.ts"
                await run_ffmpeg(services, [
                    "ffmpeg", "-n", "-v", "error", "-xerror", "-i", str(clip.path), "-map", "0",
                    "-c", "copy", "-f", "mpegts", str(path),
                ])
            paths.append(path)
        try:
            (output,) = await merge_parts(services, paths, work, "mp4")
            await verify_conversion(services, clips, output)
        except FFmpegError as exc:
            if not re.search(
                rb"corrupt decoded frame|error while decoding MB|\[vost#[^\n]+Not yet implemented|"
                rb"dimensions not set|Stream map [^\n]+matches no streams|\[vist#[^\n]+Invalid data",
                exc.errors,
            ):
                raise
            if not services.recording_enabled:
                return
            logger.warning("视频封装或解码异常，尝试重新编码并保留原片：{}", paths)
            (output,) = await merge_parts(services, paths, work, "mp4", repair=True)
            await verify_conversion(services, clips, output, repair=True)
            keep_original = True
        if not services.recording_enabled:
            return
        preferred = _output_name(source, author, preferred_name)
        with reserve_output_stem(folder / preferred, {"mp4"}, False) as stem:
            dest = Path(f"{stem}.mp4")
            await retry_file_operation(_publish, output, dest)
        logger.info("录像恢复完成：{} -> {}", [clip.path for clip in clips], dest)
        for clip in clips:
            await clip.cleanup(keep_original)


async def _restore(manager, clips, author=None, keep_original=False, attempt=0, preferred_name=None):
    paths = [clip.path for clip in clips]
    try:
        async with manager.recovery_lock:
            if not manager.services.recording_enabled or manager._deferred_checks is not None:
                return
            if not all(clip.unchanged() for clip in clips):
                return
            await _recover_group(
                manager.services, clips, author=author, keep_original=keep_original, preferred_name=preferred_name,
            )
    except (OSError, ValueError) as exc:
        logger.warning("录像恢复失败，保留原片 {}：{}", paths, exc)
        if getattr(exc, "winerror", None) == 32:
            manager.schedule_recovery(
                paths, author=author, keep_original=keep_original, attempt=attempt, preferred_name=preferred_name,
            )
        elif len(clips) > 1 and isinstance(exc, (FFmpegError, MediaMismatchError)):
            # An invalid clip must not prevent the other clips from being saved.
            for clip in clips:
                await _restore(manager, [clip], author, keep_original, attempt, preferred_name)
        elif paths[0].suffix.lower() == ".ts" and isinstance(exc, (FFmpegError, MediaMismatchError)):
            async with manager.recovery_lock:
                try:
                    await _salvage(manager, paths[0], clips[0].stat, author, preferred_name)
                except OSError as error:
                    logger.warning("抢救录像失败，保留原片 {}：{}", paths[0], error)


async def retry_recordings(manager, paths, author, keep_original, attempt, scheduled, preferred_name=None):
    groups = []
    group = []
    for path in paths:
        if not manager.services.recording_enabled or manager._deferred_checks is not None:
            return
        if author is None:
            family = SEGMENT_NUMBER.sub("", path.stem)
            if path.with_suffix(".mp4").exists() or (path.parent / f".{family}.streamcap-lock").exists():
                return
        elif not PART_NAME.fullmatch(path.name):
            logger.warning("间隔录像恢复：无法识别片段 {}", path)
            group = []
            continue
        try:
            if path.is_symlink() or not path.is_file():
                raise OSError("文件缺失或为符号链接")
            if path.stat().st_mtime_ns > scheduled:
                raise OSError("文件在重试前已变化")
            clip = await _read_source(manager, path, author, preferred_name)
            if not clip:
                group = []
                continue
        except OSError as exc:
            logger.warning("录像补救跳过 {}：{}", path, exc)
            if getattr(exc, "winerror", None) == 32:
                manager.schedule_recovery(
                    [path], author=author, keep_original=keep_original, attempt=attempt, preferred_name=preferred_name,
                )
            group = []
            continue
        if not group or path.parent != group[-1].path.parent or clip.streams != group[-1].streams:
            group = []
            groups.append(group)
        group.append(clip)
    for clips in groups:
        await _restore(manager, clips, author, keep_original, attempt, preferred_name)


async def _covered_by_output(services, clip, output, published=None):
    if not output.is_file() or output.is_symlink():
        return False
    try:
        if published is None:
            published = await inspect_clip(services, output)
        if not await published.contains(services, clip):
            return False
        await inspect_clip(services, output, verify=True)
        if services.recording_enabled and published.unchanged() and clip.unchanged():
            await clip.cleanup()
            logger.info("已核实成品包含完整原片：{} -> {}", clip.path, output)
            return True
    except OSError as exc:
        logger.warning("无法确认已有成品 {}：{}", output, exc)
    return False


async def recover_recordings(manager, started):
    services = manager.services
    roots = {Path(manager.settings.get_video_save_path()).absolute()}
    owners = {}
    protected = set()
    for rec in manager.recordings:
        if rec.recording_dir:
            folder = Path(rec.recording_dir).absolute()
            roots.add(folder)
            owners.setdefault(folder, set()).add(utils.clean_name(rec.streamer_name))
        state = rec.strategy_state
        protected.update(Path(p["path"]).absolute() for p in state.get("parts", []))
        if current := state.get("current"):
            protected.add(Path(current["path"]).absolute())
        # Stopped hourly tasks won't receive the offline check that normally ends their batch.
        if state.get("mode") == "hourly" and (not rec.monitor_status or rec.paused_today):
            async with rec.settings_lock:
                if rec.is_recording or (rec.monitor_status and not rec.paused_today):
                    continue
                pending = [Path(p["path"]).absolute() for p in state.get("parts", [])]
                if current:
                    pending.append(Path(current["path"]).absolute())
                if pending and state.get("format") == "mp4":
                    author = utils.clean_name(rec.streamer_name, pending[0].parent.name)
                    preferred = Path(state["preferred"]).name if state.get("preferred") else None
                    await retry_recordings(manager, pending, author, False, 0, started, preferred)
                    if not any(path.exists() for path in pending):
                        state.pop("current", None)
                        state["parts"] = []
                        await manager.persist_recordings()

    folders, sources = await asyncio.to_thread(_scan, roots, owners, protected, started)
    logger.info("启动录像恢复：间隔录像目录={}，待补转 TS={}", len(folders), len(sources))
    for folder, author, parts, existing, temporary in folders:
        if not services.recording_enabled or manager._deferred_checks is not None:
            return
        name = author or utils.clean_name(folder.name, "直播间")
        for work in temporary:
            for path in await _move_workspace(work, name, started):
                if path.suffix.lower() == ".mp4":
                    existing.append(path)
                elif path.suffix.lower() == ".ts":
                    sources.append(path)
        clips = []
        for path in parts:
            if not services.recording_enabled or manager._deferred_checks is not None:
                return
            try:
                if clip := await _read_source(manager, path, name):
                    clips.append(clip)
            except OSError as exc:
                logger.warning("间隔录像恢复：跳过 {}，{}", path, exc)
                if getattr(exc, "winerror", None) == 32:
                    manager.schedule_recovery([path], author=name)

        # A matching title card is not proof that the entire clip was published.
        unique = []
        for clip in sorted(clips, key=lambda c: (-c.frames, "_" in c.path.stem, c.path.suffix == ".mp4")):
            for item in unique:
                if await item.contains(services, clip):
                    item.duplicates.append(clip)
                    logger.info("完整重复片段，待主片恢复后清理：{} -> {}", clip.path, item.path)
                    break
            else:
                unique.append(clip)
        for path in existing:
            if not unique:
                break
            if not services.recording_enabled or manager._deferred_checks is not None:
                return
            try:
                output = await inspect_clip(services, path)
                for clip in unique.copy():
                    if output.overlaps(clip) and await _covered_by_output(services, clip, path, output):
                        unique.remove(clip)
            except OSError as exc:
                logger.warning("无法核对已有录像 {}：{}", path, exc)
        groups = []
        for clip in sorted(unique, key=lambda c: c.start):
            # Hourly captures can be separated by up to one interval.
            if (
                not groups or not author or clip.streams != previous.streams
                or clip.start - previous.stat.st_mtime > 3600 or any(clip.overlaps(item) for item in groups[-1])
            ):
                groups.append([])
            groups[-1].append(clip)
            previous = clip
        for group in groups:
            if not services.recording_enabled or manager._deferred_checks is not None:
                return
            await _restore(manager, group, name)

    for path in sources:
        if not services.recording_enabled or manager._deferred_checks is not None:
            return
        try:
            if path.is_symlink() or path.stat().st_mtime_ns >= started:
                continue
            logger.info("启动补转 TS：{}", path)
            clip = await _read_source(manager, path, None)
            if not clip or await _covered_by_output(services, clip, path.with_suffix(".mp4")):
                continue
            await _restore(manager, [clip])
        except (OSError, ValueError) as exc:
            logger.warning("启动补转失败，保留原片 {}：{}", path, exc)
            if getattr(exc, "winerror", None) == 32:
                manager.schedule_recovery([path])
    logger.info("启动录像恢复扫描结束")
