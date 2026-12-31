import asyncio
import os
import re
import shutil
import sys
import time
from contextlib import ExitStack, nullcontext, suppress
from datetime import datetime, timedelta
from functools import partial
from pathlib import Path
from typing import TypeVar
from urllib.parse import parse_qs, urlsplit

from ...messages import desktop_notify, message_pusher
from ...models.media.video_quality_model import VideoQuality
from ...models.recording.recording_status_model import RecordingStatus
from ...scripts.ffmpeg_install import ffmpeg_executable
from ...utils import utils
from ...utils.logger import logger
from ..media import ffmpeg_builders
from ..media.direct_downloader import DirectStreamDownloader
from ..platforms import platform_handlers
from ..platforms.kuaishou import guest_url
from ..platforms.platform_handlers import StreamData
from ..runtime.process_manager import BackgroundService
from .capture_progress import CaptureProgress
from .interval_recovery import inspect_clip, verify_conversion
from .output_paths import (
    prepare_recording_directory,
    recording_output_files,
    reserve_output_stem,
    usable_recording_name,
)
from .recording_log import failure_reason, ffmpeg_diagnostics
from .recording_strategy import (
    RecordingStrategy,
    interval_workspace,
    media_duration,
    merge_parts,
    retry_file_operation,
    run_ffmpeg,
)

T = TypeVar("T")


