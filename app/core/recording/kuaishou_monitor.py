import asyncio
import sys
from datetime import datetime
from functools import partial
from urllib.parse import urlsplit

from ...models.recording.recording_status_model import RecordingStatus
from ...utils.logger import logger
from ..platforms.kuaishou import (
    KuaishouLoginError,
    KuaishouPageError,
    guest_url,
    resolve_kuaishou_profile,
)
from ..platforms.kuaishou_cdp import KuaishouBrowser


class KuaishouMonitor:
    START_INTERVAL = 3
    RECOVERY_PRIORITY = 2

    def __init__(self, manager, max_concurrent):
        self.manager = manager
        self.max_concurrent = max(1, max_concurrent)
        self.waiting = {}
        self.running = set()
        self._next_start = 0.0
        self._dispatch_timer = None
        self.pending = {}
        self.resolved_streams = {}
        self.invalid_profiles = {}
        self.next_checks = {}
        self.browser = self._create_browser()

    def _create_browser(self):
        return KuaishouBrowser(
            self._login_changed, self._resume_after_verification,
            use_login=self.manager.settings.use_kuaishou_login,
        )

    async def sync_login_mode(self):
        loop = self.manager.services.backend_loop
        if loop is not None and loop is not asyncio.get_running_loop():
            return await asyncio.wrap_future(self.manager.services.run_coro(self.sync_login_mode()))
        if self.browser.use_login == self.manager.settings.use_kuaishou_login:
            return
        previous = self.browser
        self.browser = self._create_browser()
        self.resolved_streams.clear()
        self.invalid_profiles.clear()
        # A queued lookup holds the HTTP handler and credentials selected before the switch.
        for key, (task, _) in self.pending.items():
            if isinstance(key, tuple) and key[-1] is previous:
                task.cancel()
        await previous.close()
        logger.info("[快手] 检测模式已切换为{}", "登录模式" if self.browser.use_login else "访客模式")
        delay = 0
        for rec in self.targets():
            if rec.status_info in (
                RecordingStatus.KUAISHOU_LOGIN_REQUIRED, RecordingStatus.KUAISHOU_CDP_LOGIN,
                RecordingStatus.KUAISHOU_VERIFICATION_REQUIRED,
            ):
                self._set_check_status(rec, RecordingStatus.KUAISHOU_QUEUED)
                self.schedule_next_check(rec, delay=delay)
                delay += 2

    def _pause_for_verification(self, key):
        if sys.platform != "win32" or self.manager.services.backend_loop is not None:
            return
        self.resolved_streams.pop(key, None)
        logger.info("[快手] 主播={} 需要手动验证，仅暂停该主播的自动检测", key)
        for rec in self.targets():
            if self.room_key(rec) == key:
                self.cancel_next_check(rec)
                self._set_check_status(rec, RecordingStatus.KUAISHOU_VERIFICATION_REQUIRED)

    def _resume_after_verification(self, key, result):
        waiting = [
            rec for rec in self.manager.recordings
            if rec.monitor_status and self.waiting_for_verification(rec) and self.room_key(rec) == key
        ]
        if not waiting:
            return
        self.manager.services.broadcast_snack(self.manager._["kuaishou_verified"], duration=8000)
        self._remember_result(key, result)
        for rec in waiting:
            self._set_check_status(rec, RecordingStatus.KUAISHOU_QUEUED)
            self.schedule_next_check(rec, delay=0)
        logger.info("[快手] 主播={} 已确认房间状态，恢复同一主播的 {} 个任务", key, len(waiting))

    def _login_changed(self, state: str):
        messages = {
            "prompt": "kuaishou_scan_login",
            "failed": "kuaishou_login_failed",
            "signed_in": "kuaishou_login_success",
            "verification_failed": "kuaishou_verification_failed",
            "verification_busy": "kuaishou_verification_busy",
            "guest_login_required": "kuaishou_guest_login_required",
        }
        if state in messages:
            self.manager.services.broadcast_snack(self.manager._[messages[state]], duration=8000)
        if state in ("prompt", "verification_failed", "verification_busy", "guest_login_required"):
            return
        if state == "signed_in":
            logger.info("[快手] Chrome 已登录，恢复等待扫码的房间")
        for rec in self.targets():
            waiting = rec.status_info == RecordingStatus.KUAISHOU_LIVE_WAIT
            reason = rec.kuaishou_wait_reason if waiting else rec.status_info
            if reason not in (RecordingStatus.KUAISHOU_CDP_LOGIN, RecordingStatus.KUAISHOU_LOGIN_REQUIRED):
                continue
            if state == "signed_in":
                self.manager.services.run_coro(self.manager.check_if_live(rec))
                continue
            status = (
                RecordingStatus.KUAISHOU_CDP_LOGIN if state == "opened" else RecordingStatus.KUAISHOU_LOGIN_REQUIRED
            )
            if waiting:
                rec.kuaishou_wait_reason = status
            else:
                rec.status_info = status
            self.manager.services.broadcast_card_update(rec)

    @staticmethod
    def room_key(recording):
        url = recording.live_url or recording.url
        return recording.platform_user_id or urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]

    def targets(self):
        for rec in self.manager.recordings:
            if (
                not rec.monitor_status or rec.paused_today or rec.account_check_blocked
                or rec.is_recording or rec.stopping_in_progress
            ):
                continue
            if (
                rec.scheduled_time_range is not None
                and not self.manager.in_schedule(rec)
                and not rec.has_pending_recording
            ):
                continue
            if urlsplit(rec.live_url or rec.url).hostname in {"live.kuaishou.com", "v.kuaishou.com"}:
                yield rec

    def cancel_next_check(self, recording):
        handle = self.next_checks.pop(recording.rec_id, None)
        if handle:
            handle.cancel()

    def waiting_for_verification(self, recording):
        return (
            recording.status_info == RecordingStatus.KUAISHOU_VERIFICATION_REQUIRED
            and sys.platform == "win32" and self.manager.services.backend_loop is None
        )

    def schedule_next_check(self, recording, *, delay=None):
        self.cancel_next_check(recording)
        if (
            not recording.monitor_status or recording.is_recording or recording.paused_today
            or recording.account_check_blocked or self.waiting_for_verification(recording)
        ):
            return

        def check():
            self.next_checks.pop(recording.rec_id, None)
            if (
                self.manager.services.recording_enabled and recording in self.manager.recordings
                and recording.monitor_status and not recording.is_recording and not recording.stopping_in_progress
            ):
                self.manager.services.run_coro(self.manager.check_if_live(recording))

        if delay is None:
            due = recording.next_detection_at(self.manager.loop_time_seconds)
            delay = max(0, (due - datetime.now()).total_seconds())
        self.next_checks[recording.rec_id] = asyncio.get_running_loop().call_later(delay, check)

    def _set_check_status(self, recording, status):
        if (
            recording and recording.monitor_status and not recording.paused_today and not recording.is_recording
            and not recording.account_check_blocked and recording.status_info != status
        ):
            recording.status_info = status
            self.manager.services.broadcast_card_update(recording)

    def set_max_concurrent(self, limit: int):
        self.max_concurrent = limit
        self._dispatch()

    def _dispatch(self):
        if self._dispatch_timer:
            self._dispatch_timer.cancel()
            self._dispatch_timer = None
        limit = min(self.max_concurrent, 2)
        if not self.waiting or len(self.running) >= limit:
            return
        loop = asyncio.get_running_loop()
        now = loop.time()
        ready = max(self.waiting, key=lambda event: max((rank for _, rank in self.waiting[event]), default=0))
        recovery = any(rank == self.RECOVERY_PRIORITY for _, rank in self.waiting[ready])
        if not recovery and now < self._next_start:
            self._dispatch_timer = loop.call_at(self._next_start, self._dispatch)
            return
        del self.waiting[ready]
        self.running.add(ready)
        ready.set()
        self._next_start = now + self.START_INTERVAL
        if self.waiting and len(self.running) < limit:
            self._dispatch_timer = loop.call_at(self._next_start, self._dispatch)

    async def _run_request(self, cards, request):
        ready = asyncio.Event()
        self.waiting[ready] = cards
        try:
            self._dispatch()
            if not ready.is_set():
                for rec, _ in cards:
                    self._set_check_status(rec, RecordingStatus.KUAISHOU_QUEUED)
                await ready.wait()
            for rec, _ in cards:
                self._set_check_status(rec, RecordingStatus.STATUS_CHECKING)
            return await request()
        finally:
            self.waiting.pop(ready, None)
            self.running.discard(ready)
            self._dispatch()

    async def _shared_request(self, key, recording, priority, request):
        if key not in self.pending:
            cards = []
            task = asyncio.create_task(self._run_request(cards, request))
            self.pending[key] = (task, cards)
        task, cards = self.pending[key]
        if any(rec and rec.status_info == RecordingStatus.KUAISHOU_QUEUED for rec, _ in cards):
            self._set_check_status(recording, RecordingStatus.KUAISHOU_QUEUED)
        cards.append((recording, priority))
        try:
            return await asyncio.shield(task)
        finally:
            cards.remove((recording, priority))
            if not cards:
                self.pending.pop(key)
                if not task.done():
                    task.cancel()

    async def resolve_profile(self, url, proxy, recording=None, *, priority=True):
        if not self.browser.use_login:
            url = guest_url(url)
        if urlsplit(url).hostname != "v.kuaishou.com":
            room, profile, _ = await resolve_kuaishou_profile(url, proxy)
            return room, profile
        loop = self.manager.services.backend_loop
        if loop is not None and loop is not asyncio.get_running_loop():
            job = self.resolve_profile(url, proxy, recording, priority=priority)
            return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(job, loop))
        request = partial(resolve_kuaishou_profile, url, proxy)
        room, profile, data = await self._shared_request(url, recording, priority, request)
        if data and data.get("is_live"):
            key = urlsplit(room).path.rsplit("/", 1)[-1]
            self._remember_result(key, data)
        return room, profile

    def _remember_result(self, key, result):
        now = asyncio.get_running_loop().time()
        self.resolved_streams = {k: item for k, item in self.resolved_streams.items() if item[0] > now}
        self.resolved_streams[key] = (now + 5, result, set())

    async def fetch(self, recording, load, *, priority=False, refresh=False) -> dict:
        if recording.account_check_blocked:
            return {"room_status": "skipped"}
        key = self.room_key(recording)
        # Each card can consume a confirmed result once. A new check on that card must be fresh.
        resolved = self.resolved_streams.get(key)
        if (
            not refresh and resolved and resolved[0] > asyncio.get_running_loop().time()
            and recording.rec_id not in resolved[2]
        ):
            resolved[2].add(recording.rec_id)
            return resolved[1]
        self.resolved_streams.pop(key, None)
        request = partial(self._load_room, recording, key, load, refresh)
        browser = self.browser
        try:
            rank = self.RECOVERY_PRIORITY if refresh else priority
            result = await self._shared_request((key, refresh, browser), recording, rank, request)
        except asyncio.CancelledError:
            if browser is self.browser or asyncio.current_task().cancelling():
                raise
            return {"room_status": "skipped"}
        if browser is not self.browser:
            return {"room_status": "skipped"}
        if not refresh and (
            result.get("is_live") or result.get("room_status") in ("offline", "waiting_stream")
        ):
            cached = self.resolved_streams.get(key)
            if not cached or cached[1] is not result:
                self._remember_result(key, result)
            self.resolved_streams[key][2].add(recording.rec_id)
        return result

    async def _load_room(self, recording, key, load, refresh):
        matches = [rec for rec in self.targets() if self.room_key(rec) == key]
        if refresh:
            if (
                not recording.is_recording or not recording.monitor_status or recording.stopping_in_progress
                or recording.paused_today or recording.account_check_blocked
                or recording.rec_id not in self.manager.active_recorders
            ):
                return {"room_status": "skipped"}
            matches.insert(0, recording)
        if not matches:
            return {"room_status": "skipped"}
        # One mobile share page can supply streams for every quality and every card for this anchor.
        source = next((rec for rec in matches if rec.url.startswith("https://v.kuaishou.com/")), None)
        share = source.url if source else None
        profile = (source and source.kuaishou_profile_url) or next(
            (rec.kuaishou_profile_url for rec in matches if rec.kuaishou_profile_url), None
        )
        if profile and not self.browser.use_login:
            profile = guest_url(profile)
        if share and profile and self.invalid_profiles.get(key) == profile:
            profile = None

        async def refresh_profile(proxy):
            # Resolving inside the current slot avoids re-entering a full pool.
            try:
                url = share if self.browser.use_login else guest_url(share)
                room, updated, data = await resolve_kuaishou_profile(url, proxy)
            except (KuaishouLoginError, KuaishouPageError):
                return None
            if not updated or urlsplit(room).path != f"/u/{key}":
                return None
            if (data or {}).get("room_status") == "profile_invalid":
                # Both the saved profile and its refresh failed. Use the share link directly until it recovers.
                if profile:
                    self.invalid_profiles[key] = profile
                return None
            self.invalid_profiles.pop(key, None)
            changed = False
            for rec in matches:
                if rec in self.manager.recordings and rec.url == share and rec.kuaishou_profile_url != updated:
                    rec.kuaishou_profile_url = updated
                    changed = True
            if changed:
                await self.manager.persist_recordings()
            return data

        async def query_browser():
            stage = "首页登录检查"
            try:
                await self.browser.check_login()
                stage = "直播间取流"
                return await self.browser.fetch(key)
            except TimeoutError:
                logger.warning("[快手] 主播={} Chrome {}超时，尝试其他来源", key, stage)
                return {"room_status": "timeout"}

        if not refresh:
            recording.detection_time = datetime.now().time()
        browser = query_browser if self.manager.services.backend_loop is None else None
        if browser is None:
            logger.debug("[快手] 主播={} Chrome 检测结果=跳过 原因=后台检测模式", key)
        result = await load(profile, browser, refresh_profile if share else None)
        if result.get("room_status") == "verification_required":
            self._pause_for_verification(key)
        return result
