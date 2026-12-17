import asyncio
import os
import re
import shutil
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from ...utils import utils
from ...utils.logger import logger
from .output_paths import reserve_output_stem
from .platform_directories import PLATFORM_FOLDERS
from .recording_strategy import PART_NAME, VERIFY_MEDIA, check_audio_duration, merge_parts, run_ffmpeg


@dataclass
class Clip:
    path: Path
    stat: os.stat_result
    seconds: float
    frames: int
    keys: tuple[bytes, ...]
    streams: tuple

    @property
    def start(self):
        return self.stat.st_mtime - self.seconds

    def unchanged(self):
        current = self.path.stat(follow_symlinks=False)
        return (
            os.path.samestat(current, self.stat)
            and current.st_size == self.stat.st_size
            and current.st_mtime_ns == self.stat.st_mtime_ns
        )

    def overlaps(self, other):
        if min(len(self.keys), len(other.keys)) == 1:
            return self.keys[0] in other.keys or other.keys[0] in self.keys
        # A single shared title card is insufficient evidence of duplicate footage.
        pairs = set(zip(self.keys, self.keys[1:], strict=False))
        return not pairs.isdisjoint(zip(other.keys, other.keys[1:], strict=False))


def _scan(roots, owners, protected, started):
    folders = []
    is_junction = getattr(os.path, "isjunction", None)
    for root in sorted(roots, key=lambda p: len(p.parts)):
        if not root.is_dir() or root.is_symlink() or (is_junction and is_junction(root)):
            continue
        for parent, dirs, names in os.walk(root):
            folder = Path(parent)
            dirs[:] = [
                d for d in dirs if not d.startswith(".streamcap-") and folder / d not in roots
                and not (is_junction and is_junction(folder / d))
            ]
            if not any(PART_NAME.fullmatch(name) for name in names):
                continue
            parts, existing = [], []
            for name in names:
                path = folder / name
                if path.suffix.lower() not in (".ts", ".mp4") or path.is_symlink():
                    continue
                if PART_NAME.fullmatch(name):
                    try:
                        if path.stat().st_mtime_ns < started and path.is_file():
                            (existing if path in protected else parts).append(path)
                    except OSError:
                        continue
                elif not name.startswith(".streamcap-") and path.is_file():
                    existing.append(path)
            if not parts:
                continue
            authors = owners.get(folder, set())
            if not authors and (f"{folder.name}.txt" in names or folder.parent.name in PLATFORM_FOLDERS.values()):
                authors = {folder.name}
            if not authors:
                authors = {
                    path.stem[:match.start()] for path in existing
                    if (match := re.search(r"_\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2}", path.stem))
                }
            if len(authors) != 1 or not next(iter(authors)):
                logger.warning("间隔录像恢复：无法确定唯一主播，保留原片 {}", folder)
                continue
            folders.append((folder, next(iter(authors)), parts, existing))
    return folders


async def _inspect(services, path, *, verify=False):
    # Packet counts plus decoded keyframes survive TS/MP4 remuxing and timestamp correction.
    stat = path.stat()
    cmd = ["ffmpeg", "-hide_banner", "-nostats", "-threads", "1", "-protocol_whitelist", "file"]
    if not verify:
        cmd.extend(["-skip_frame", "nokey"])
    cmd.extend(["-i", str(path), "-map", "0:v:0", "-map", "0:a:0?"])
    cmd.extend(VERIFY_MEDIA if verify else ["-c", "copy"])
    cmd.extend(["-f", "null", "-", "-map", "0:v:0"])
    if verify:
        cmd.extend(["-vf", "select=key"])
    cmd.extend(["-fps_mode", "passthrough", "-f", "framemd5", "pipe:1"])
    _, data, info = await run_ffmpeg(services, cmd)
    header = info.partition(b"Stream mapping:")[0]
    duration = re.search(rb"Duration: (\d+):(\d+):([\d.]+)", header)
    streams = re.findall(rb"Stream #0:\d+.*?: (Video|Audio): (\w+)", header)
    size = re.search(rb"#dimensions 0: (\d+x\d+)", data)
    frames = re.findall(rb"(?m)^frame=(\d+)", data)
    keys = tuple(re.findall(rb"(?m)^0,.*?,\s*([a-f0-9]{32})\s*$", data))
    if not duration or not size or not frames or not keys or not streams or int(frames[-1]) == 0:
        raise OSError("无法确认视频完整性")
    seconds = int(duration[1]) * 3600 + int(duration[2]) * 60 + float(duration[3])
    if verify:
        check_audio_duration(info, seconds)
    clip = Clip(path, stat, seconds, int(frames[-1]), keys, (size[1], tuple(streams)))
    if not clip.unchanged() or seconds <= 0:
        raise OSError("文件仍在变动或时长无效")
    return clip


