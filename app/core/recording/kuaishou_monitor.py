import asyncio
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from datetime import datetime, timedelta
from functools import partial
from urllib.parse import urlsplit

from ...models.recording.recording_status_model import RecordingStatus
from ...utils import utils
from ...utils.logger import logger
from ..platforms.kuaishou import KuaishouRateLimitError, KuaishouRoomRetryError, resolve_kuaishou_profile


class KuaishouCooldownError(ValueError):
    pass


class KuaishouMonitor:
    def __init__(self, manager):
        self.manager = manager
        self.lock = asyncio.Lock()
        self.profile_lock = asyncio.Lock()
        self.cooldown_started = asyncio.Event()
        self.pending = {}
        self.recent = {}
        self.last_start = None
        self.retry_at = 0.0
        self.resume_time = ""
        self.backoff = 0
        self.wakeup = None
        self.desktop_room_waits = {}
        self.last_desktop_limit = None
        self.desktop_retry_at = 0.0

    @staticmethod
    def room_key(recording):
        url = recording.live_url or recording.url
        return recording.platform_user_id or urlsplit(url).path.rstrip("/").rsplit("/", 1)[-1]

    def targets(self):
        for rec in self.manager.recordings:
            if not rec.monitor_status or rec.paused_today or rec.is_recording or rec.stopping_in_progress:
                continue
            if rec.scheduled_recording and rec.scheduled_time_range is not None:
                if not any(utils.is_current_time_within_range(slot) for slot in rec.scheduled_time_range):
                    continue
            if urlsplit(rec.live_url or rec.url).hostname in {"live.kuaishou.com", "v.kuaishou.com"}:
                yield rec

    def mark_limited(self, error: KuaishouRateLimitError):
        loop = asyncio.get_running_loop()
        now = loop.time()
        first = not self.backoff
        if now >= self.retry_at:
            self.backoff = min(1200, self.backoff * 2) if self.backoff else 300
        elif error.delay is None or now + error.delay <= self.retry_at:
            return
        delay = self.backoff if error.delay is None else max(1, min(error.delay, 2**31))
        self.retry_at = now + delay
        today = datetime.now()
        resume = today + timedelta(seconds=delay)
        self.resume_time = resume.strftime("%H:%M:%S" if resume.date() == today.date() else "%m-%d %H:%M:%S")
        self.recent.clear()
        self.cooldown_started.set()
        self.cooldown_started = asyncio.Event()
        if self.wakeup:
            self.wakeup.cancel()
        self.wakeup = loop.call_at(self.retry_at, self.resume_checks)
        for rec in self.targets():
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

    def resume_checks(self):
        self.wakeup = None
        for rec in self.targets():
            self.manager.services.run_coro(self.manager.check_if_live(rec))

    async def resolve_profile(self, url, proxy):
        if urlsplit(url).hostname != "v.kuaishou.com":
            return await resolve_kuaishou_profile(url, proxy)
        loop = self.manager.services.backend_loop
        if loop is not None and loop is not asyncio.get_running_loop():
            return await asyncio.wrap_future(asyncio.run_coroutine_threadsafe(self.resolve_profile(url, proxy), loop))
        async with self.profile_lock:
            if asyncio.get_running_loop().time() < self.retry_at:
                raise KuaishouCooldownError(self.manager._["KUAISHOU_COOLDOWN"].format(time=self.resume_time))
            if self.backoff and self.lock.locked():
                raise KuaishouCooldownError(self.manager._["kuaishou_probe_in_progress"])
            async with self.lock if self.backoff else nullcontext():
                probing = bool(self.backoff)
                if probing:
                    logger.info("[快手] 冷却到期，开始分享短链探测")
                try:
                    room = await resolve_kuaishou_profile(url, proxy)
                except KuaishouRateLimitError as exc:
                    self.mark_limited(exc)
                    message = self.manager._["KUAISHOU_COOLDOWN"].format(time=self.resume_time)
                    raise KuaishouCooldownError(message) from exc
                except Exception as exc:
                    if probing:
                        logger.warning("[快手] 分享短链探测失败 异常={} 下一步=等待下次探测", type(exc).__name__)
                    raise
                if asyncio.get_running_loop().time() >= self.retry_at:
                    self.backoff = 0
                    if probing:
                        logger.info("[快手] 分享短链探测成功，恢复错峰检测")
                return room

    async def _fetch_desktop(self, key, room_due, fetch: Callable[[], Awaitable[dict]]) -> dict:
        # Called under the room lock, so only one desktop probe can run when a pause expires.
        loop = asyncio.get_running_loop()
        now = loop.time()
        self.desktop_room_waits = {k: deadline for k, deadline in self.desktop_room_waits.items() if deadline > now}
        if now < self.desktop_retry_at or key in self.desktop_room_waits:
            return {"room_status": "page_wait"}
        probing = bool(self.desktop_retry_at)
        interval = max(1, self.manager.loop_time_seconds)
        if probing:
            self.desktop_retry_at = now + interval
            logger.info("[快手] 主播={} 电脑入口暂停到期，开始单房间探测", key)
        try:
            data = await fetch()
        except KuaishouRoomRetryError as exc:
            now = loop.time()
            self.desktop_room_waits[key] = max(now + 1, room_due)
            previous = self.last_desktop_limit
            if exc.frequent:
                self.last_desktop_limit = (key, now)
            if probing or (exc.frequent and previous and previous[0] != key and now - previous[1] < interval):
                self.desktop_retry_at = now + interval
                self.last_desktop_limit = None
                self.desktop_room_waits.clear()
                logger.warning("[快手] 主播={} 电脑入口暂停{}秒，已有手机主页继续按原间隔检测", key, interval)
            return {"room_status": "page_wait"}
        if probing:
            if data.get("room_status") == "pending":
                return {"room_status": "page_wait"}
            self.desktop_retry_at = 0.0
            logger.info("[快手] 主播={} 电脑入口探测成功，恢复错峰检测", key)
        return data

    async def fetch(self, recording, load) -> dict:
        loop = asyncio.get_running_loop()
        if loop.time() < self.retry_at:
            return {"room_status": "cooldown"}
        key = self.room_key(recording)
        self.recent = {k: entry for k, entry in self.recent.items() if entry[0] > loop.time()}
        if not self.backoff and key in self.recent:
            return self.recent[key][1]
        if key not in self.pending:
            count = len({self.room_key(rec) for rec in self.targets()})
            spacing = max(1, self.manager.loop_time_seconds / count) if count > 1 else 1
            next_check = recording.next_detection_at(self.manager.loop_time_seconds)
            room_due = loop.time() + (next_check - datetime.now()).total_seconds()
            self.pending[key] = loop.create_task(self._fetch_room(key, load, spacing, room_due))
        return await asyncio.shield(self.pending[key])

    async def _fetch_room(self, key, load, spacing, room_due):
        loop = asyncio.get_running_loop()
        try:
            async with self.lock:
                if loop.time() < self.retry_at:
                    return {"room_status": "cooldown"}
                if self.last_start is not None and not self.backoff:
                    wait = self.last_start + spacing - loop.time()
                    if wait > 0:
                        try:
                            await asyncio.wait_for(self.cooldown_started.wait(), wait)
                        except asyncio.TimeoutError:
                            pass
                if loop.time() < self.retry_at:
                    return {"room_status": "cooldown"}
                matches = [rec for rec in self.targets() if self.room_key(rec) == key]
                if not matches:
                    return {"room_status": "skipped"}
                # One mobile share page can supply streams for every quality and every card for this anchor.
                profile = next((rec.kuaishou_profile_url for rec in matches if rec.kuaishou_profile_url), None)
                self.last_start = loop.time()
                probing = bool(self.backoff)
                if probing:
                    logger.info("[快手] 主播={} 冷却到期，开始直播间探测", key)
                try:
                    data = await load(profile, partial(self._fetch_desktop, key, room_due))
                except KuaishouRateLimitError as exc:
                    self.mark_limited(exc)
                    return {"room_status": "cooldown"}
                except Exception as exc:
                    if probing:
                        logger.warning("[快手] 主播={} 探测失败 异常={} 下一步=按正常间隔检测", key, type(exc).__name__)
                    raise
                else:
                    if probing:
                        logger.info("[快手] 主播={} 探测完成，恢复错峰检测", key)
                finally:
                    # After a probe, ordinary room-specific errors must also go back through normal pacing.
                    if loop.time() >= self.retry_at:
                        self.backoff = 0
                expires = room_due if data.get("room_status") == "page_wait" else (
                    loop.time() + min(5, self.manager.loop_time_seconds)
                )
                self.recent[key] = (expires, data)
                return data
        finally:
            self.pending.pop(key, None)