class LiveStreamRecorder:
    DEFAULT_SEGMENT_TIME = "1800"
    DEFAULT_SAVE_FORMAT = "mp4"
    DEFAULT_QUALITY = VideoQuality.OD
    STALL_TIMEOUT_SECONDS = 45
    MIN_VALID_OUTPUT_BYTES = 1024
    TEMPORARY_TS_TARGET_FORMATS = {"mov", "mkv", "nut", "flv"}

    def __init__(self, services, recording, recording_info):
        self.services = services
        self.settings = services.settings_config
        self.recording = recording
        self.recording_info = recording_info
        self.subprocess_start_info = services.subprocess_start_up_info
        self.should_stop = False  # manually stopped
        self.stop_reason = "manual"
        self.log = services.recording_manager.log
        self.check_failures = []
        self.output_started = False
        self.recheck_after_edit = False
        self.capture_finished = asyncio.Event()
        self._refresh_task = None
        self.auto_stop_requested = False

        self.user_config = self.settings.user_config
        self.strategy = RecordingStrategy(self)
        self.account_config = self.settings.accounts_config
        self.platform_key = self._get_info("platform_key")
        self.cookies = None if self.platform_key == "kuaishou" else self.settings.cookies_config.get(self.platform_key)

        self.platform = self._get_info("platform")
        self.live_url = self._get_info("live_url")
        self.output_dir = self._get_info("output_dir")
        self.segment_record = self._get_info("segment_record", default=False)
        self.segment_time = self._get_info("segment_time", default=self.DEFAULT_SEGMENT_TIME)
        self.quality = self._get_info("quality", default=self.DEFAULT_QUALITY)
        self.video_bitrate = self._get_info("video_bitrate")
        self.save_format = self._get_info("save_format", default=self.DEFAULT_SAVE_FORMAT).lower()
        self.proxy = self.is_use_proxy()
        self.direct_downloader = None
        self.uses_temporary_ts_capture = False
        self.segment_conversion_tasks: dict[str, asyncio.Task[str | None]] = {}
        self.failed_segments: set[str] = set()
        self.capture_failed = False
        self.min_valid_recording_duration = 25
        self.recording_start_time = 0
        self.services.language_manager.add_observer(self)
        self._ = {}
        self.load()

    @property
    def app(self):
        bridges = self.services.snapshot_bridges()
        return bridges[0] if bridges else None

    def load(self):
        language = self.services.language_manager.language
        for key in ("recording_manager", "stream_manager"):
            self._.update(language.get(key, {}))

    def _get_info(self, key: str, default: T = None) -> T:
        return self.recording_info.get(key, default) or default

    def is_use_proxy(self):
        default_proxy_platform = self.user_config.get("default_platform_with_proxy", "")
        proxy_list = [item for item in default_proxy_platform.replace("，", ",").replace(" ", "").split(",") if item]
        if self.user_config.get("enable_proxy") and self.platform_key in proxy_list:
            self.proxy = self.services.proxy_manager.get_proxy()
            return self.proxy
        return None

    def get_status_check_proxy(self):
        if self.user_config.get("enable_proxy"):
            return self.services.proxy_manager.get_status_check_proxy()
        return None

    def _get_status_check_attempts(self) -> int:
        if not self.services.proxy_manager.is_subscription_active():
            return 1

        proxy_count = len(self.services.proxy_manager.subscription_proxy_addresses)
        if proxy_count <= 0:
            return 1

        return min(proxy_count, 3)

    def _get_filename(self, stream_info: StreamData) -> str:
        live_title = None
        stream_info.title = utils.clean_name(stream_info.title, None)
        if self.user_config.get("filename_includes_title") and stream_info.title:
            stream_info.title = self._clean_and_truncate_title(stream_info.title) or stream_info.title
            live_title = stream_info.title

        name = self.recording.streamer_name
        if not name or name == self._["live_room"]:
            name = stream_info.anchor_name
        path_name = utils.clean_name(name)
        if not usable_recording_name(path_name) or (name == self._["live_room"] and not self.recording.custom_name):
            user_id = str(self.recording.platform_user_id or "")
            path_name = user_id if usable_recording_name(user_id) else self.recording.rec_id
            logger.info("主播昵称无法用于录制路径，改用标识：{}", path_name)
        stream_info.anchor_name = path_name

        now = time.strftime("%Y-%m-%d_%H-%M-%S", time.localtime())

        custom_template = self.user_config.get("custom_filename_template")
        if custom_template:
            filename = custom_template
            filename = filename.replace("{anchor_name}", stream_info.anchor_name or "")
            filename = filename.replace("{title}", live_title or "")
            filename = filename.replace("{time}", now)
            filename = filename.replace("{platform}", stream_info.platform or "")

            while "__" in filename:
                filename = filename.replace("__", "_")

            filename = filename.strip("_")

            if not filename:
                full_filename = "_".join(i for i in (stream_info.anchor_name, live_title, now) if isinstance(i, str))
            else:
                full_filename = filename
        else:
            full_filename = "_".join(i for i in (stream_info.anchor_name, live_title, now) if isinstance(i, str))

        return full_filename

    def _get_output_dir(self, stream_info: StreamData) -> str:
        now = datetime.today().strftime("%Y-%m-%d_%H-%M-%S")
        cached = self.recording.recording_dir
        custom = self.recording.custom_dir
        if cached and (custom or not self.user_config.get("folder_name_time") or now[:10] in cached):
            try:
                prepare_recording_directory(cached, create=custom)
                return cached
            except (OSError, ValueError) as exc:
                logger.warning("原录制目录不可写，改用设置中的保存路径：{}，原因={}", cached, exc)

        output_dir = self.settings.get_video_save_path()
        if self.user_config.get("folder_name_platform"):
            output_dir = os.path.join(output_dir, stream_info.platform)
        if self.user_config.get("folder_name_author"):
            output_dir = os.path.join(output_dir, stream_info.anchor_name)
        if self.user_config.get("folder_name_time"):
            output_dir = os.path.join(output_dir, now[:10])
        if self.user_config.get("folder_name_title") and stream_info.title:
            live_title = self._clean_and_truncate_title(stream_info.title)
            if self.user_config.get("folder_name_time"):
                output_dir = os.path.join(output_dir, f"{live_title}_{stream_info.anchor_name}")
            else:
                output_dir = os.path.join(output_dir, f"{now[:10]}_{live_title}")
        prepare_recording_directory(output_dir, create=True)
        return output_dir

    def _write_streamer_info(self, stream_info: StreamData) -> None:
        if (
            not self.user_config.get("folder_name_author")
            or not stream_info.anchor_name
            or (stream_info.extra or {}).get("account_status")
        ):
            return

        # A saved recording directory may already include the date and title subfolders.
        output_dir = Path(self.recording.recording_dir)
        author_name = Path(stream_info.anchor_name)
        author_dir = Path(self.recording_info["output_dir"])
        if self.user_config.get("folder_name_platform") and stream_info.platform:
            author_dir /= stream_info.platform
        author_dir /= author_name
        if sys.platform == "linux":
            author_dir = Path(str(author_dir).replace(" ", "_"))
        if not output_dir.is_relative_to(author_dir):
            # Custom save paths can also contain a named streamer folder.
            for folder in (output_dir, *output_dir.parents[:2]):
                if Path(folder.name) == author_name:
                    author_dir = folder
                    break
            else:
                return

        recording = self.recording
        name = recording.streamer_name or stream_info.anchor_name
        lines = [" ".join(name.splitlines()), recording.live_url or self.live_url or recording.url]
        platform = recording.platform or stream_info.platform
        if platform:
            lines.append(f"直播平台：{platform}")
        if recording.platform_user_id:
            label = "抖音号" if self.platform_key == "douyin" else "平台账号"
            lines.append(f"{label}：{recording.platform_user_id}")
        profile_url = None
        if self.platform_key == "douyin":
            if recording.douyin_sec_uid:
                profile_url = f"https://www.douyin.com/user/{recording.douyin_sec_uid}"
            elif recording.url.startswith("https://www.douyin.com/user/"):
                profile_url = recording.url
        elif self.platform_key == "kuaishou":
            profile_url = recording.kuaishou_profile_url
        if profile_url:
            lines.append(f"主播主页：{profile_url.partition('?')[0].partition('#')[0]}")

        info_path = author_dir / f"{stream_info.anchor_name}.txt"
        try:
            with info_path.open("x", encoding="utf-8") as info_file:
                info_file.write("\n".join(lines) + "\n")
        except FileExistsError:
            pass
        except OSError as exc:
            logger.warning("无法写入主播说明文件 {}：{}", info_path, exc)

    @staticmethod
    def _clean_and_truncate_title(title: str) -> str | None:
        if not title:
            return None
        cleaned_title = title[:30].replace("，", ",").replace(" ", "")
        return cleaned_title

    def _get_output_files(self, save_file_path: str) -> list[str]:
        return recording_output_files(save_file_path, self.segment_record)

    def _get_output_size(self, save_file_path: str) -> int:
        total_size = 0
        for output_file in self._get_output_files(save_file_path):
            try:
                total_size += os.path.getsize(output_file)
            except OSError:
                continue
        return total_size

    def _get_output_progress_marker(self, save_file_path: str) -> tuple[str, int] | None:
        output_files = self._get_output_files(save_file_path)
        if not output_files:
            return None

        latest_output = output_files[-1]
        try:
            latest_size = os.path.getsize(latest_output)
        except OSError:
            return None

        return latest_output, latest_size

    def _cleanup_invalid_output_files(self, save_file_path: str) -> bool:
        valid_output_found = False
        removed_files = []

        for output_file in self._get_output_files(save_file_path):
            try:
                file_size = os.path.getsize(output_file)
            except OSError:
                continue

            if file_size >= self.MIN_VALID_OUTPUT_BYTES:
                valid_output_found = True
                continue

            try:
                os.remove(output_file)
                removed_files.append(output_file)
            except OSError as e:
                logger.warning(f"Failed to remove incomplete recording file {output_file}: {e}")

        if removed_files:
            logger.warning(f"Removed incomplete recording files: {removed_files}")

        return valid_output_found

    def _log_capture_end(self, seconds, valid, stalled, failure=None, *, previous_seconds=0):
        if not valid:
            seconds = 0
        elif not self.output_started:
            self.log.add(self.recording, "started")
        if self.should_stop:
            event = "paused", self.stop_reason
        elif not self.services.recording_enabled and self.log.storage_error:
            event = "error", self.log.storage_error
        elif stalled:
            event = "error", "stalled", str(self.STALL_TIMEOUT_SECONDS)
        elif failure:
            event = "error", *failure
        elif not valid:
            event = "error", "no_output"
        elif self.recording.status_info == RecordingStatus.STRATEGY_PAUSED:
            event = "paused", RecordingStatus.STRATEGY_PAUSED
        elif self.recording.status_info == RecordingStatus.STRATEGY_COMPLETE:
            event = "complete", RecordingStatus.STRATEGY_COMPLETE
        else:
            event = "finished", "stream_ended"
        self.log.add(self.recording, *event, elapsed=previous_seconds + seconds)

    def _handle_recording_error(self, record_name: str, error_msg: str, duration: int = 2000) -> None:
        manager = self.services.recording_manager
        current = manager.active_recorders.get(self.recording.rec_id)
        if current is not None and current is not self:
            return
        try:
            if not self.recheck_after_edit:
                manager.stop_recording(self.recording, reason=None)
                self.recording.status_info = RecordingStatus.RECORDING_ERROR
            self.services.broadcast_card_update(self.recording)
            self.services.broadcast_pubsub("update", self.recording)
            self.services.broadcast_snack(record_name + " " + error_msg, duration=duration)
        except Exception as e:
            logger.debug(f"Failed to update UI: {e}")

    async def _handle_recording_finished(
        self,
        record_name: str,
        stop_msg: str = "",
        complete_msg: str = "",
        stalled: bool = False,
        valid_output: bool = True,
    ) -> None:
        if self.recheck_after_edit:
            return
        self.recording.is_live = False
        if self.recording.monitor_status:
            self.recording.status_info = RecordingStatus.MONITORING
            display_title = self.recording.title
        else:
            self.recording.status_info = RecordingStatus.STOPPED_MONITORING
            display_title = self.recording.display_title

        self.recording.live_title = None
        if self.should_stop:
            logger.success(stop_msg or f"Live recording has stopped: {record_name}")
        elif stalled:
            logger.warning(f"Live recording stopped after stream stalled: {record_name}")
        else:
            logger.success(complete_msg or f"Live recording completed: {record_name}")
            if valid_output:
                asyncio.create_task(self.end_message_push())

        try:
            self.recording.update({"display_title": display_title})
            self.services.broadcast_card_update(self.recording)
            self.services.broadcast_pubsub("update", self.recording)
        except Exception as e:
            logger.debug(f"Failed to update UI: {e}")

    @property
    def prefers_hls(self):
        return self.user_config.get("default_live_source") != "FLV"

    @property
    def is_douyin_or_tiktok(self):
        return self.platform_key in {"douyin", "tiktok"}

    def _select_source_url(self, stream_info: StreamData):
        hls = stream_info.m3u8_url
        if not hls and self._looks_like_hls_source(stream_info.record_url):
            hls = stream_info.record_url
        flv = stream_info.flv_url
        if self.prefers_hls and hls:
            return hls
        if flv and not self.prefers_hls:
            if hls and self.is_douyin_or_tiktok and "h265" in parse_qs(urlsplit(flv).query).get("codec", []):
                logger.warning("FLV is not supported for h265 codec, use HLS source instead")
                return hls
            return flv
        return stream_info.record_url or hls or flv

    def _normalize_record_url(self, url: str):
        http_record_list = ["shopee", "migu"]
        if self.user_config.get("force_https_recording") and url.startswith("http://"):
            url = url.replace("http://", "https://")

        if self.platform_key in http_record_list:
            url = url.replace("https://", "http://")
        return url

    def _can_retry_input(self):
        rec = self.recording
        manager = self.services.recording_manager
        return (
            self.services.recording_enabled and manager.active_recorders.get(rec.rec_id) is self
            and rec.monitor_status and rec.is_recording and not rec.paused_today and not rec.account_check_blocked
            and not rec.force_stop
            and not self.should_stop and not self.auto_stop_requested and not self.recheck_after_edit
        )

    async def _recording_sources(self, stream_info, first_url):
        if self._looks_like_hls_source(first_url) or (
            stream_info.m3u8_url and first_url == self._normalize_record_url(stream_info.m3u8_url)
        ):
            first_kind = "hls"
        else:
            first_kind = "flv" if stream_info.flv_url or ".flv" in first_url.lower() else "stream"
        preferred_kind = "hls" if self.prefers_hls else "flv"
        yield first_kind, first_url
        if not self._can_retry_input() or not first_url.startswith(("https://", "http://")):
            return
        if not (
            stream_info.flv_url or stream_info.m3u8_url or (stream_info.extra or {}).get("backup_url_list")
            or (stream_info.extra or {}).get("backup_sources")
        ):
            return

        if not self.output_started:
            self.recording.status_info = RecordingStatus.PREPARING_RECORDING
            self.recording.start_time = None
            self.recording_start_time = 0
            self.services.broadcast_card_update(self.recording)
            logger.info("首次打开输入流失败，重新获取直播地址：主播={}", self.recording.streamer_name)
        refreshed = None
        try:
            self._refresh_task = asyncio.create_task(self.fetch_stream(refresh=True))
            timeout = 60 if self.platform_key == "kuaishou" else 15
            refreshed = await asyncio.wait_for(self._refresh_task, timeout=timeout)
        except asyncio.CancelledError:
            if self.should_stop:
                return
            raise
        except Exception as exc:
            logger.warning("刷新直播地址失败，检查已有备用线路：{}", type(exc).__name__)
        finally:
            self._refresh_task = None
        if not self._can_retry_input():
            return
        if await self.services.recording_manager.apply_account_status(self.recording, refreshed):
            return
        if refreshed and not refreshed.is_live:
            status = (refreshed.extra or {}).get("room_status")
            if status == "offline" or (not status and refreshed.is_live is False):
                return
            refreshed = None
        if refreshed:
            before, after = stream_info.extra or {}, refreshed.extra or {}
            if any(
                before.get(k) and after.get(k) and before[k] != after[k]
                for k in ("douyin_sec_uid", "platform_user_id")
            ):
                logger.warning("刷新后主播身份变化，取消换线：{}", self.recording.rec_id)
                return
            self.set_preview_url(refreshed)

        original_host = urlsplit(first_url).hostname
        seen = {first_url}
        candidates = []
        for info in (refreshed, stream_info):
            if not info:
                continue
            extra = info.extra or {}
            sources = [("flv", info.flv_url), ("hls", info.m3u8_url), *extra.get("backup_sources", [])]
            for url in [info.record_url, *(extra.get("backup_url_list") or [])]:
                if isinstance(url, str) and url not in (info.flv_url, info.m3u8_url):
                    sources.append(("flv" if ".flv" in url.lower() else first_kind, url))
            for kind, url in sources:
                if not url or not url.startswith(("http://", "https://")):
                    continue
                if self._looks_like_hls_source(url):
                    kind = "hls"
                url = self._normalize_record_url(url)
                if url in seen:
                    continue
                try:
                    parts = urlsplit(url)
                except ValueError:
                    continue
                if not parts.hostname:
                    continue
                if (
                    kind == "flv" and self.is_douyin_or_tiktok
                    and "h265" in parse_qs(parts.query).get("codec", [])
                ):
                    continue
                seen.add(url)
                candidates.append((kind, url))
        # A refresh can provide the preferred format even when the initial lookup had only one format.
        candidates.sort(key=lambda item: (item[0] != preferred_kind, urlsplit(item[1]).hostname == original_host))
        if refreshed and not candidates and refreshed.record_url and (
            first_url == self._normalize_record_url(refreshed.record_url)
        ):
            candidates.append((first_kind, first_url))
        # A new signature on the same CDN does not fix recurring gaps on that route.
        tried = {(first_kind, original_host)}
        switching = False
        for candidate in candidates:
            if not self._can_retry_input():
                return
            route = candidate[0], urlsplit(candidate[1]).hostname
            switching = switching or self.output_started
            if switching and route in tried:
                continue
            tried.add(route)
            yield candidate

    def set_preview_url(self, stream_info: StreamData):
        self.recording.preview_url = stream_info.m3u8_url or stream_info.flv_url

    def _get_record_format(self, stream_info: StreamData, source_url: str):
        if self.save_format == "mp4" or (self.save_format == "ts" and self.user_config.get("convert_to_mp4")):
            return "mp4", False
        use_flv_record = ["shopee"]
        if stream_info.flv_url:
            if (
                source_url == stream_info.flv_url and source_url != stream_info.m3u8_url
                and not self._looks_like_hls_source(source_url)
                and (self.platform_key in use_flv_record or self.recording.flv_use_direct_download)
            ):
                self.save_format = "flv"
                self.segment_record = False
                return self.save_format, True

            elif self.save_format == "flv":
                codec = utils.get_query_params(stream_info.flv_url, "codec")
                if codec and codec[0] == "h265":
                    logger.warning("FLV is not supported for h265 codec, use TS format instead")
                    self.save_format = "ts"

        return self.save_format, False

    @staticmethod
    def _looks_like_hls_source(*urls: str | None) -> bool:
        return any(isinstance(url, str) and ".m3u8" in url.lower() for url in urls)

    @classmethod
    def should_capture_as_ts_for_requested_format(
        cls, requested_format: str, use_direct_download: bool, record_url: str | None, stream_info: StreamData
    ) -> bool:
        normalized_format = (requested_format or "").lower()
        if use_direct_download or normalized_format not in cls.TEMPORARY_TS_TARGET_FORMATS:
            return False

        return cls._looks_like_hls_source(
            record_url,
            getattr(stream_info, "record_url", None),
            getattr(stream_info, "m3u8_url", None),
        )

    @staticmethod
    def should_delete_original_after_conversion(delete_original_setting: bool, uses_temporary_capture: bool) -> bool:
        # When TS is only a temporary capture container, it should never be
        # kept after the final requested format is produced.
        return uses_temporary_capture or delete_original_setting

    @staticmethod
    def get_post_record_conversion_target(
        capture_format: str, requested_format: str, convert_to_mp4_setting: bool, uses_temporary_capture: bool
    ) -> str | None:
        normalized_capture_format = (capture_format or "").lower()
        normalized_requested_format = (requested_format or "").lower()

        if (
            uses_temporary_capture
            and normalized_requested_format
            and normalized_requested_format != normalized_capture_format
        ):
            return normalized_requested_format

        if normalized_capture_format == "ts" and convert_to_mp4_setting:
            return "mp4"

        return None

    @staticmethod
    def get_converted_output_path(source_file_path: str, target_format: str) -> str:
        normalized_path = source_file_path.replace("\\", "/")
        return normalized_path.rsplit(".", maxsplit=1)[0] + "." + target_format.lower()

    def _get_conversion_candidates(self, save_file_path: str, include_latest_segment: bool = True) -> list[str]:
        output_files = self._get_output_files(save_file_path)
        if self.segment_record and not include_latest_segment:
            output_files = output_files[:-1]

        in_progress_sources = set(self.segment_conversion_tasks)
        return [path for path in output_files if path not in in_progress_sources]

    def _queue_output_conversions(
        self,
        save_file_path: str,
        target_format: str,
        delete_original_after_conversion: bool,
        include_latest_segment: bool = True,
    ) -> None:
        for source_path in self._get_conversion_candidates(save_file_path, include_latest_segment):
            # Retry a failed closed segment once at the end, not on every recording poll.
            if source_path in self.failed_segments and not include_latest_segment:
                continue
            logger.info("录制文件待转换：{} -> {}", source_path, target_format)
            self.segment_conversion_tasks[source_path] = asyncio.create_task(
                self.convert_recording_output(
                    source_path,
                    target_format,
                    delete_original_after_conversion,
                )
            )

    async def _drain_output_conversion_tasks(self, wait_for_all: bool = False) -> list[str]:
        converted_outputs = []
        for source_path, task in list(self.segment_conversion_tasks.items()):
            if not wait_for_all and not task.done():
                continue

            try:
                converted_path = await task
                if converted_path:
                    self.failed_segments.discard(source_path)
                    converted_outputs.append(converted_path)
                else:
                    self.failed_segments.add(source_path)
                    self.log.add(self.recording, "error", "conversion_failed")
            except Exception as e:
                self.failed_segments.add(source_path)
                self.log.add(self.recording, "error", *failure_reason(e, "conversion_failed"))
                logger.error("录制文件转换失败，保留原片 {}：{}", source_path, e)
            finally:
                self.segment_conversion_tasks.pop(source_path, None)

        return converted_outputs

    async def fetch_stream(self, *, priority=False, refresh=False) -> StreamData | None:
        logger.info("获取直播流：主播={}，平台={}", self.recording.streamer_name, self.platform_key)
        self.check_failures.clear()
        manager = self.services.recording_manager
        douyin = self.platform_key == "douyin"
        slots = manager.platform_slots["douyin"] if douyin else nullcontext()
        original_url = self.recording.url
        total_attempts = 1 if self.platform_key == "kuaishou" else self._get_status_check_attempts()
        last_stream_info = None

        attempt = 0
        while attempt < total_attempts:
            attempt += 1
            request_proxy = self.get_status_check_proxy()
            masked_proxy = self.services.proxy_manager.mask_proxy_value(request_proxy) or None

            if total_attempts > 1:
                logger.info(f"Use Proxy [{attempt}/{total_attempts}]: {masked_proxy}")
            else:
                logger.info(f"Use Proxy: {masked_proxy}")

            self.recording.use_proxy = bool(request_proxy or self.proxy)
            guest = self.platform_key == "kuaishou" and not self.settings.use_kuaishou_login
            account = {} if guest else self.account_config.get(self.platform_key, {})
            cookies = self.cookies
            live_url = guest_url(self.live_url) if guest else self.live_url
            if self.platform_key == "kuaishou" and not guest:
                cookies = self.settings.cookies_config.get("kuaishou")
            handler = platform_handlers.get_platform_handler(
                live_url=live_url,
                proxy=request_proxy,
                cookies=cookies,
                record_quality=self.quality,
                platform=self.platform,
                username=account.get("username"),
                password=account.get("password"),
                account_type=account.get("account_type"),
            )

            if not handler:
                logger.warning("No handler found for platform: {}", self.platform_key)
                break

            async with slots:
                if douyin and (
                    self.should_stop or self.recording.paused_today or not self.recording.monitor_status
                    or self.recording.url != original_url or self.recording not in manager.recordings
                ):
                    return None
                try:
                    if isinstance(handler, platform_handlers.KuaishouHandler):
                        stream_info = await handler.get_stream_info(
                            live_url,
                            on_cookies=None if guest else self.services.merge_kuaishou_cookies,
                            profile_url=self.recording.kuaishou_profile_url,
                            room_query=partial(
                                manager.kuaishou_monitor.fetch, self.recording,
                                priority=priority or refresh, refresh=refresh,
                            ),
                        )
                    else:
                        stream_info = await handler.get_stream_info(self.live_url)
                except Exception as exc:
                    failure = failure_reason(exc, "check_failed")
                    self.check_failures.append(failure)
                    logger.warning(
                        "直播检测失败：主播={}，平台={}，第 {} 次，原因={}，详情={}",
                        self.recording.streamer_name, self.platform_key, attempt, *failure,
                    )
                    if douyin and failure == ("http", "444"):
                        slots.back_off()
                        total_attempts = 2 if attempt == 1 and not refresh else attempt
                    last_stream_info = None
                    continue
            last_stream_info = stream_info

            extra = (stream_info.extra or {}) if stream_info else {}
            if extra.get("account_status") or extra.get("room_status"):
                self.recording.is_checking = False
                return stream_info

            if stream_info and getattr(stream_info, "live_url", None):
                self.live_url = stream_info.live_url

            if stream_info and stream_info.is_live and not stream_info.record_url:
                stream_info.record_url = stream_info.m3u8_url or stream_info.flv_url
            if stream_info and stream_info.anchor_name and (
                stream_info.is_live is False or (stream_info.is_live and stream_info.record_url)
            ):
                self.recording.is_checking = False
                return stream_info

            reason = "stream_unavailable" if stream_info and stream_info.is_live else "LIVE_STATUS_CHECK_ERROR"
            self.check_failures.append((reason, ""))
            if attempt < total_attempts:
                logger.warning(f"Fetch stream data failed with proxy {masked_proxy}, retrying next subscription proxy")

        if (
            self.platform_key
            and self.platform_key not in ("kuaishou", "custom")
            and self.services.backend_loop is None
            and not (last_stream_info and last_stream_info.is_live is False)
            and self.recording.monitor_status
            and not self.recording.paused_today
        ):
            fallback, chrome_failure = await manager.stream_browser.fetch(
                self.live_url, self.platform, self.recording.streamer_name, last_stream_info, request_proxy
            )
            if fallback:
                last_stream_info = fallback
            elif chrome_failure:
                self.check_failures.append((chrome_failure, ""))
        if last_stream_info and last_stream_info.is_live and not last_stream_info.record_url:
            last_stream_info = None
        self.recording.is_checking = False
        return last_stream_info

    async def start_recording(self, stream_info: StreamData):
        """
        Construct ffmpeg recording parameters and start recording
        """

        if self.recording.paused_today:
            self.recording.is_recording = False
            self.recording.force_stop = False
            return
        source_url = self._select_source_url(stream_info)
        self.save_format, use_direct_download = self._get_record_format(stream_info, source_url)
        if self.strategy.hourly:
            self.segment_record = False
        requested_save_format = self.save_format
        self.uses_temporary_ts_capture = False
        self.segment_conversion_tasks.clear()
        self.failed_segments.clear()
        self.capture_failed = False
        filename = self._get_filename(stream_info)
        self.output_dir = await asyncio.to_thread(self._get_output_dir, stream_info)
        if self.output_dir != self.recording.recording_dir:
            self.recording.recording_dir = self.output_dir
            self.recording.custom_dir = False
            self.services.run_coro(self.services.recording_manager.persist_recordings())
        record_url = self._normalize_record_url(source_url)
        self.set_preview_url(stream_info)

        if self.should_capture_as_ts_for_requested_format(
            requested_save_format,
            use_direct_download,
            record_url,
            stream_info,
        ):
            self.uses_temporary_ts_capture = True
            self.save_format = "ts"
            logger.info(
                f"Detected HLS/TS source for requested {requested_save_format.upper()} recording, "
                "capturing as TS and converting to the requested format after recording completes"
            )

        try:
            if self.recording.rec_id in self.services.recording_manager.active_recorders:
                old_recorder = self.services.recording_manager.active_recorders[self.recording.rec_id]
                logger.warning(
                    f"Found existing recorder instance for {self.recording.rec_id}, id: {id(old_recorder)}, stopping it"
                )
                old_recorder.request_stop()

                await asyncio.sleep(1)

            self.services.recording_manager.active_recorders[self.recording.rec_id] = self
            logger.info(f"Saved recorder instance for {self.recording.rec_id}, id: {id(self)}")
        except Exception as e:
            logger.error(f"Failed to save recorder instance: {e}")

        output_dir = self.output_dir if sys.platform != "linux" else self.output_dir.replace(" ", "_")
        preferred = Path(output_dir) / filename.replace(" ", "_")
        preferred.parent.mkdir(parents=True, exist_ok=True)
        target = self.get_post_record_conversion_target(
            self.save_format,
            requested_save_format,
            self.user_config.get("convert_to_mp4"),
            self.uses_temporary_ts_capture,
        )
        formats = {self.save_format, target or self.save_format}

        async def reserve_output():
            stem = preferred
            if not self.strategy.hourly:
                stem = reservations.enter_context(reserve_output_stem(preferred, formats, self.segment_record))
            suffix = "_%03d." if self.segment_record else "."
            save_path = stem.as_posix() + suffix + self.save_format
            if self.strategy.limit:
                save_path = await self.strategy.begin(save_path, preferred, target)
            logger.info(f"Save Path: {save_path}")
            return save_path

        with ExitStack() as reservations:
            self.recording.recording_dir = str(preferred.parent)
            save_path = await reserve_output()
            if record_url:
                self._write_streamer_info(stream_info)

            if use_direct_download:
                logger.info("Use Direct Downloader to Download FLV Stream: {}", urlsplit(record_url).hostname)
                headers = {}
                header_params = self.get_headers_params(record_url, self.platform_key)
                if header_params:
                    key, value = header_params.split(":", 1)
                    headers[key] = value

                self.direct_downloader = DirectStreamDownloader(
                    record_url=record_url, save_path=save_path, headers=headers, proxy=self.proxy
                )

                capture = self.start_direct_download(
                    stream_info.anchor_name,
                    record_url,
                    save_path,
                    self.save_format,
                    self.user_config.get("custom_script_command"),
                )
            else:
                capture = self.start_ffmpeg(
                    stream_info, record_url, save_path, None if self.strategy.hourly else target,
                    self.user_config.get("custom_script_command"), reserve_output=reserve_output,
                )
            task = asyncio.create_task(capture)
            # The recording task can reserve more files after a source switch.
            reservations = reservations.pop_all()
            task.add_done_callback(lambda _: reservations.close())

    async def remove_active_recorder(self):
        try:
            if self.services.recording_manager.active_recorders.get(self.recording.rec_id) is self:
                del self.services.recording_manager.active_recorders[self.recording.rec_id]
                self.capture_finished.set()
                logger.info(f"Removed recorder from active_recorders: {self.recording.rec_id}")
                rec = self.recording
                if self.recheck_after_edit and rec.monitor_status and not rec.paused_today and not rec.manually_stopped:
                    rec.is_recording = False
                    rec.record_url = None
                    rec.status_info = RecordingStatus.MONITORING
                    self.services.run_coro(self.services.recording_manager.check_if_live(rec))
        except Exception as e:
            logger.error(f"Failed to remove recorder instance: {e}")

    async def recheck_live_status(self):
        if not self.should_stop:
            # not manually stopped
            recording_duration = time.time() - self.recording_start_time
            if recording_duration > self.min_valid_recording_duration:
                if self.services.recording_enabled and not self.is_douyin_or_tiktok:
                    self.services.run_coro(self.services.recording_manager.check_if_live(self.recording))
            else:
                self.recording.status_info = RecordingStatus.RECORDING_ERROR

    @staticmethod
    async def _capture_stream_tail(
        stream: asyncio.StreamReader | None,
        max_bytes: int = 64 * 1024,
    ) -> bytes:
        """Continuously drain a subprocess stream while retaining a bounded tail."""
        if stream is None or max_bytes <= 0:
            return b""

        tail = bytearray()
        while chunk := await stream.read(4096):
            tail.extend(chunk)
            if len(tail) > max_bytes:
                del tail[:-max_bytes]
        return bytes(tail)

    async def _capture_source(
        self, kind, record_url, save_file_path, conversion_target_format, delete_original_after_conversion, sources
    ):
        ffmpeg_builder = ffmpeg_builders.create_builder(
            self.save_format,
            record_url=record_url,
            proxy=self.proxy,
            segment_record=self.segment_record,
            segment_time=self.segment_time,
            full_path=save_file_path,
            headers=self.get_headers_params(record_url, self.platform_key),
            platform_key=self.platform_key,
            video_bitrate=self.video_bitrate,
            is_hls=kind == "hls",
        )
        ffmpeg_command = ffmpeg_builder.build_command()
        duration = ["-t", str(self.strategy.limit)] if self.strategy.limit else []
        ffmpeg_command[-1:-1] = [*duration, "-progress", "pipe:1"]
        if self.segment_record:
            prefix, extension = save_file_path.rsplit("_%03d.", 1)
            ffmpeg_command[-1] = prefix.replace("%", "%%") + "_%03d." + extension

        if kind == "hls" and self.save_format in {"mp4", "ts", "flv", "mkv", "mov", "nut"}:
            # Packet timing before audio padding or video transcoding, without a second download or decode.
            ffmpeg_command.extend([
                "-map", "0:v:0?", "-c", "copy", *duration, "-flush_packets", "1", "-f", "framecrc", "pipe:1",
            ])

        progress = CaptureProgress()
        next_source = None
        forced_switch = False
        process = stderr_task = progress_task = None
        stalled_recording = False
        try:
            ffmpeg_command[0] = ffmpeg_executable()
            process = await asyncio.create_subprocess_exec(
                *ffmpeg_command,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                startupinfo=self.subprocess_start_info,
            )
            stderr_task = asyncio.create_task(self._capture_stream_tail(process.stderr))
            progress_task = asyncio.create_task(progress.read(process.stdout))

            self.services.process_manager.add_process(process)
            self.recording.status_info = RecordingStatus.RECORDING
            self.recording.record_url = record_url
            self.recording.start_time = datetime.now()
            self.recording_start_time = time.time()
            last_output_marker = None
            last_output_at = self.recording_start_time

            while True:
                await self._drain_output_conversion_tasks()
                if self.segment_record and conversion_target_format:
                    self._queue_output_conversions(
                        save_file_path,
                        conversion_target_format,
                        delete_original_after_conversion,
                        include_latest_segment=False,
                    )

                current_output_marker = self._get_output_progress_marker(save_file_path)
                if current_output_marker and current_output_marker != last_output_marker:
                    if not self.output_started and current_output_marker[1] >= self.MIN_VALID_OUTPUT_BYTES:
                        self.output_started = True
                        self.log.add(self.recording, "started")
                    last_output_marker = current_output_marker
                    last_output_at = time.time()
                elif (
                    time.time() - self.recording_start_time > self.min_valid_recording_duration
                    and time.time() - last_output_at > self.STALL_TIMEOUT_SECONDS
                ):
                    logger.warning(
                        "Recording output stalled for {}s, stopping recorder: {}",
                        self.STALL_TIMEOUT_SECONDS, self.recording.rec_id,
                    )
                    self.auto_stop_requested = True
                    stalled_recording = True

                if (
                    sources is not None and progress.gap_seconds and self.output_started and self._can_retry_input()
                    and process.returncode is None
                    and (not self.strategy.limit or (progress.seconds or 0) + 2 < self.strategy.limit)
                ):
                    logger.warning(
                        "HLS 视频连续断帧：主播={}，节点={}，30 秒内 3 次间隔共 {:.1f} 秒，检查备用线路",
                        self.recording.streamer_name, urlsplit(record_url).hostname, progress.gap_seconds,
                    )
                    next_source = await anext(sources, None)
                    if not next_source:
                        logger.warning("没有其他可用线路，继续保留当前录制：{}", self.recording.streamer_name)
                        sources = None
                    if process.returncode is not None:
                        next_source = None
                        break

                if (
                    next_source
                    or self.should_stop
                    or self.auto_stop_requested
                    or self.recording.paused_today
                    or self.recording.force_stop
                    or not self.services.recording_enabled
                ):
                    logger.info(f"Preparing to End Recording: {self.recording.rec_id}")
                    if not next_source:
                        self.recording.is_recording = False
                    try:
                        if os.name == "nt":
                            if process.stdin:
                                process.stdin.write(b"q")
                                await process.stdin.drain()
                                if not self.recheck_after_edit and not next_source:
                                    await asyncio.sleep(5)
                        else:
                            import signal

                            process.send_signal(signal.SIGINT)
                            if not self.recheck_after_edit and not next_source:
                                await asyncio.sleep(5)

                        if process.stdin:
                            process.stdin.close()

                        await asyncio.wait_for(process.wait(), timeout=5.0 if next_source else 15.0)
                    except asyncio.TimeoutError:
                        logger.warning("FFmpeg did not exit gracefully, forcing termination: {}", self.recording.rec_id)
                        # A stalled playlist can keep the demuxer waiting even after FFmpeg accepts q.
                        forced_switch = next_source is not None
                        process.kill()
                        await process.wait()

                    if self.recording.force_stop:
                        next_source = None
                        self.recording.force_stop = False
                    break

                if process.returncode is not None:
                    break

                await asyncio.sleep(1)

            await process.wait()
            await progress_task
            if process.returncode not in (0, 255) and not forced_switch:
                next_source = None
            seconds = progress.seconds if progress.seconds is not None else last_output_at - self.recording_start_time
            if forced_switch and self.strategy.limit and self.save_format == "mp4":
                # Progress can include the last, still buffered fragment. Charge only saved media to the limit.
                saved = 0
                try:
                    for path in self._get_output_files(save_file_path):
                        if not self._can_retry_input():
                            break
                        _, _, info = await run_ffmpeg(self.services, [
                            "ffmpeg", "-hide_banner", "-protocol_whitelist", "file", "-i", path,
                            "-map", "0:v:0", "-c", "copy", "-t", "0", "-f", "null", "-",
                        ])
                        saved += media_duration(info)
                    if saved:
                        seconds = saved
                except OSError:
                    logger.warning("无法核实断帧录像时长，沿用录制进度：{}", self.recording.streamer_name)
            return process.returncode, await stderr_task, seconds, stalled_recording, next_source
        finally:
            if process is not None and process.returncode is None:
                try:
                    process.kill()
                    await process.wait()
                except ProcessLookupError:
                    pass
            if stderr_task is not None:
                await asyncio.gather(stderr_task, return_exceptions=True)
            if progress_task is not None:
                await asyncio.gather(progress_task, return_exceptions=True)
            if process is not None:
                with suppress(ValueError):
                    self.services.process_manager.ffmpeg_processes.remove(process)

    async def start_ffmpeg(
        self,
        stream_info: StreamData,
        record_url: str,
        save_file_path: str,
        conversion_target_format: str | None,
        script_command: str | None = None,
        *,
        reserve_output,
    ) -> bool:
        record_name = stream_info.anchor_name
        save_type = self.save_format
        logger.info(f"Starting ffmpeg recording - recorder id: {id(self)}, rec_id: {self.recording.rec_id}")
        if self.should_stop or self.recording.paused_today:
            self.log.add(self.recording, "paused", self.stop_reason)
            self.recording.is_recording = False
            self.recording.force_stop = False
            await self.remove_active_recorder()
            return False
        self.auto_stop_requested = False
        runtime_task = asyncio.current_task()
        self.services.recording_manager.register_runtime_task(runtime_task)
        try:
            delete_original_after_conversion = self.should_delete_original_after_conversion(
                self.user_config.get("delete_original", False),
                self.uses_temporary_ts_capture,
            )

            attempt = 0
            previous_seconds = 0
            sources = self._recording_sources(stream_info, record_url)
            source = await anext(sources)
            while source:
                kind, url = source
                attempt += 1
                host = urlsplit(url).hostname
                logger.info("录制输入：主播={}，尝试={}，格式={}，节点={}", record_name, attempt, kind, host)
                logger.log("STREAM", "Recording source: {} {} {}", self.recording.rec_id, kind, host)
                try:
                    return_code, stderr, seconds, stalled_recording, next_source = await self._capture_source(
                        kind, url, save_file_path, conversion_target_format, delete_original_after_conversion, sources
                    )
                except FileNotFoundError:
                    logger.error("FFmpeg executable not found")
                    self.log.add(self.recording, "error", "ffmpeg_missing")
                    self._handle_recording_error(record_name, self._["no_ffmpeg_tip"], duration=4000)
                    return False
                if (
                    next_source and self._can_retry_input()
                    and (not self.strategy.limit or seconds + 1 <= self.strategy.limit)
                ):
                    logger.warning(
                        "已保留断帧录像，换线续录：主播={}，原文件={}，新线路={} {}",
                        record_name, save_file_path, next_source[0], urlsplit(next_source[1]).hostname,
                    )
                    if conversion_target_format:
                        self._queue_output_conversions(
                            save_file_path, conversion_target_format, delete_original_after_conversion
                        )
                    self.recording.cumulative_duration += timedelta(seconds=seconds)
                    self.recording.last_duration = self.recording.cumulative_duration
                    self.recording.start_time = None
                    self.recording_start_time = 0
                    previous_seconds += seconds
                    if self.strategy.limit:
                        await self.strategy.finish(seconds, switching_source=True)
                    save_file_path = await reserve_output()
                    self.output_started = False
                    seconds = 0
                    if not self._can_retry_input():
                        break
                    source = next_source
                    continue
                if return_code in (0, 255) or self.should_stop:
                    break
                logger.warning(
                    "FFmpeg 录制异常：主播={}，尝试={}，格式={}，节点={}，退出码={}\n{}",
                    record_name, attempt, kind, host, return_code, ffmpeg_diagnostics(stderr),
                )
                if (
                    not self._can_retry_input() or self.output_started or self._get_output_files(save_file_path)
                    or not re.search(
                        rb"error opening input|failed to open (?:input|segment)|error when loading first segment|"
                        rb"HTTP error [45]\d\d|server returned [45]\d\d|connection (?:refused|timed out|reset)|"
                        rb"failed to resolve hostname|TLS handshake failed|certificate verification failed",
                        stderr, re.IGNORECASE,
                    )
                ):
                    break
                source = await anext(sources, None)
                if source and self.strategy.limit:
                    self.strategy.state["current"]["started"] = time.time()
                    if not await self.services.recording_manager.persist_recordings():
                        raise OSError("Cannot save recording progress")
                    if not self._can_retry_input():
                        break

            self.recording.is_recording = False
            self.capture_failed = return_code not in (0, 255) and not self.should_stop
            valid_output = self._cleanup_invalid_output_files(save_file_path)
            # The last segment was excluded while FFmpeg held it open, even if the stream later failed.
            check_ts = conversion_target_format == "mp4" and (
                self.segment_record or (self.capture_failed and self.save_format == "ts")
            )
            if valid_output and check_ts:
                logger.info(
                    "录制结束，检查剩余 TS：主播={}，退出码={}，文件={}",
                    self.recording.streamer_name, return_code, save_file_path,
                )
                self._queue_output_conversions(
                    save_file_path, conversion_target_format, delete_original_after_conversion
                )
            if self.strategy.limit:
                seconds = await self.strategy.finish(seconds if valid_output else 0)
            failure = None
            if self.capture_failed:
                reason, detail = failure_reason(stderr.decode(errors="replace"), "ffmpeg_exit")
                failure = reason, detail or (str(return_code) if reason == "ffmpeg_exit" else "")
            self._log_capture_end(
                seconds, valid_output, stalled_recording, failure, previous_seconds=previous_seconds
            )
            await self.remove_active_recorder()

            if self.recording.account_check_blocked:
                self.services.broadcast_card_update(self.recording)
                self.services.broadcast_pubsub("update", self.recording)
                return False
            if self.capture_failed:
                logger.error("FFmpeg 录制失败：主播={}，共尝试 {} 次，退出码={}", record_name, attempt, return_code)
                self._handle_recording_error(record_name, self._["record_stream_error"])

            if not self.capture_failed:
                if not self.strategy.limit and not self.recording.is_recording:
                    await self._handle_recording_finished(
                        record_name, stalled=stalled_recording, valid_output=valid_output
                    )

                if not self.services.recording_enabled:
                    self.recording.status_info = RecordingStatus.NOT_RECORDING_SPACE
                    self.services.run_coro(self.stop_recording_notify())

                if not self.recording.manually_stopped and not self.strategy.limit:
                    await self.recheck_live_status()

                if self.strategy.hourly:
                    return True
                if not valid_output:
                    logger.warning(f"Discarded invalid recording output: {save_file_path}")
                    return True

                script_save_file_path = save_file_path
                script_save_type = save_type

                if conversion_target_format:
                    if not check_ts:
                        self._queue_output_conversions(
                            save_file_path, conversion_target_format, delete_original_after_conversion
                        )
                    converted_outputs = await self._drain_output_conversion_tasks(wait_for_all=True)

                    if converted_outputs:
                        script_save_file_path = self.get_converted_output_path(
                            save_file_path,
                            conversion_target_format,
                        )
                        script_save_type = conversion_target_format

                if self.user_config.get("execute_custom_script") and script_command:
                    self.custom_script_execute(
                        script_command,
                        record_name,
                        script_save_file_path,
                        script_save_type,
                        self.segment_record,
                        script_save_type == "mp4",
                    )

        except Exception as e:
            self.log.add(self.recording, "error", *failure_reason(e, "capture_failed"))
            logger.error(
                "FFmpeg recording failed: rec_id={}, error={}, detail={}",
                self.recording.rec_id, type(e).__name__, self.services.recording_manager._error_detail(e),
            )
            self._handle_recording_error(record_name, self._["record_stream_error"], duration=4000)
            return False
        finally:
            if self.segment_conversion_tasks:
                await self._drain_output_conversion_tasks(wait_for_all=True)
            if conversion_target_format == "mp4" and not self.strategy.hourly:
                for source in self.failed_segments:
                    if Path(source).suffix.lower() == ".ts":
                        self.services.recording_manager.schedule_recovery(
                            [Path(source).absolute()], keep_original=not delete_original_after_conversion
                        )
            self.services.recording_manager.unregister_runtime_task(runtime_task)
            await self.remove_active_recorder()
            if not self.recording.is_recording:
                self.recording.record_url = None
            self.auto_stop_requested = False

        return True

    async def converts_mp4(self, converts_file_path: str, is_original_delete: bool = True) -> None:
        """Asynchronous transcoding method, can be added to the background service to continue execution"""
        await self.convert_recording_output(converts_file_path, "mp4", is_original_delete)

    def converts_mp4_sync(self, converts_file_path: str, is_original_delete: bool = True) -> None:
        """Synchronous version of the transcoding method, used for background service"""
        self.convert_recording_output_sync(converts_file_path, "mp4", is_original_delete)

    async def convert_recording_output(
        self, source_file_path: str, target_format: str, is_original_delete: bool = True
    ) -> str | None:
        """Convert a temporary recording output into the requested target format."""
        if not self.services.recording_enabled:
            logger.info(f"Application is closing, adding conversion task to background service: {source_file_path}")
            BackgroundService.get_instance().add_task(
                self.convert_recording_output_sync, source_file_path, target_format, is_original_delete
            )
            return self.get_converted_output_path(source_file_path, target_format)

        return await self._do_convert_recording_output(source_file_path, target_format, is_original_delete)

    def convert_recording_output_sync(
        self, source_file_path: str, target_format: str, is_original_delete: bool = True
    ) -> str | None:
        """Synchronous version of the conversion method, used for background service."""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            return loop.run_until_complete(
                self._do_convert_recording_output(source_file_path, target_format, is_original_delete)
            )
        finally:
            loop.close()

    @staticmethod
    def _build_conversion_command(source_file_path: str, target_format: str, save_path: str) -> list[str]:
        base_command = [
            "ffmpeg",
            "-n",
            "-i",
            source_file_path,
            "-map",
            "0",
        ]
        format_options = {
            "mp4": [
                "-c:v",
                "copy",
                "-c:a",
                "copy",
                "-f",
                "mp4",
                "-movflags",
                "+faststart",
            ],
            "mov": [
                "-c:v",
                "copy",
                "-c:a",
                "aac",
                "-f",
                "mov",
                "-movflags",
                "+faststart",
            ],
            "mkv": [
                "-flags",
                "global_header",
                "-c:v",
                "copy",
                "-c:a",
                "copy",
                "-f",
                "matroska",
            ],
            "flv": [
                "-c:v",
                "copy",
                "-c:a",
                "copy",
                "-bsf:a",
                "aac_adtstoasc",
                "-f",
                "flv",
            ],
            "nut": [
                "-c:v",
                "copy",
                "-c:a",
                "copy",
                "-f",
                "nut",
                "-muxdelay",
                "0",
                "-muxpreload",
                "0",
            ],
        }
        conversion_options = format_options.get(target_format.lower())
        if not conversion_options:
            raise ValueError(f"Unsupported conversion target format: {target_format}")

        return base_command + conversion_options + [save_path]

    async def _do_convert_recording_output(
        self, source_file_path: str, target_format: str, is_original_delete: bool = True
    ) -> str | None:
        """Actual execution method for converting recordings into the final target format."""
        source = Path(source_file_path)
        save_path = self.get_converted_output_path(source_file_path, target_format)
        dest = Path(save_path)
        try:
            before = source.stat()
            if not before.st_size:
                raise OSError("原片为空")
            if dest.exists():
                raise FileExistsError(f"目标文件已存在：{dest}")
            if source.suffix.lower() == ".ts" and target_format == "mp4":
                async with interval_workspace(dest.parent) as work:
                    clip = await inspect_clip(self.services, source)
                    (output,), timings = await merge_parts(self.services, [source], work, "mp4")
                    await verify_conversion(self.services, [clip], output, timings=timings)
                    if not output.stat().st_size or dest.exists():
                        raise OSError(f"转换结果为空或目标文件已存在：{dest}")
                    await retry_file_operation(output.rename, dest)
            else:
                command = self._build_conversion_command(source_file_path, target_format, save_path)
                await run_ffmpeg(self.services, command)
            logger.info("录制文件转换完成：{} -> {}", source, dest)
        except (OSError, ValueError) as exc:
            logger.error("录制文件转换失败，保留原片 {}：{}", source, exc)
            return None

        try:
            current = source.stat()
            if (
                not os.path.samestat(before, current) or before.st_size != current.st_size
                or before.st_mtime_ns != current.st_mtime_ns
            ):
                logger.warning("转换期间原片已变化，保留原片 {}", source)
            elif is_original_delete:
                await retry_file_operation(source.unlink)
            else:
                originals = dest.parent / "original"
                originals.mkdir(exist_ok=True)
                await retry_file_operation(shutil.move, source, originals)
        except OSError as exc:
            logger.warning("转换完成后处理原片失败 {}：{}", source, exc)
        return save_path

    def custom_script_execute(
        self,
        script_command: str,
        record_name: str,
        save_file_path: str,
        save_type: str,
        split_video_by_time: bool,
        converts_to_mp4: bool,
    ):
        from ..runtime.process_manager import BackgroundService

        if "python" in script_command:
            params = [
                f'--record_name "{record_name}"',
                f'--save_file_path "{save_file_path}"',
                f"--save_type {save_type}",
                f"--split_video_by_time {split_video_by_time}",
                f"--converts_to_mp4 {converts_to_mp4}",
            ]
        else:
            params = [
                f'"{record_name.split(" ", maxsplit=1)[-1]}"',
                f'"{save_file_path}"',
                save_type,
                f"split_video_by_time: {split_video_by_time}",
                f"converts_to_mp4: {converts_to_mp4}",
            ]
        script_command = script_command.strip() + " " + " ".join(params)

        if not self.services.recording_enabled:
            logger.info("Application is closing, adding script execution task to background service")
            BackgroundService.get_instance().add_task(self.run_script_sync, script_command)
        else:
            task = asyncio.create_task(self.run_script_async(script_command))
            self.services.recording_manager.register_runtime_task(task)

        logger.success("Script command execution initiated!")

    def run_script_sync(self, command: str) -> None:
        """Synchronous version of the script execution method, used for background service"""
        loop = asyncio.new_event_loop()
        asyncio.set_event_loop(loop)
        try:
            loop.run_until_complete(self.run_script_async(command))
        finally:
            loop.close()

    async def run_script_async(self, command: str) -> None:
        try:
            process = await asyncio.create_subprocess_exec(
                *command.split(),
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                startupinfo=self.subprocess_start_info,
                text=False,
            )

            stdout, stderr = await process.communicate()

            if stdout:
                logger.info(stdout.splitlines()[0].decode())
            if stderr:
                logger.error(stderr.splitlines()[0].decode())

            if process.returncode != 0:
                logger.info(f"Custom Script process exited with return code {process.returncode}")

        except PermissionError:
            logger.error(
                "Script has no execution permission!, If it is a Linux environment, "
                "please first execute: chmod+x your_script.sh to grant script executable permission"
            )
        except OSError:
            logger.error("Please add `#!/bin/bash` at the beginning of your bash script file.")
        except Exception as e:
            logger.error(f"An error occurred: {e}")

    @staticmethod
    def get_headers_params(live_url, platform_key):
        live_domain = "/".join(live_url.split("/")[0:3])
        record_headers = {
            "pandalive": "origin:https://www.pandalive.co.kr",
            "winktv": "origin:https://www.winktv.co.kr",
            "popkontv": "origin:https://www.popkontv.com",
            "flextv": "origin:https://www.flextv.co.kr",
            "qiandurebo": "referer:https://qiandurebo.com",
            "17live": "referer:https://17.live/en/live/6302408",
            "lang": "referer:https://www.lang.live",
            "shopee": "origin:" + live_domain,
            "blued": "referer:https://app.blued.cn",
            "xindongrebo": "referer:https://xcqrkj.com",
        }
        return record_headers.get(platform_key)

    async def start_direct_download(
        self,
        record_name: str,
        record_url: str,
        save_file_path: str,
        save_type: str,
        script_command: str | None = None,
    ) -> bool:
        """
        Use the direct downloader to download the live stream
        """

        logger.info(f"Starting direct download - recorder id: {id(self)}, rec_id: {self.recording.rec_id}")
        if self.should_stop or self.recording.paused_today:
            self.log.add(self.recording, "paused", self.stop_reason)
            self.recording.is_recording = False
            self.recording.force_stop = False
            await self.remove_active_recorder()
            return False
        self.auto_stop_requested = False
        runtime_task = asyncio.current_task()
        self.services.recording_manager.register_runtime_task(runtime_task)

        try:
            await self.direct_downloader.start_download()
            stalled_recording = False
            valid_output = True

            self.recording.status_info = RecordingStatus.RECORDING
            self.recording.record_url = record_url
            logger.info("Direct Downloading: {}", self.recording.rec_id)
            logger.log("STREAM", "Direct Download Stream host: {}", urlsplit(record_url).hostname)
            self.recording_start_time = time.time()
            last_output_size = 0
            last_output_at = self.recording_start_time

            while True:
                current_output_size = self._get_output_size(save_file_path)
                if current_output_size > last_output_size:
                    if not self.output_started and current_output_size >= self.MIN_VALID_OUTPUT_BYTES:
                        self.output_started = True
                        self.log.add(self.recording, "started")
                    last_output_size = current_output_size
                    last_output_at = time.time()
                elif (
                    time.time() - self.recording_start_time > self.min_valid_recording_duration
                    and time.time() - last_output_at > self.STALL_TIMEOUT_SECONDS
                ):
                    logger.warning("Direct download stalled: rec_id={}", self.recording.rec_id)
                    self.auto_stop_requested = True
                    stalled_recording = True

                if (
                    self.should_stop
                    or self.auto_stop_requested
                    or self.recording.paused_today
                    or self.recording.force_stop
                    or not self.services.recording_enabled
                    or (self.strategy.limit and time.time() - self.recording_start_time >= self.strategy.limit)
                ):
                    logger.info("Prepare to end direct download: {}", self.recording.rec_id)
                    self.recording.is_recording = False
                    await self.direct_downloader.stop_download()
                    self.recording.force_stop = False
                    break

                await asyncio.sleep(1)

                if self.direct_downloader.download_task and self.direct_downloader.download_task.done():
                    break

            self.recording.is_recording = False
            valid_output = self.direct_downloader.created_output and self._cleanup_invalid_output_files(save_file_path)
            seconds = self.direct_downloader.last_chunk_time - self.direct_downloader.start_time
            if self.strategy.limit:
                seconds = await self.strategy.finish(seconds if valid_output else 0)
            failure = self.direct_downloader.failure
            self._log_capture_end(
                seconds, valid_output, stalled_recording, failure_reason(failure, "capture_failed") if failure else None
            )
            await self.remove_active_recorder()

            if not self.strategy.limit:
                await self._handle_recording_finished(
                    record_name,
                    stalled=stalled_recording,
                    valid_output=valid_output,
                    stop_msg=f"Direct Downloading Stopped: {record_name}",
                    complete_msg=f"Direct Downloading Completed: {record_name}",
                )

            if not self.services.recording_enabled:
                self.recording.status_info = RecordingStatus.NOT_RECORDING_SPACE
                self.services.run_coro(self.stop_recording_notify())

            if self.strategy.hourly:
                return True
            if not self.strategy.limit:
                await self.recheck_live_status()

            if not valid_output:
                logger.warning(f"Discarded invalid direct download output: {save_file_path}")
                return True

            if self.user_config.get("execute_custom_script") and script_command:
                self.custom_script_execute(script_command, record_name, save_file_path, save_type, False, False)

            return True

        except Exception as e:
            self.log.add(self.recording, "error", *failure_reason(e, "capture_failed"))
            logger.error("Direct download failed: rec_id={}, error={}", self.recording.rec_id, type(e).__name__)
            self._handle_recording_error(record_name, self._["record_stream_error"])
            return False
        finally:
            self.services.recording_manager.unregister_runtime_task(runtime_task)
            await self.remove_active_recorder()
            if not self.recording.is_recording:
                self.recording.record_url = None
            self.auto_stop_requested = False

    async def stop_recording_notify(self):
        if desktop_notify.should_push_notification(self.app):
            tray_icon_path = self.services.tray_manager.icon_path if self.services.tray_manager is not None else ""
            desktop_notify.send_notification(
                title=self._["notify"],
                message=self.recording.streamer_name + " | " + self._["live_recording_stopped_message"],
                app_icon=tray_icon_path,
            )

    async def end_message_push(self):
        msg_manager = message_pusher.MessagePusher(self.settings)
        user_config = self.settings.user_config

        if (
            self.services.recording_enabled
            and msg_manager.should_push_message(
                self.settings, self.recording, check_manually_stopped=True, message_type="end"
            )
            and not self.recording.notified_live_end
        ):
            self.recording.notified_live_end = True
            push_content = self._["push_content_end"]
            end_push_message_text = user_config.get("custom_stream_end_content")
            if end_push_message_text:
                push_content = end_push_message_text

            push_at = datetime.today().strftime("%Y-%m-%d %H:%M:%S")
            push_content = (
                push_content.replace("[room_name]", self.recording.streamer_name)
                .replace("[time]", push_at)
                .replace("[title]", self.recording.live_title or "None")
            )
            msg_title = user_config.get("custom_notification_title").strip()
            msg_title = msg_title or self._["status_notify"]

            self.services.run_coro(msg_manager.push_messages(msg_title, push_content))

    def request_stop(self, reason="edited"):
        self.stop_reason = reason
        logger.info("Stop requested for recorder: {}", self.recording.rec_id)
        logger.info(f"Recorder instance details - id: {id(self)}, recording: {self.recording.title}")

        if self.recheck_after_edit and not self.should_stop and not self.strategy.limit and self.recording_start_time:
            self.recording.cumulative_duration += timedelta(seconds=time.time() - self.recording_start_time)
            self.recording.last_duration = self.recording.cumulative_duration
            self.recording.start_time = None
        old_value = self.should_stop
        self.should_stop = True
        if refresh := self._refresh_task:
            refresh.get_loop().call_soon_threadsafe(refresh.cancel)

        logger.info(f"Set should_stop from {old_value} to {self.should_stop} for recorder: {self.recording.rec_id}")