async def _recover_group(services, folder, author, clips):
    required = sum(clip.stat.st_size for clip in clips)
    mixed = len({clip.path.suffix for clip in clips}) > 1
    reserve = float(services.settings_config.user_config.get("recording_space_threshold") or 0) * 1024**3
    if shutil.disk_usage(folder).free < reserve + required * (2 if mixed else 1):
        raise OSError("磁盘可用空间不足")
    timestamp = datetime.fromtimestamp(clips[0].start).strftime("%Y-%m-%d_%H-%M-%S")
    preferred = folder / f"{author}_{timestamp}"
    with TemporaryDirectory(dir=folder, prefix=".streamcap-") as work:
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
        seconds = sum(clip.seconds for clip in clips)
        (output,) = await merge_parts(services, paths, work, "mp4", seconds)
        result = await _inspect(services, output, verify=True)
        if (
            result.streams != clips[0].streams or result.frames != sum(clip.frames for clip in clips)
            or result.keys != tuple(key for clip in clips for key in clip.keys)
            or abs(result.seconds - seconds) > max(1, len(clips) * 0.25)
            or not all(clip.unchanged() for clip in clips)
        ):
            raise OSError("恢复结果与原片不一致")
        if not services.recording_enabled:
            return
        with reserve_output_stem(preferred, {"mp4"}, False) as stem:
            dest = Path(f"{stem}.mp4")
            output.rename(dest)
        logger.info("间隔录像恢复完成：{} 个片段 -> {}", len(clips), dest)
        for clip in clips:
            if clip.unchanged():
                clip.path.unlink()


async def recover_intervals(manager, started):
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

    folders = await asyncio.to_thread(_scan, roots, owners, protected, started)
    for folder, author, parts, existing in folders:
        clips = []
        for path in parts + existing:
            if not services.recording_enabled or manager._deferred_checks is not None:
                return
            if not clips and path in existing:
                break
            try:
                clip = await _inspect(services, path)
            except OSError as exc:
                logger.warning("间隔录像恢复：跳过 {}，{}", path, exc)
                continue
            if path in parts:
                clips.append(clip)
            else:
                clips = [item for item in clips if not item.overlaps(clip)]

        # Prefer raw captures over numbered outputs and MP4 attempts of the same footage.
        unique = []
        for clip in sorted(clips, key=lambda c: ("_" in c.path.stem, c.path.suffix == ".mp4", -c.frames)):
            if not any(clip.overlaps(item) for item in unique):
                unique.append(clip)
        groups = []
        for clip in sorted(unique, key=lambda c: c.start):
            # Hourly captures can be separated by up to one interval.
            if not groups or clip.streams != previous.streams or clip.start - previous.stat.st_mtime > 3600:
                groups.append([])
            groups[-1].append(clip)
            previous = clip
        for group in groups:
            if not services.recording_enabled or manager._deferred_checks is not None:
                return
            try:
                await _recover_group(services, folder, author, group)
            except (OSError, ValueError) as exc:
                logger.warning("间隔录像恢复失败，保留原片 {}：{}", folder, exc)
