import asyncio
from collections.abc import Awaitable, Callable
from datetime import datetime, timedelta
from functools import partial
from urllib.parse import urlsplit

from ...models.recording.recording_status_model import RecordingStatus
from ...utils.logger import logger
from ..platforms.kuaishou import (
    KuaishouLoginError,
    KuaishouPageError,
    KuaishouRateLimitError,
    KuaishouRoomRetryError,
    resolve_kuaishou_profile,
)
from ..platforms.kuaishou_cdp import KuaishouBrowser


class KuaishouCooldownError(ValueError):
    pass


class KuaishouMonitor:
    def __init__(self, manager, max_concurrent):
        self.manager = manager
        self.max_concurrent = max(1, max_concurrent)
        self.waiting = {}
        self.running = set()
        self.pending = {}
        self.recent = {}
        self.retry_at = 0.0
        self.resume_time = ""
        self.backoff = 0
        self.wakeup = None
        self.desktop_room_waits = {}
        self.room_wakeups = {}
        self.last_desktop_limit = None
        self.desktop_retry_at = 0.0
        self.desktop_probing = False
        self.browser = KuaishouBrowser(self._login_changed)

    def _login_changed(self, signed_in: bool):
        if not signed_in:
            self.manager.services.broadcast_snack(self.manager._["kuaishou_scan_login"], duration=8000)
            return
        logger.info("[快手] Chrome 已登录，恢复等待扫码的房间")
        for rec in self.targets():
            if rec.status_info == RecordingStatus.KUAISHOU_CDP_LOGIN:
                self.recent.pop(self.room_key(rec), None)
                self.manager.services.run_coro(self.manager.check_if_live(rec))

    @staticmethod
    def room_key(recording):
        url = recording.live_url or recording.url
        return recording.platform_user_id or urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]

    async def clear_limits(self):
        if self.wakeup:
            self.wakeup.cancel()
            self.wakeup = None
        self.retry_at = self.desktop_retry_at = 0.0
        self.backoff = 0
        self.resume_time = ""
        self.last_desktop_limit = None
        self.desktop_probing = False
        # Keep ordinary page retries separate from rate-limit timers.
        self.desktop_room_waits = {
            key: wait for key, wait in self.desktop_room_waits.items() if wait[1] == "page_wait"
        }
        for key, wakeup in list(self.room_wakeups.items()):
            if key not in self.desktop_room_waits:
                wakeup.cancel()
                del self.room_wakeups[key]
        self.recent = {
            key: entry for key, entry in self.recent.items() if entry[1].get("room_status") != "room_limited"
        }
        for rec in self.manager.recordings:
            rec.kuaishou_ignored_limits.clear()
            if rec.kuaishou_retry:
                rec.kuaishou_retry.cancel()
                rec.kuaishou_retry = None
        self._dispatch()
        for rec in self.targets():
            if rec.status_info == RecordingStatus.KUAISHOU_COOLDOWN:
                rec.kuaishou_resume_time = ""
                rec.showed_checking_status = False
                self.manager.services.run_coro(self.manager.check_if_live(rec))

    def reset_limits(self, recording):
        # Only ignore deadlines already in effect for this card. Other cards keep their timers.
        key = self.room_key(recording)
        deadlines = {self.retry_at, self.desktop_retry_at}
        if (wait := self.desktop_room_waits.get(key)) and wait[1] == "room_limited":
            deadlines.add(wait[0])
        if (cached := self.recent.get(key)) and cached[1].get("room_status") == "room_limited":
            deadlines.add(cached[0])
        now = asyncio.get_running_loop().time()
        recording.kuaishou_ignored_limits = {deadline for deadline in deadlines if deadline > now}
        if recording.kuaishou_retry:
            recording.kuaishou_retry.cancel()
            recording.kuaishou_retry = None
        recording.kuaishou_resume_time = ""

    def is_limited(self, recording):
        if not self.manager.rate_limit_enabled:
            return False
        if recording and recording.kuaishou_retry:
            return True
        if asyncio.get_running_loop().time() >= self.retry_at:
            return False
        if recording:
            if self.retry_at in recording.kuaishou_ignored_limits:
                return False
            recording.kuaishou_resume_time = self.resume_time
        return True

    def targets(self):
        for rec in self.manager.recordings:
            if not rec.monitor_status or rec.paused_today or rec.is_recording or rec.stopping_in_progress:
                continue
            if (
                rec.scheduled_time_range is not None
                and not self.manager.in_schedule(rec)
                and not rec.has_pending_recording
            ):
                continue
            if urlsplit(rec.live_url or rec.url).hostname in {"live.kuaishou.com", "v.kuaishou.com"}:
                yield rec

    def mark_limited(self, error: KuaishouRateLimitError, cards=()):
        loop = asyncio.get_running_loop()
        now = loop.time()
        first = not self.backoff
        cooling = now < self.retry_at
        if not cooling:
            self.backoff = min(1200, self.backoff * 2) if self.backoff else 300
        delay = 300 if cooling else self.backoff
        if error.delay is not None:
            delay = max(1, min(error.delay, 2**31))
        today = datetime.now()
        resume = today + timedelta(seconds=delay)
        resume_time = resume.strftime("%H:%M:%S" if resume.date() == today.date() else "%m-%d %H:%M:%S")
        if cooling:
            # A retry during shared cooldown only sets a new deadline for the restarted cards.
            restarted = [rec for rec, _ in cards if rec and self.retry_at in rec.kuaishou_ignored_limits]
            for rec in restarted:
                if not rec.kuaishou_retry:
                    rec.kuaishou_resume_time = resume_time
                    rec.kuaishou_retry = loop.call_at(now + delay, self.retry_card, rec)
            if restarted or error.delay is None or now + delay <= self.retry_at:
                return
        self.retry_at = now + delay
        self.resume_time = resume_time
        self.recent.clear()
        self._dispatch()
        if self.wakeup:
            self.wakeup.cancel()
        self.wakeup = loop.call_at(self.retry_at, self.resume_checks)
        for rec in self.targets():
            if rec.kuaishou_retry:
                rec.kuaishou_retry.cancel()
                rec.kuaishou_retry = None
            rec.kuaishou_resume_time = self.resume_time
            rec.status_info = RecordingStatus.KUAISHOU_COOLDOWN
            self.manager.services.broadcast_card_update(rec)
        if first:
            self.manager.services.broadcast_snack(
                self.manager._["KUAISHOU_COOLDOWN"].format(time=self.resume_time), duration=4000
            )
        logger.warning(
            "[快手] 主播={} 阶段={} {} 原因={} 冷却={}秒 依据={} 下次探测={}",
            error.anchor,
            error.stage,
            "进入冷却" if first else "延长冷却",
            error.reason,
            round(delay),
            "本地退避" if error.delay is None else "Retry-After",
            self.resume_time,
        )

    def retry_card(self, recording):
        recording.kuaishou_retry = None
        if recording in self.targets() and self.manager.services.recording_enabled:
            self.manager.services.run_coro(self.manager.check_if_live(recording))

    def resume_checks(self):
        self.wakeup = None
        for rec in self.targets():
            if self.retry_at not in rec.kuaishou_ignored_limits:
                self.manager.services.run_coro(self.manager.check_if_live(rec))

    def _set_check_status(self, recording, status):
        if recording and recording.monitor_status and not recording.paused_today and recording.status_info != status:
            recording.status_info = status
            self.manager.services.broadcast_card_update(recording)

    def _dispatch(self):
        if asyncio.get_running_loop().time() < self.retry_at:
            for ready, cards in list(self.waiting.items()):
                if all(self.is_limited(rec) for rec, _ in cards):
                    del self.waiting[ready]
                    ready.set()

        limit = 1 if self.backoff else self.max_concurrent
        while self.waiting and len(self.running) < limit:
            # Keep FIFO order within each priority, including cards joining an existing request.
            ready = next(
                (event for event, cards in self.waiting.items() if any(priority for _, priority in cards)),
                next(iter(self.waiting)),
            )
            del self.waiting[ready]
            self.running.add(ready)
            ready.set()

    async def _run_request(self, cards, request):
        ready = asyncio.Event()
        self.waiting[ready] = cards
        try:
            self._dispatch()
            if not ready.is_set():
                for rec, _ in cards:
                    self._set_check_status(rec, RecordingStatus.KUAISHOU_QUEUED)
                await ready.wait()
            if ready not in self.running or all(self.is_limited(rec) for rec, _ in cards):
                raise KuaishouCooldownError(self.manager._["KUAISHOU_COOLDOWN"].format(time=self.resume_time))
            for rec, _ in cards:
                self._set_check_status(rec, RecordingStatus.STATUS_CHECKING)
            try:
                return await request()
            except KuaishouRateLimitError as exc:
                if not self.manager.rate_limit_enabled:
                    raise
                self.mark_limited(exc, cards)
                message = self.manager._["KUAISHOU_COOLDOWN"].format(time=self.resume_time)
                raise KuaishouCooldownError(message) from exc
        finally:
            self.waiting.pop(ready, None)
            self.running.discard(ready)
            self._dispatch()

    async def _shared_request(self, key, recording, priority, request):
        if self.is_limited(recording):
            raise KuaishouCooldownError(self.manager._["KUAISHOU_COOLDOWN"].format(time=self.resume_time))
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
        if urlsplit(url).hostname != "v.kuaishou.com":
            room, profile, _ = await resolve_kuaishou_profile(url, proxy)
            return room, profile
        loop = self.manager.services.backend_loop
        if loop is not None and loop is not asyncio.get_running_loop():
            job = self.resolve_profile(url, proxy, recording, priority=priority)
            return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(job, loop))
        return await self._shared_request(url, recording, priority, partial(self._load_profile, url, proxy))

    async def _load_profile(self, url, proxy):
        probing = bool(self.backoff) and asyncio.get_running_loop().time() >= self.retry_at
        if probing:
            logger.info("[快手] 冷却到期，开始分享短链探测")
        room, profile, data = await resolve_kuaishou_profile(url, proxy)
        now = asyncio.get_running_loop().time()
        if now >= self.retry_at:
            if probing:
                self.backoff = 0
                logger.info("[快手] 分享短链探测成功，恢复并发检测")
            if data and data.get("is_live"):
                key = urlsplit(room).path.rsplit("/", 1)[-1]
                self.recent[key] = (now + 5, data)
        return room, profile

    async def _fetch_desktop(self, recording, key, room_due, fetch: Callable[[], Awaitable[dict]]) -> dict:
        loop = asyncio.get_running_loop()
        now = loop.time()
        if self.is_limited(recording):
            return {"room_status": "cooldown"}
        self.desktop_room_waits = {k: wait for k, wait in self.desktop_room_waits.items() if wait[0] > now}
        ignored = recording.kuaishou_ignored_limits
        if self.manager.rate_limit_enabled and (
            self.desktop_probing or (now < self.desktop_retry_at and self.desktop_retry_at not in ignored)
        ):
            return {"room_status": "room_limited", "retry_at": self.desktop_retry_at}
        if key in self.desktop_room_waits:
            deadline, status = self.desktop_room_waits[key]
            if deadline not in ignored and (status == "page_wait" or self.manager.rate_limit_enabled):
                return {"room_status": status, "retry_at": deadline}
        probing = bool(self.desktop_retry_at) and now >= self.desktop_retry_at
        interval = max(1, self.manager.loop_time_seconds)
        if probing:
            self.desktop_probing = True
            self.desktop_retry_at = now + interval
            logger.info("[快手] 主播={} 电脑入口暂停到期，开始单房间探测", key)
        try:
            data = None
            browser_timeout = False
            if self.manager.services.backend_loop is None:
                try:
                    data = await self.browser.fetch(key)
                except TimeoutError:
                    browser_timeout = True
                    logger.warning("[快手] 主播={} Chrome 取流超时，尝试电脑网页", key)
            if data is None:
                try:
                    data = await fetch()
                except KuaishouPageError:
                    if not browser_timeout:
                        raise
                    data = {"room_status": "timeout"}
                if browser_timeout and data.get("room_status") == "pending":
                    data = {"room_status": "timeout"}
        except KuaishouRoomRetryError as exc:
            if exc.frequent and not self.manager.rate_limit_enabled:
                raise
            now = loop.time()
            deadline = max(now + 1, room_due)
            status = "room_limited" if exc.frequent else "page_wait"
            if exc.frequent and ignored:
                return {"room_status": status, "retry_at": deadline}
            self.desktop_room_waits[key] = (deadline, status)
            previous = self.last_desktop_limit
            if exc.frequent:
                self.last_desktop_limit = (key, now)
            if self.manager.rate_limit_enabled and (
                probing or (exc.frequent and previous and previous[0] != key and now - previous[1] < interval)
            ):
                self.desktop_retry_at = now + interval
                deadline = self.desktop_retry_at
                self.last_desktop_limit = None
                self.desktop_room_waits.clear()
                logger.warning("[快手] 主播={} 电脑入口暂停{}秒，已有手机主页继续按原间隔检测", key, interval)
            return {"room_status": status, "retry_at": deadline}
        finally:
            if probing:
                self.desktop_probing = False
        if probing:
            if data.get("room_status") == "pending":
                return {"room_status": "page_wait"}
            self.desktop_retry_at = 0.0
            logger.info("[快手] 主播={} 电脑入口探测成功，恢复并发检测", key)
        return data

    async def fetch(self, recording, load, *, priority=False) -> dict:
        loop = asyncio.get_running_loop()
        if self.is_limited(recording):
            return {"room_status": "cooldown"}
        key = self.room_key(recording)
        now = loop.time()
        ignored = recording.kuaishou_ignored_limits = {t for t in recording.kuaishou_ignored_limits if t > now}
        self.recent = {k: entry for k, entry in self.recent.items() if entry[0] > now}
        if not self.backoff and key in self.recent:
            expires, data = self.recent[key]
            if expires not in ignored and (not priority or data.get("is_live") or data.get("retry_at")):
                return data
        next_check = recording.next_detection_at(self.manager.loop_time_seconds)
        room_due = loop.time() + (next_check - datetime.now()).total_seconds()
        request = partial(self._load_room, recording, key, load, room_due)
        request_key = (key, frozenset(ignored)) if ignored else key
        try:
            data = await self._shared_request(request_key, recording, priority, request)
        except KuaishouRateLimitError:
            return {"room_status": "pending"}
        except KuaishouCooldownError:
            return {"room_status": "cooldown"}
        if not self.manager.rate_limit_enabled and data.get("room_status") == "room_limited":
            return {"room_status": "pending"}
        if ignored and data.get("room_status") == "room_limited" and (deadline := data.get("retry_at")):
            recording.kuaishou_retry = loop.call_at(deadline, self.retry_card, recording)
        return data

    async def _load_room(self, recording, key, load, room_due):
        loop = asyncio.get_running_loop()
        matches = [rec for rec in self.targets() if self.room_key(rec) == key]
        if not matches:
            return {"room_status": "skipped"}
        # One mobile share page can supply streams for every quality and every card for this anchor.
        source = next((rec for rec in matches if rec.url.startswith("https://v.kuaishou.com/")), None)
        share = source.url if source else None
        profile = (source and source.kuaishou_profile_url) or next(
            (rec.kuaishou_profile_url for rec in matches if rec.kuaishou_profile_url), None
        )

        async def refresh_profile(proxy):
            if self.is_limited(recording):
                return None
            # Reuse the current slot. Entering resolve_profile's queue here can deadlock a full pool.
            try:
                room, updated, data = await resolve_kuaishou_profile(share, proxy)
            except (KuaishouLoginError, KuaishouPageError):
                return None
            if not updated or urlsplit(room).path != f"/u/{key}":
                return None
            if (data or {}).get("room_status") == "profile_invalid":
                return None
            changed = False
            for rec in matches:
                if rec in self.manager.recordings and rec.url == share and rec.kuaishou_profile_url != updated:
                    rec.kuaishou_profile_url = updated
                    changed = True
            if changed:
                await self.manager.persist_recordings()
            return data

        probing = bool(self.backoff) and loop.time() >= self.retry_at
        if probing:
            logger.info("[快手] 主播={} 冷却到期，开始直播间探测", key)
        try:
            desktop = partial(self._fetch_desktop, recording, key, room_due)
            data = await load(profile, desktop, refresh_profile if share else None)
        except KuaishouRateLimitError:
            raise
        except Exception as exc:
            if probing:
                self.backoff = 0
                logger.warning("[快手] 主播={} 探测失败 异常={} 下一步=按正常间隔检测", key, type(exc).__name__)
            raise
        if probing:
            self.backoff = 0
            logger.info("[快手] 主播={} 探测完成，恢复并发检测", key)
        if self.is_limited(recording) and not data.get("is_live"):
            return {"room_status": "cooldown"}
        if recording.kuaishou_ignored_limits and data.get("room_status") != "page_wait":
            return data
        wakeup = self.room_wakeups.pop(key, None)
        if wakeup:
            wakeup.cancel()
        if deadline := data.get("retry_at"):
            def retry_room():
                self.room_wakeups.pop(key, None)
                if not self.manager.services.recording_enabled:
                    return
                for rec in self.targets():
                    if self.room_key(rec) != key or deadline in rec.kuaishou_ignored_limits:
                        continue
                    if not self.is_limited(rec):
                        self.manager.services.run_coro(self.manager.check_if_live(rec))

            self.room_wakeups[key] = loop.call_at(deadline, retry_room)
        if data.get("room_status") == "cdp_login":
            return data
        expires = data.get("retry_at") or loop.time() + min(5, self.manager.loop_time_seconds)
        self.recent[key] = (expires, data)
        return data
