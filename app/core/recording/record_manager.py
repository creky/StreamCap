import asyncio
import re
import time
from collections import defaultdict
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from ...messages import desktop_notify, message_pusher
from ...models.recording.recording_model import Recording
from ...models.recording.recording_status_model import RecordingStatus
from ...scripts.ffmpeg_install import check_ffmpeg_installed
from ...utils import utils
from ...utils.logger import logger
from ..config.config_manager import DEFAULT_DETECTION_CONCURRENCY, detection_concurrency
from ..platforms.detection_slots import DetectionSlots
from ..platforms.douyin import DouyinLiveStream
from ..platforms.kuaishou import KuaishouLoginError, KuaishouPageError, KuaishouRateLimitError, KuaishouTimeoutError
from ..platforms.platform_handlers import get_platform_info
from ..platforms.stream_cdp import StreamBrowser
from ..runtime.process_manager import BackgroundService
from .interval_recovery import recover_recordings, retry_recordings
from .kuaishou_monitor import KuaishouMonitor
from .platform_directories import platform_directories, rotate_platform_directories
from .recording_log import RecordingLog, failure_reason
from .stream_manager import LiveStreamRecorder


class GlobalRecordingState:
    recordings = []


class RecordingManager:
    def __init__(self, services):
        self.services = services
        self.log = RecordingLog()
        self.started_at_ns = time.time_ns()
        self.recovery_task = None
        self.recovery_lock = asyncio.Lock()
        self._recordings_save_lock = asyncio.Lock()
        self.settings = services.settings_config
        self.loop_time_seconds = None
        self.services.language_manager.add_observer(self)
        self.load_recordings()
        self._ = {}
        self.load()
        self.initialize_dynamic_state()
        self.refresh_recording_duplicates()
        self.max_concurrent = (
            detection_concurrency(self.settings.get_config_value("platform_max_concurrent_requests"))
            or DEFAULT_DETECTION_CONCURRENCY
        )
        self.platform_slots = defaultdict(lambda: DetectionSlots(self.max_concurrent))
        self.kuaishou_monitor = KuaishouMonitor(self, self.max_concurrent)
        self.stream_browser = StreamBrowser(self.max_concurrent)
        self.identity_semaphore = asyncio.Semaphore(1)
        self.identity_requests = {}
        self.identity_retry_after = {}
        self.active_checks: dict[str, asyncio.Task] = {}
        self.active_recorders = {}
        self.strategy_checks = {}
        self.active_runtime_tasks = set()
        self._deferred_checks: set[str] | None = None

    @property
    def app(self):
        bridges = self.services.snapshot_bridges()
        return bridges[0] if bridges else None

    @property
    def recordings(self):
        return GlobalRecordingState.recordings

    @recordings.setter
    def recordings(self, value):
        raise AttributeError("Please use add_recording/update_recording methods to modify data")

    def load(self):
        language = self.services.language_manager.language
        for key in ("recording_manager", "video_quality"):
            self._.update(language.get(key, {}))

    def load_recordings(self):
        """Load recordings from a JSON file into objects."""
        recordings_data = self.services.config_manager.load_recordings_config()
        if not GlobalRecordingState.recordings:
            GlobalRecordingState.recordings = [Recording.from_dict(rec) for rec in recordings_data]
        logger.info(f"Live Recordings: Loaded {len(self.recordings)} items")

    async def set_detection_concurrency(self, limit: int):
        loop = self.services.backend_loop
        if loop is not None and loop is not asyncio.get_running_loop():
            return await asyncio.wrap_future(self.services.run_coro(self.set_detection_concurrency(limit)))
        if self.max_concurrent == limit:
            return
        self.max_concurrent = limit
        self.kuaishou_monitor.set_max_concurrent(limit)
        for slots in (*self.platform_slots.values(), self.stream_browser.slots):
            await slots.resize(limit)

    def initialize_dynamic_state(self):
        """Initialize dynamic state for all recordings."""
        loop_time_seconds = self.settings.user_config.get("loop_time_seconds")
        self.loop_time_seconds = int(loop_time_seconds or 300)
        for recording in self.recordings:
            recording.loop_time_seconds = self.loop_time_seconds
            recording.update_title(self._.get(recording.quality, recording.quality))
            recording.showed_checking_status = True

    async def add_recording(self, recording):
        return await self.add_recordings([recording])

    async def add_recordings(self, recordings: list[Recording]):
        if not await self.persist_recordings(additions=recordings):
            return False
        self.services.run_coro(self.resolve_recording_identities([rec.to_dict() for rec in recordings]))
        return True

    def schedule_recovery(self, paths, *, author=None, keep_original=False, attempt=0, preferred_name=None):
        delays = (60, 300)
        if attempt >= len(delays) or not self.services.recording_enabled:
            return
        scheduled = time.time_ns()

        def start():
            if not self.services.recording_enabled or self._deferred_checks is not None:
                return
            task = asyncio.create_task(
                retry_recordings(self, paths, author, keep_original, attempt + 1, scheduled, preferred_name)
            )
            self.register_runtime_task(task)

        # A sleeping retry must not block shutdown or platform directory rotation.
        asyncio.get_running_loop().call_later(delays[attempt], start)

    def register_runtime_task(self, task: asyncio.Task | None):
        if task is None or task in self.active_runtime_tasks:
            return

        self.active_runtime_tasks.add(task)
        task.add_done_callback(self.active_runtime_tasks.discard)

    def unregister_runtime_task(self, task: asyncio.Task | None):
        if task is None:
            return

        self.active_runtime_tasks.discard(task)

    async def wait_for_runtime_tasks(self, timeout: float | None = None) -> bool:
        pending_tasks = [task for task in self.active_runtime_tasks if not task.done()]
        if not pending_tasks:
            return True

        done, pending = await asyncio.wait(pending_tasks, timeout=timeout)
        for task in done:
            self.active_runtime_tasks.discard(task)

        return not pending

    async def persist_recordings(self, *, additions=(), removals=(), edit=None):
        """Commit a single list snapshot on the recording service's event loop."""
        async def save():
            async with self._recordings_save_lock:
                removed = set(removals)
                updated = [rec for rec in self.recordings if rec not in removed]
                updated.extend(additions)
                snapshot = [rec.to_dict() for rec in updated]
                if edit:
                    recording, changes = edit
                    if recording not in updated:
                        return False
                    snapshot[updated.index(recording)].update(changes)
                if await self.services.config_manager.save_recordings_config(snapshot) is False:
                    return False

                if edit:
                    recording.update(changes)
                for rec in removals:
                    self.cancel_strategy_check(rec)
                    self.kuaishou_monitor.cancel_next_check(rec)
                    rec.monitor_status = False
                    self.stop_recording(rec, reason="removed")
                self.recordings[:] = updated
                self.refresh_recording_duplicates()
                if removals:
                    self.services.broadcast_card_remove(removals)
                    self.services.broadcast_pubsub("delete", removals)
                return True

        loop = self.services.backend_loop
        if loop is not None and loop is not asyncio.get_running_loop():
            return await asyncio.shield(asyncio.wrap_future(asyncio.run_coroutine_threadsafe(save(), loop)))
        return await asyncio.shield(save())

    async def _resolve_platform_identity(self, url: str, platform_key: str, streamer_name: str) -> dict:
        if platform_key == "kuaishou":
            path = urlsplit(url).path.strip("/").split("/")
            return {"platform_user_id": path[1]} if len(path) == 2 and path[0] == "u" else {}
        if platform_key != "douyin":
            return {}

        loop = asyncio.get_running_loop()
        pending = self.identity_requests.get(url)
        if pending is not None:
            return await asyncio.shield(pending)
        if loop.time() < self.identity_retry_after.get(url, 0):
            logger.debug(
                "Douyin unique_id lookup deferred: retry_in_seconds={}",
                int(self.identity_retry_after[url] - loop.time()),
            )
            return {}
        pending = loop.create_future()
        self.identity_requests[url] = pending
        identity = {}
        proxy = None
        log_url = urlsplit(url)._replace(query="", fragment="").geturl()
        try:
            if self.settings.user_config.get("enable_proxy"):
                proxy = self.services.proxy_manager.get_status_check_proxy()
            live_stream = DouyinLiveStream(proxy_addr=proxy, cookies=self.settings.cookies_config.get(platform_key))
            async with self.identity_semaphore, asyncio.timeout(90):
                user_id, sec_uid = await live_stream.get_user_identity(url)
                if user_id:
                    identity["platform_user_id"] = str(user_id)
                if sec_uid:
                    identity["douyin_sec_uid"] = sec_uid
                if identity:
                    return identity
                logger.warning(
                    "Unable to resolve {} user ID: url={!r}, username={!r}, reason=empty unique_id",
                    platform_key,
                    log_url,
                    streamer_name,
                )
                return identity
        except Exception as exc:
            logger.warning(
                "Unable to resolve {} user ID: url={!r}, username={!r}, error={}, detail={}",
                platform_key,
                log_url,
                streamer_name,
                type(exc).__name__,
                self._error_detail(exc),
            )
            return identity
        finally:
            if identity.get("platform_user_id"):
                self.identity_retry_after.pop(url, None)
            else:
                self.identity_retry_after[url] = loop.time() + 1800
                logger.log(
                    "INFO" if identity.get("douyin_sec_uid") else "WARNING",
                    "Douyin unique_id unavailable: url={}, retry_after_seconds=1800, sec_uid_present={}",
                    log_url,
                    bool(identity.get("douyin_sec_uid")),
                )
            self.identity_requests.pop(url, None)
            pending.set_result(identity)

    def _error_detail(self, exc: Exception) -> str:
        detail = str(exc)
        for cookie in self.settings.cookies_config.values():
            if cookie:
                detail = detail.replace(cookie, "<redacted>")
        detail = re.sub(r"https?://[^\s<>\"']+", "<url>", detail)
        detail = re.sub(
            r"(?i)\b(cookie|authorization|[\w-]*token|[\w-]*secret|password|signature|api[_-]?key)\b[\"']?\s*[:=].*",
            r"\1=<redacted>",
            detail,
        )
        return " ".join(detail.split())[:500]

    async def resolve_recording_identities(self, recordings_info: list[dict]):
        backend_loop = self.services.backend_loop
        if backend_loop is not None and backend_loop is not asyncio.get_running_loop():
            return await asyncio.wrap_future(self.services.run_coro(self.resolve_recording_identities(recordings_info)))
        urls = {info["url"] for info in recordings_info}
        existing = [rec for rec in self.recordings if rec.url in urls]
        known_ids = defaultdict(dict)
        for rec in existing:
            if rec.platform_user_id:
                known_ids[rec.url]["platform_user_id"] = rec.platform_user_id
            if rec.douyin_sec_uid:
                known_ids[rec.url]["douyin_sec_uid"] = rec.douyin_sec_uid
        pending = {
            rec.url: (get_platform_info(rec.url)[1], rec.streamer_name)
            for rec in existing
            if not rec.account_check_blocked and not known_ids.get(rec.url, {}).get("platform_user_id")
            and get_platform_info(rec.url)[1] in {"douyin", "kuaishou"}
        }
        resolved = await asyncio.gather(
            *(self._resolve_platform_identity(url, platform, name) for url, (platform, name) in pending.items())
        )
        for url, identity in zip(pending, resolved):
            known_ids[url].update(identity)
        changed = False
        for rec in self.recordings:
            if rec.url in known_ids and rec.fill_missing_identity(known_ids[rec.url]):
                changed = True
        if changed:
            await self.persist_recordings()

    def refresh_recording_duplicates(self):
        by_url = defaultdict(list)
        by_user = defaultdict(list)
        by_douyin_sec_uid = defaultdict(list)
        for recording in self.recordings:
            by_url[recording.url].append(recording)
            platform_key = get_platform_info(recording.url)[1]
            if platform_key in {"douyin", "kuaishou"} and recording.platform_user_id:
                by_user[(platform_key, recording.platform_user_id)].append(recording)
            if platform_key == "douyin" and recording.douyin_sec_uid:
                by_douyin_sec_uid[recording.douyin_sec_uid].append(recording)

        for recording in self.recordings:
            platform_key = get_platform_info(recording.url)[1]
            candidates = by_url[recording.url] + by_user.get((platform_key, recording.platform_user_id), [])
            if platform_key == "douyin":
                candidates.extend(by_douyin_sec_uid.get(recording.douyin_sec_uid, ()))
            duplicates = {
                candidate.rec_id: candidate.streamer_name or candidate.url
                for candidate in candidates
                if candidate.rec_id != recording.rec_id
            }
            names = list(duplicates.values())
            if names != recording.duplicate_names:
                recording.duplicate_names = names
                self.services.broadcast_card_update(recording)

    def link_locked(self, recording: Recording):
        return recording.is_recording or recording.stopping_in_progress or recording.rec_id in self.active_recorders

    async def update_recording_card(self, recording: Recording, changes: dict):
        backend_loop = self.services.backend_loop
        if backend_loop is not None and backend_loop is not asyncio.get_running_loop():
            return await asyncio.wrap_future(self.services.run_coro(self.update_recording_card(recording, changes)))

        async with recording.settings_lock:
            if "url" in changes:
                if self.link_locked(recording):
                    return "recording_link_locked"
                platform, key = get_platform_info(changes.get("live_url") or changes["url"])
                changes.update(
                    platform=platform, platform_key=key, account_status=None, account_banned_date=None,
                    platform_user_id=None, douyin_sec_uid=None,
                )
                if not recording.custom_dir:
                    changes.setdefault("recording_dir", None)

            slots = await self.get_scheduled_time_range(
                changes.get("scheduled_start_time", recording.scheduled_start_time),
                changes.get("monitor_hours", recording.monitor_hours),
            )
            scheduled = changes.get("scheduled_recording", recording.scheduled_recording)
            if scheduled and not slots:
                return "time_out_of_range"
            if changes.get("segment_record", recording.segment_record):
                seconds = str(changes.get("segment_time", recording.segment_time) or "").strip()
                if not seconds.isdecimal() or int(seconds) < 1:
                    return "input_segment_time"

            if not await self.persist_recordings(edit=(recording, changes)):
                return "add_recording_save_failed"

            if "url" in changes:
                self.log.reset(recording)
                recording.detection_time = None
                recording.is_live = False
                recording.manually_stopped = False
                recording.live_title = recording.preview_url = None
                recording.cumulative_duration = recording.last_duration = timedelta()
                recording.showed_checking_status = False
            recording.scheduled_time_range = slots
            recording.update_title(self._[recording.quality])
            recorder = self.active_recorders.get(recording.rec_id)
            if recorder:
                capture_changed = changes.keys() & {
                    "quality", "video_bitrate", "record_format", "segment_record", "recording_dir",
                    "flv_use_direct_download",
                }
                if (
                    recording.only_notify_no_record or not self.in_schedule(recording) or capture_changed
                    or ("segment_time" in changes and recording.segment_record)
                    or recorder.strategy.mode != recorder.strategy.effective_mode()
                ):
                    recorder.recheck_after_edit = True
                    recorder.request_stop()
            else:
                # Discard the pending lookup before it can start a recorder with the old settings.
                check = self.active_checks.pop(recording.rec_id, None)
                if check:
                    check.cancel()
                    recording.is_checking = False
                self.cancel_strategy_check(recording)
                if recording.paused_today or recording.banned_today:
                    recording.status_info = RecordingStatus.NOT_RECORDING_TODAY
                elif not recording.monitor_status:
                    recording.status_info = RecordingStatus.STOPPED_MONITORING
                else:
                    self.services.run_coro(self.check_if_live(recording))

            if not recording.platform_user_id:
                self.services.run_coro(self.resolve_recording_identities([recording.to_dict()]))
            self.services.broadcast_card_update(recording)
            self.services.broadcast_pubsub("update", recording)
            return None

    @staticmethod
    async def _update_recording(
        recording: Recording, monitor_status: bool, display_title: str, status_info: str, selected: bool
    ):
        attrs_update = {
            "monitor_status": monitor_status,
            "display_title": display_title,
            "status_info": status_info,
            "selected": selected,
        }
        for attr, value in attrs_update.items():
            setattr(recording, attr, value)

    async def pause_recording_today(self, recording: Recording):
        backend_loop = self.services.backend_loop
        if backend_loop is not None and backend_loop is not asyncio.get_running_loop():
            return await asyncio.wrap_future(self.services.run_coro(self.pause_recording_today(recording)))
        recording.skip_recording_date = datetime.now().date().isoformat()
        self.cancel_strategy_check(recording)
        self.kuaishou_monitor.cancel_next_check(recording)
        self.stop_recording(recording, reason="today")
        recording.status_info = RecordingStatus.NOT_RECORDING_TODAY
        self.services.broadcast_card_update(recording)
        self.services.broadcast_pubsub("update", recording)
        await self.persist_recordings()

    async def start_monitor_recording(self, recording: Recording, auto_save: bool = True):
        """
        Start monitoring a single recording if it is not already being monitored.
        """
        backend_loop = self.services.backend_loop
        if backend_loop is not None and backend_loop is not asyncio.get_running_loop():
            return await asyncio.wrap_future(self.services.run_coro(self.start_monitor_recording(recording, auto_save)))
        if recording.account_check_blocked:
            return
        if not recording.monitor_status or recording.skip_recording_date:
            recording.skip_recording_date = None
            recording.detection_time = None
            recording.is_checking = True
            recording.is_live = False
            recording.showed_checking_status = False
            await self._update_recording(
                recording=recording,
                monitor_status=True,
                display_title=recording.title,
                status_info=RecordingStatus.STATUS_CHECKING,
                selected=False,
            )

            self.services.broadcast_card_update(recording)
            self.services.broadcast_pubsub("update", recording)

            self.services.run_coro(self.check_if_live(recording, restart_strategy=True))

            if auto_save:
                self.services.run_coro(self.persist_recordings())

    async def stop_monitor_recording(self, recording: Recording, auto_save: bool = True):
        """
        Stop monitoring a single recording if it is currently being monitored.
        """
        backend_loop = self.services.backend_loop
        if backend_loop is not None and backend_loop is not asyncio.get_running_loop():
            return await asyncio.wrap_future(self.services.run_coro(self.stop_monitor_recording(recording, auto_save)))
        recording.skip_recording_date = None
        if recording.monitor_status:
            self.cancel_strategy_check(recording)
            self.kuaishou_monitor.cancel_next_check(recording)
            self.stop_recording(recording, reason="monitor")
            await self._update_recording(
                recording=recording,
                monitor_status=False,
                display_title=f"[{self._['monitor_stopped']}] {recording.title}",
                status_info=RecordingStatus.STOPPED_MONITORING,
                selected=False,
            )
            recording.is_checking = False
            check = self.active_checks.pop(recording.rec_id, None)
            if check and recording.rec_id not in self.active_recorders:
                check.cancel()
            self.services.broadcast_card_update(recording)
            self.services.broadcast_pubsub("update", recording)
            if auto_save:
                self.services.run_coro(self.persist_recordings())

    async def start_monitor_recordings(self):
        """
        Start monitoring multiple recordings based on user selection or all recordings if none are selected.
        """
        selected_recordings = await self.get_selected_recordings()
        pre_start_monitor_recordings = selected_recordings or self.recordings
        cards_obj = self._get_visible_cards_obj()
        for recording in pre_start_monitor_recordings:
            if self._is_card_visible(cards_obj, recording):
                self.services.run_coro(self.start_monitor_recording(recording, auto_save=False))
        self.services.run_coro(self.persist_recordings())
        logger.info(f"Batch Start Monitor Recordings: {[i.rec_id for i in pre_start_monitor_recordings]}")

    async def stop_monitor_recordings(self, selected_recordings: list[Recording | None] | None = None):
        """
        Stop monitoring multiple recordings based on user selection or all recordings if none are selected.
        """
        if not selected_recordings:
            selected_recordings = await self.get_selected_recordings()
        pre_stop_monitor_recordings = selected_recordings or self.recordings
        cards_obj = self._get_visible_cards_obj()
        for recording in pre_stop_monitor_recordings:
            if recording is None:
                continue
            if self._is_card_visible(cards_obj, recording):
                self.services.run_coro(self.stop_monitor_recording(recording, auto_save=False))
        self.services.run_coro(self.persist_recordings())
        logger.info(f"Batch Stop Monitor Recordings:{[i.rec_id for i in pre_stop_monitor_recordings if i is not None]}")

    def _get_visible_cards_obj(self):
        app = self.app
        if app is None:
            return None
        return getattr(getattr(app, "record_card_manager", None), "cards_obj", None)

    @staticmethod
    def _is_card_visible(cards_obj, recording) -> bool:
        """When no UI session is available, treat all cards as "visible" so
        batch operations still affect the whole list."""
        if cards_obj is None:
            return True
        entry = cards_obj.get(recording.rec_id)
        if entry is None:
            return False
        card = entry.get("card")
        return getattr(card, "visible", True)

    async def get_selected_recordings(self):
        return [recording for recording in self.recordings if recording.selected]

    def find_recording_by_id(self, rec_id: str):
        """Find a recording by its ID (hash of dict representation)."""
        for rec in self.recordings:
            if rec.rec_id == rec_id:
                return rec
        return None

    def cancel_strategy_check(self, recording):
        handle = self.strategy_checks.pop(recording.rec_id, None)
        if handle:
            handle.cancel()

    def schedule_strategy_check(self, recording, due):
        self.cancel_strategy_check(recording)

        def resume():
            self.strategy_checks.pop(recording.rec_id, None)
            if (
                recording.monitor_status and not recording.paused_today and not recording.account_check_blocked
                and self.services.recording_enabled
            ):
                self.services.run_coro(self.check_if_live(recording))

        delay = max(0, due - time.time())
        self.strategy_checks[recording.rec_id] = asyncio.get_running_loop().call_later(delay, resume)

    async def check_all_live_status(self):
        """Check the live status of all recordings and update their display titles."""
        for recording in self.recordings:
            if recording.paused_today or recording.account_check_blocked:
                continue
            if recording.skip_recording_date or recording.account_banned_date:
                recording.skip_recording_date = None
                recording.account_banned_date = None
                recording.detection_time = None
                recording.status_info = (
                    RecordingStatus.MONITORING if recording.monitor_status else RecordingStatus.STOPPED_MONITORING
                )
                await self.persist_recordings()
                self.services.broadcast_card_update(recording)
            if recording.monitor_status and not recording.is_recording:
                if (
                    recording.rec_id in self.kuaishou_monitor.next_checks
                    or self.kuaishou_monitor.waiting_for_verification(recording)
                ):
                    continue
                is_exceeded = utils.is_time_interval_exceeded(recording.detection_time, recording.loop_time_seconds)
                if not recording.detection_time or is_exceeded:
                    self.services.run_coro(self.check_if_live(recording))

    _periodic_task: asyncio.Task | None = None

    @classmethod
    def is_periodic_task_running(cls):
        return cls._periodic_task is not None and not cls._periodic_task.done()

    async def setup_periodic_live_check(self, interval: int = 180):
        """Set up a periodic task to check live status."""

        loop = self.services.backend_loop
        if loop is not None and loop is not asyncio.get_running_loop():
            return await asyncio.wrap_future(self.services.run_coro(self.setup_periodic_live_check(interval)))

        async def periodic_check():
            logger.info("Starting periodic live check background task")
            while True:
                immediate_check_on_startup = self.services.settings_config.user_config.get(
                    "check_live_on_browser_refresh", True
                )
                if immediate_check_on_startup:
                    await asyncio.sleep(interval)
                await self.check_free_space()
                if self.services.recording_enabled:
                    await self.check_all_live_status()
                if not immediate_check_on_startup:
                    await asyncio.sleep(interval)

        if not RecordingManager.is_periodic_task_running():
            logger.info(f"Initializing periodic live check task with interval: {interval}s")
            RecordingManager._periodic_task = asyncio.create_task(periodic_check())
            await self.start_recovery()
        else:
            logger.info("Periodic live check task already running globally, skipping initialization")

    async def start_recovery(self):
        if await check_ffmpeg_installed() and self.recovery_task is None:
            self.recovery_task = asyncio.create_task(recover_recordings(self, self.started_at_ns))
            self.register_runtime_task(self.recovery_task)

    @staticmethod
    def in_schedule(recording: Recording) -> bool:
        return not recording.scheduled_recording or any(
            utils.is_current_time_within_range(slot) for slot in recording.scheduled_time_range or []
        )

    async def apply_account_status(self, recording: Recording, stream_info) -> bool:
        """Return whether an account restriction prevents using this lookup."""
        if recording.account_check_blocked:
            return True
        if not stream_info:
            return False
        extra = stream_info.extra or {}
        status = extra.get("account_status")
        name = (stream_info.anchor_name or "").strip()
        if not status and name in ("账号已注销", "账号已经注销", "用户已注销"):
            status = "user_deleted"
        if not status:
            room = extra.get("room_status")
            confirmed = name and (
                (not room and stream_info.is_live is True and stream_info.record_url)
                or (room in (None, "offline") and stream_info.is_live is False)
            )
            if recording.account_status and confirmed:
                recording.account_status = None
                recording.account_banned_date = None
                await self.persist_recordings()
            return False

        self.log.add(recording, "check_error", status)
        if status in ("user_deleted", "user_banned"):
            recording.account_status = status
            self.cancel_strategy_check(recording)
            if status == "user_deleted":
                recording.monitor_status = False
                recording.account_banned_date = None
            else:
                recording.account_banned_date = datetime.now().date().isoformat()
        elif recording.account_status != "user_banned":
            recording.account_status = status
        if not recording.has_pending_recording:
            recording.is_live = False
        recording.status_info = (
            RecordingStatus.MONITORING if recording.monitor_status else RecordingStatus.STOPPED_MONITORING
        )
        if recording.banned_today:
            recording.status_info = RecordingStatus.NOT_RECORDING_TODAY
        await self.persist_recordings()
        return True

    async def check_if_live(self, recording: Recording, *, restart_strategy: bool = False):
        """Check if the live stream is available, fetch stream data and update is_live status."""

        backend_loop = self.services.backend_loop
        if backend_loop is not None and backend_loop is not asyncio.get_running_loop():
            return await asyncio.wrap_future(
                self.services.run_coro(self.check_if_live(recording, restart_strategy=restart_strategy))
            )
        if recording.account_check_blocked:
            return
        if self._deferred_checks is not None:
            self._deferred_checks.add(recording.rec_id)
            return
        if restart_strategy and (pending := self.active_checks.get(recording.rec_id)):
            await asyncio.wait([pending])
            if recording.status_info not in (RecordingStatus.STRATEGY_PAUSED, RecordingStatus.STRATEGY_COMPLETE):
                return
        if recording.rec_id in self.active_checks:
            return
        check = asyncio.current_task()
        self.active_checks[recording.rec_id] = check
        self.kuaishou_monitor.cancel_next_check(recording)
        platform_key = None
        failure = None
        try:
            if recording.paused_today:
                recording.status_info = RecordingStatus.NOT_RECORDING_TODAY
                return
            if restart_strategy and not recording.is_recording:
                previous = self.active_recorders.get(recording.rec_id)
                if previous:
                    await previous.capture_finished.wait()
                    if self.active_checks.get(recording.rec_id) is not check or recording.paused_today:
                        return
            if recording.is_recording or recording.stopping_in_progress:
                logger.debug("Skip check_if_live because recording is busy: {}", recording.rec_id)
                return

            if recording.rec_id in self.active_recorders:
                logger.debug("Skip check_if_live because recorder is active: {}", recording.rec_id)
                return
            if not recording.monitor_status:
                recording.display_title = f"[{self._['monitor_stopped']}] {recording.title}"
                recording.status_info = RecordingStatus.STOPPED_MONITORING
                recording.is_checking = False
                self.services.broadcast_card_update(recording)
                return

            was_waiting_stream = recording.status_info == RecordingStatus.KUAISHOU_LIVE_WAIT
            recording.detection_time = datetime.now().time()
            recording.is_checking = True

            priority = restart_strategy or was_waiting_stream or not recording.showed_checking_status
            if priority:
                recording.status_info = RecordingStatus.STATUS_CHECKING
                recording.showed_checking_status = True
                self.services.broadcast_card_update(recording)

            if recording.scheduled_recording:
                recording.scheduled_time_range = await self.get_scheduled_time_range(
                    recording.scheduled_start_time, recording.monitor_hours
                )

                # A paused capture still needs a confirmed end, even outside its start window.
                if not self.in_schedule(recording) and not recording.has_pending_recording:
                    recording.status_info = RecordingStatus.NOT_IN_SCHEDULED_CHECK
                    recording.is_live = False
                    recording.is_checking = False
                    logger.info("Skip Detection: {} outside {}", recording.rec_id, recording.scheduled_time_range)
                    self.services.broadcast_card_update(recording)
                    return

            recording.status_info = RecordingStatus.STATUS_CHECKING
            recording.last_failure = None
            recording_url = recording.url
            query_live_url = recording.live_url or recording_url
            platform, platform_key = get_platform_info(query_live_url)
            recording.kuaishou_wait_reason = None

            needs_profile = query_live_url.startswith(("https://v.kuaishou.com/", "https://live.kuaishou.com/profile/"))
            if needs_profile:
                proxy = None
                if self.settings.user_config.get("enable_proxy"):
                    proxy = self.services.proxy_manager.get_status_check_proxy()
                try:
                    query_live_url, profile = await self.kuaishou_monitor.resolve_profile(
                        query_live_url, proxy, recording, priority=priority
                    )
                except KuaishouRateLimitError:
                    recording.status_info = RecordingStatus.KUAISHOU_RATE_LIMITED
                    return
                except KuaishouTimeoutError:
                    recording.status_info = RecordingStatus.KUAISHOU_TIMEOUT
                    return
                except KuaishouLoginError:
                    recording.status_info = RecordingStatus.KUAISHOU_LOGIN_REQUIRED
                    return
                except KuaishouPageError:
                    recording.status_info = RecordingStatus.AWAITING_ROOM_STATUS
                    return
                if recording not in self.recordings or recording.url != recording_url:
                    return
                recording.live_url = query_live_url
                recording.kuaishou_profile_url = profile
            if platform_key == "kuaishou" and (needs_profile or not recording.platform_user_id):
                identity = await self._resolve_platform_identity(
                    query_live_url, platform_key, recording.streamer_name
                )
                if recording.fill_missing_identity(identity) or needs_profile:
                    await self.persist_recordings()
                if recording not in self.recordings or recording.url != recording_url or recording.paused_today:
                    return
                if not recording.monitor_status:
                    recording.status_info = RecordingStatus.STOPPED_MONITORING
                    return

            if platform and platform_key and (recording.platform is None or recording.platform_key is None):
                recording.platform = platform
                recording.platform_key = platform_key
                self.services.run_coro(self.persist_recordings())

            if self.settings.user_config.get("language") != "zh_CN":
                platform = platform_key

            output_dir = self.settings.get_video_save_path()
            await self.check_free_space(output_dir)
            if not self.services.recording_enabled:
                recording.is_checking = False
                recording.status_info = RecordingStatus.NOT_RECORDING_SPACE
                return
            recording_info = {
                "platform": platform,
                "platform_key": platform_key,
                "live_url": query_live_url,
                "output_dir": output_dir,
                "segment_record": recording.segment_record,
                "segment_time": recording.segment_time,
                "save_format": recording.record_format,
                "quality": recording.quality,
                "video_bitrate": recording.video_bitrate,
            }

            recorder = LiveStreamRecorder(self.services, recording, recording_info)
            if platform_key in ("kuaishou", "douyin"):
                stream_info = await recorder.fetch_stream(priority=priority)
                if recording not in self.recordings or recording.url != recording_url or recording.paused_today:
                    return
                if not recording.monitor_status:
                    recording.status_info = RecordingStatus.STOPPED_MONITORING
                    return
            else:
                async with self.platform_slots[platform_key]:
                    stream_info = await recorder.fetch_stream()
            if platform_key != "kuaishou":
                logger.info(
                    "[{}] 主播={} 直播检测结果 is_live={}", platform, recording.streamer_name,
                    getattr(stream_info, "is_live", None),
                )
            if platform_key == "douyin" and stream_info and recording.url == recording_url:
                if recording.fill_missing_identity(stream_info.extra or {}):
                    await self.persist_recordings()
                elif stream_info.anchor_name and not recording.platform_user_id:
                    self.services.run_coro(self.resolve_recording_identities([recording.to_dict()]))
            if recording.url != recording_url or self.active_checks.get(recording.rec_id) is not check:
                return
            if await self.apply_account_status(recording, stream_info):
                return
            if stream_info and getattr(stream_info, "live_url", None) and recording.live_url != stream_info.live_url:
                recording.live_url = stream_info.live_url
                self.services.run_coro(self.persist_recordings())
            extra = (stream_info.extra or {}) if stream_info and platform_key == "kuaishou" else {}
            room_status = extra.get("room_status")
            live_confirmed = extra.get("live_confirmed")
            if room_status == "verification_required":
                recording.status_info = RecordingStatus.KUAISHOU_VERIFICATION_REQUIRED
                return
            if room_status == "page_error":
                failure = ("check_error", "kuaishou_page_error", "")
                recording.status_info = RecordingStatus.LIVE_STATUS_CHECK_ERROR
                return
            wait_reason = {
                "login_required": RecordingStatus.KUAISHOU_LOGIN_REQUIRED,
                "cdp_login": RecordingStatus.KUAISHOU_CDP_LOGIN,
                "timeout": RecordingStatus.KUAISHOU_TIMEOUT,
                "rate_limited": RecordingStatus.KUAISHOU_RATE_LIMITED,
                "skipped": RecordingStatus.MONITORING,
            }.get(room_status)
            if wait_reason:
                if not live_confirmed:
                    recording.status_info = wait_reason
                    return
                recording.kuaishou_wait_reason = wait_reason
                room_status = "waiting_stream"
            if room_status == "pending":
                recording.status_info = (
                    RecordingStatus.AWAITING_ROOM_STATUS
                    if recording.monitor_status
                    else RecordingStatus.STOPPED_MONITORING
                )
                return
            if recorder.check_failures and (not stream_info or stream_info.is_live is None):
                failure = ("check_error", *recorder.check_failures[0], tuple(recorder.check_failures[1:]))
            if not stream_info or (not stream_info.anchor_name and room_status not in ("offline", "waiting_stream")):
                logger.error(
                    "未取得有效直播信息：主播={}，平台={}，原因={}",
                    recording.streamer_name, platform_key, recorder.check_failures,
                )
                recording.status_info = RecordingStatus.LIVE_STATUS_CHECK_ERROR
                return
            if stream_info.anchor_name and self.settings.user_config.get("remove_emojis"):
                stream_info.anchor_name = utils.clean_name(stream_info.anchor_name, self._["live_room"])

            anchor_name = (stream_info.anchor_name or "").strip()
            if anchor_name and not recording.custom_name and anchor_name != recording.streamer_name:
                recording.streamer_name = anchor_name
                recording.update_title(self._[recording.quality])
                await self.persist_recordings()

            if recording.paused_today or not recording.monitor_status:
                return

            if room_status == "waiting_stream":
                recording.status_info = RecordingStatus.KUAISHOU_LIVE_WAIT
                return

            if self._deferred_checks is not None and stream_info.is_live:
                self._deferred_checks.add(recording.rec_id)
                recording.status_info = RecordingStatus.MONITORING
                return

            if not stream_info.is_live and room_status != "offline" and (
                stream_info.is_live is None or (room_status and recording.has_pending_recording)
            ):
                recording.status_info = RecordingStatus.LIVE_STATUS_CHECK_ERROR
                return
            async with recording.settings_lock:
                if self.active_checks.get(recording.rec_id) is not check:
                    return
                if stream_info.is_live and not self.in_schedule(recording):
                    recording.status_info = RecordingStatus.NOT_IN_SCHEDULED_CHECK
                    return
                was_live = recording.is_live or recording.has_pending_recording or (
                    restart_strategy and recording.manually_stopped
                )
                can_record = await recorder.strategy.prepare(stream_info.is_live, restart=restart_strategy)
            if recording.paused_today or not recording.monitor_status:
                return
            recording.manually_stopped = False
            self.log.add(recording, "live" if stream_info.is_live else "offline")
            if stream_info.is_live:
                recording.live_title = stream_info.title
                recording.title = f"{recording.streamer_name} - {self._[recording.quality]}"
                recording.display_title = f"[{self._['is_live']}] {recording.title}"

                new_broadcast = not recording.is_live and not (restart_strategy and was_live)
                recording.is_live = True
                if new_broadcast:
                    recording.notified_live_start = False
                    recording.notified_live_end = False

                    tray_icon_path = (
                        self.services.tray_manager.icon_path if self.services.tray_manager is not None else ""
                    )
                    if desktop_notify.should_push_notification(self.app):
                        desktop_notify.send_notification(
                            title=self._["notify"],
                            message=recording.streamer_name + " | " + self._["live_recording_started_message"],
                            app_icon=tray_icon_path,
                        )

                msg_manager = message_pusher.MessagePusher(self.settings)
                user_config = self.settings.user_config
                if (
                    msg_manager.should_push_message(self.settings, recording, message_type="start")
                    and not recording.notified_live_start
                ):
                    push_content = self._["push_content"]
                    begin_push_message_text = user_config.get("custom_stream_start_content")
                    if begin_push_message_text:
                        push_content = begin_push_message_text

                    push_at = datetime.today().strftime("%Y-%m-%d %H:%M:%S")
                    push_content = (
                        push_content.replace("[room_name]", recording.streamer_name)
                        .replace("[time]", push_at)
                        .replace("[title]", recording.live_title or "None")
                    )
                    msg_title = user_config.get("custom_notification_title").strip()
                    msg_title = msg_title or self._["status_notify"]

                    BackgroundService.get_instance().add_task(msg_manager.push_messages_sync, msg_title, push_content)
                    recording.notified_live_start = True

                if not recording.only_notify_no_record:
                    if not can_record:
                        return
                    recording.status_info = RecordingStatus.PREPARING_RECORDING
                    recording.loop_time_seconds = self.loop_time_seconds
                    self.start_update(recording)
                    try:
                        await recorder.start_recording(stream_info)
                    except Exception as exc:
                        await recorder.remove_active_recorder()
                        recording.is_recording = False
                        failure = ("error", *failure_reason(exc, "start_failed"))
                        raise
                else:
                    if recording.notified_live_start:
                        notify_loop_time = user_config.get("notify_loop_time")
                        recording.loop_time_seconds = int(notify_loop_time or 600)
                    else:
                        recording.loop_time_seconds = self.loop_time_seconds

                    recording.status_info = RecordingStatus.LIVE_BROADCASTING

            else:
                recording.is_recording = False
                recording.is_live = False
                if was_live:
                    await recorder.end_message_push()
                    recording.live_title = recording.preview_url = recording.record_url = None
                    recording.start_time = None
                    recording.loop_time_seconds = self.loop_time_seconds
                recording.status_info = (
                    RecordingStatus.MONITORING
                    if self.in_schedule(recording)
                    else RecordingStatus.NOT_IN_SCHEDULED_CHECK
                )
                recording.display_title = recording.title

        except Exception as exc:
            failure = failure or ("check_error", *failure_reason(exc, "check_failed"))
            if not recording.is_recording:
                recording.status_info = (
                    RecordingStatus.RECORDING_ERROR
                    if failure[0] == "error" else RecordingStatus.LIVE_STATUS_CHECK_ERROR
                )
            logger.error(
                "Live status check failed: username={!r}, error={}, detail={}",
                recording.streamer_name,
                type(exc).__name__,
                self._error_detail(exc),
            )
        finally:
            if self.active_checks.get(recording.rec_id) is check:
                del self.active_checks[recording.rec_id]
                recording.is_checking = False
                if recording.paused_today:
                    recording.status_info = RecordingStatus.NOT_RECORDING_TODAY
                elif not recording.monitor_status:
                    recording.status_info = RecordingStatus.STOPPED_MONITORING
                elif recording.status_info == RecordingStatus.STATUS_CHECKING:
                    recording.status_info = RecordingStatus.LIVE_STATUS_CHECK_ERROR
                if platform_key == "kuaishou":
                    self.kuaishou_monitor.schedule_next_check(recording)
                elif platform_key == "douyin" and recording.status_info == RecordingStatus.LIVE_STATUS_CHECK_ERROR:
                    recording.detection_time = datetime.now().time()
                self.log.checked(recording, failure)
                self.services.broadcast_card_update(recording)
                self.services.broadcast_pubsub("update", recording)

    def start_update(self, recording: Recording):
        """Start the recording process."""
        if self._deferred_checks is not None:
            return
        if recording.is_live and not recording.is_recording and not recording.paused_today:
            recording.update(
                {
                    "last_duration": recording.cumulative_duration,
                    "start_time": datetime.now(),
                    "is_recording": True,
                }
            )
            logger.info(f"Started recording for {recording.title}")

    async def switch_platform_directories(self, ask_resume: Callable[[], Awaitable[bool]]) -> tuple[str, str]:
        loop = asyncio.get_running_loop()
        if self.services.backend_loop is not None and self.services.backend_loop is not loop:

            async def ask_on_ui():
                return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(ask_resume(), loop))

            return await asyncio.wrap_future(self.services.run_coro(self.switch_platform_directories(ask_on_ui)))

        if self._deferred_checks is not None:
            return "switch_in_progress", ""
        root = Path(self.settings.get_video_save_path())
        if not self.settings.user_config.get("folder_name_platform"):
            return "switch_no_directories", ""
        directories = platform_directories(root, self.recordings)
        if not directories:
            return "switch_no_directories", ""

        running = [rec for rec in self.recordings if rec.is_recording]
        self._deferred_checks = {rec.rec_id for rec in running}
        try:
            for rec in running:
                self.stop_recording(rec, reason="folders")
                self.services.broadcast_card_update(rec)

            deadline = loop.time() + 60
            while self.services.recording_enabled:
                if not self.active_recorders and not any(not task.done() for task in self.active_runtime_tasks):
                    suffix = rotate_platform_directories(directories)
                    if suffix:
                        moved_parts = False
                        for rec in self.recordings:
                            for part in rec.strategy_state.get("parts", []):
                                path = Path(part["path"])
                                for folder in directories:
                                    if path.is_relative_to(folder):
                                        archived = folder.with_name(folder.name + suffix)
                                        part["path"] = str(archived / path.relative_to(folder))
                                        moved_parts = True
                                        break
                        if moved_parts:
                            await self.persist_recordings()
                        return "switch_done", suffix
                remaining = deadline - loop.time()
                if remaining > 0:
                    await asyncio.sleep(min(5, remaining))
                elif await ask_resume():
                    return "switch_cancelled", ""
                else:
                    await asyncio.sleep(30)
            return "switch_cancelled", ""
        finally:
            deferred = self._deferred_checks
            self._deferred_checks = None
            if self.services.recording_enabled:
                for rec in self.recordings:
                    if rec.rec_id in deferred and rec.monitor_status and not rec.paused_today:
                        self.services.run_coro(self.check_if_live(rec))

    def stop_recording(self, recording: Recording, manually_stopped: bool = True, *, reason="manual"):
        """Stop the recording process."""
        recording.is_live = False
        if recording.is_recording:
            recording.stopping_in_progress = True

            logger.info(f"Trying to stop recorder for {recording.rec_id}, title: {recording.title}")
            logger.debug(f"Active recorders: {list(self.active_recorders.keys())}")

            if recording.rec_id in self.active_recorders:
                recorder = self.active_recorders[recording.rec_id]
                logger.debug(f"Found recorder instance - id: {id(recorder)}")
                recorder.request_stop(reason)
                logger.info(f"Requested stop for recorder: {recording.rec_id}")
            else:
                logger.warning(f"No active recorder found for {recording.rec_id}, cannot request stop")
                recording.force_stop = True
                if reason:
                    self.log.add(recording, "paused", reason)
                logger.info(f"Set force_stop=True for recording: {recording.rec_id}")

            if recording.start_time is not None:
                elapsed = datetime.now() - recording.start_time
                # Add the elapsed time to the cumulative duration.
                recording.cumulative_duration += elapsed
                # Update the last recorded duration.
                recording.last_duration = recording.cumulative_duration
            recording.start_time = None
            recording.is_recording = False
            recording.manually_stopped = manually_stopped
            recording.status_info = RecordingStatus.NOT_RECORDING
            logger.info(f"Stopped recording for {recording.title}")

            self.services.run_coro(self._reset_stopping_flag(recording))
        elif reason == "today":
            self.log.add(recording, "paused", reason)
        elif reason == "monitor":
            self.log.add(recording, "monitor")

    def get_duration(self, recording: Recording):
        """Get the duration of the current recording session in a formatted string."""
        if recording.is_recording and recording.start_time is not None:
            elapsed = datetime.now() - recording.start_time
            # If recording, add the current session time.
            total_duration = recording.cumulative_duration + elapsed
            return self._["recorded"] + " " + str(total_duration).split(".")[0]
        else:
            # If stopped, show the last recorded total duration.
            total_duration = recording.last_duration
            return str(total_duration).split(".")[0]

    async def delete_recording_cards(self, recordings: list[Recording]):
        return await self.persist_recordings(removals=tuple(recordings))

    async def check_free_space(self, output_dir: str | None = None):
        disk_space_limit = float(self.settings.user_config.get("recording_space_threshold") or 0)
        output_dir = output_dir or self.settings.get_video_save_path()
        try:
            free_space = utils.check_disk_capacity(output_dir)
        except OSError as exc:
            self.log.storage_error = "directory"
            self.services.recording_enabled = False
            logger.warning("Cannot check recording directory {}: {}", output_dir, exc)
            self.services.broadcast_snack(self._["recording_directory_unavailable"].format(path=output_dir))
            return

        if free_space < disk_space_limit:
            self.log.storage_error = "disk"
            self.services.recording_enabled = False
            logger.error(f"Disk space remaining is below {disk_space_limit} GB. Recording function disabled")
            self.services.broadcast_snack(
                self._["not_disk_space_tip"],
                duration=86400,
                show_close_icon=True,
            )

        else:
            self.log.storage_error = None
            self.services.recording_enabled = True

    @staticmethod
    async def get_scheduled_time_range(scheduled_start_time, monitor_hours) -> list | None:
        if not scheduled_start_time:
            return None
        scheduled_time_range_list = []
        monitor_hours_list = str(monitor_hours).split(",") if monitor_hours else []
        for index, start_time in enumerate(str(scheduled_start_time).split(",")):
            try:
                hours = monitor_hours_list[index] if index < len(monitor_hours_list) else ""
                if start_time and hours:
                    start_time = utils.add_hours_to_time(start_time, 0)
                    duration = float(hours)
                    if duration == 24:
                        scheduled_time_range_list.append("00:00:00~23:59:59")
                        continue
                    if not 0 < duration < 24:
                        continue
                    end_time = utils.add_hours_to_time(start_time, duration)
                    scheduled_time_range = f"{start_time}~{end_time}"
                    scheduled_time_range_list.append(scheduled_time_range)
            except Exception:
                pass
        return scheduled_time_range_list

    @staticmethod
    async def _reset_stopping_flag(recording: Recording):
        recording.stopping_in_progress = False
        logger.debug(f"Reset stopping_in_progress flag for recording: {recording.rec_id}")
