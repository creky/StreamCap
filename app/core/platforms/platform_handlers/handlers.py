import asyncio
from collections.abc import Awaitable, Callable

import httpx
import streamget
from deprecated import deprecated
from streamget.platforms.douyin.live_stream import DouyinIdentityError

from ....utils.logger import logger
from ..douyin import DouyinLiveStream, douyin_backup_urls
from ..errors import trace_error_decorator
from ..kuaishou import (
    KuaishouLiveStream,
    KuaishouLoginError,
    KuaishouPageError,
    KuaishouRateLimitError,
    KuaishouTimeoutError,
    resolve_kuaishou_profile,
)
from .base import PlatformHandler, StreamData


class CustomHandler(PlatformHandler):
    platform = "custom"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        stream_data = StreamData(platform="Custom", anchor_name="CustomLive", is_live=True, record_url=live_url)
        if ".flv" in live_url:
            stream_data.flv_url = live_url
        if ".m3u8" in live_url:
            stream_data.flv_url = live_url
        return stream_data


class DouyinHandler(PlatformHandler):
    platform = "douyin"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.DouyinLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        """
        Fetch stream information for a Douyin live URL.
        """
        if not self.live_stream:
            self.live_stream = streamget.DouyinLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        else:
            self.live_stream.proxy_addr = self.proxy
            self.live_stream.cookies = self.cookies
            self.live_stream.mobile_headers = self.live_stream._get_mobile_headers()
            self.live_stream.pc_headers = self.live_stream._get_pc_headers()

        if "v.douyin.com" in live_url or "www.douyin.com/user" in live_url:
            try:
                json_data = await self.live_stream.fetch_app_stream_data(url=live_url)
            except RuntimeError as exc:
                if isinstance(exc, DouyinIdentityError):
                    reason = "unique_id_unavailable"
                # Streamget wraps get_sec_user_id failures in RuntimeError, even for empty HTTP errors.
                elif "v.douyin.com" in live_url and str(exc).startswith("An error occurred:"):
                    reason = "share_redirect_failed"
                else:
                    raise
                cause = exc.__cause__ or exc.__context__ or exc
                logger.warning(
                    "Douyin stream fallback start: reason={}, error={}, timeout_seconds=30",
                    reason,
                    type(cause).__name__,
                )
                fallback = DouyinLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
                try:
                    async with asyncio.timeout(30):
                        json_data = await fallback.fetch_app_stream_data(url=live_url)
                except Exception as fallback_error:
                    logger.warning("Douyin stream fallback failed: error={}", type(fallback_error).__name__)
                    raise
                logger.info("Douyin stream fallback succeeded: room_available=true")
        else:
            json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        stream_info = await self.live_stream.fetch_stream_url(json_data, self.record_quality)
        if stream_info.is_live and (backups := douyin_backup_urls(json_data, stream_info)):
            stream_info.extra = (stream_info.extra or {}) | {"backup_sources": backups}
        owner = json_data.get("owner") or {}
        user_id = owner.get("unique_id")
        sec_uid = owner.get("sec_uid") or owner.get("secUid")
        if user_id:
            stream_info.extra = (stream_info.extra or {}) | {"platform_user_id": str(user_id)}
        if sec_uid:
            stream_info.extra = (stream_info.extra or {}) | {"douyin_sec_uid": sec_uid}
        return stream_info


class TikTokHandler(PlatformHandler):
    platform = "tiktok"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.TikTokLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.TikTokLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class KuaishouHandler(PlatformHandler):
    platform = "kuaishou"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: KuaishouLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(
        self,
        live_url: str,
        on_cookies: Callable[[dict[str, str]], Awaitable[None]] | None = None,
        profile_url: str | None = None,
        room_query=None,
    ) -> StreamData:
        if not self.live_stream:
            self.live_stream = KuaishouLiveStream(proxy_addr=self.proxy, cookies=self.cookies)

        async def load(profile, query_browser=None, refresh_profile=None):
            room_url, resolved, data = await resolve_kuaishou_profile(live_url, self.proxy)
            profile = resolved or profile
            if data and data.get("is_live"):
                return data

            browser = await query_browser() if query_browser else None
            if browser and (
                browser.get("is_live") or browser.get("account_status")
                or browser.get("room_status") in ("offline", "verification_required", "login_required", "cdp_login")
            ):
                return browser

            result = browser or {"room_status": "pending"}
            status = browser if result.get("room_status") == "waiting_stream" else None
            conflicting = result.get("conflicting", False)
            unconfirmed_stream = None
            if profile and data is None:
                try:
                    data = await self.live_stream.fetch_profile_stream(profile, room_url)
                except httpx.HTTPStatusError as exc:
                    if exc.response.status_code in (404, 410):
                        data = {"room_status": "profile_invalid"}
                except (httpx.HTTPError, KuaishouLoginError, KuaishouPageError):
                    pass
            if data and data.get("is_live"):
                return data
            if (data or {}).get("room_status") == "waiting_stream":
                status = data

            try:
                web = await self.live_stream.fetch_web_stream_data(url=room_url, on_cookies=on_cookies)
                if web.get("is_live") or web.get("account_status") or web.get("room_status") == "verification_required":
                    return web
                if web.get("room_status") == "offline" and not conflicting:
                    return status or web
                if web.get("room_status") == "waiting_stream":
                    status = web
                if web.get("conflicting"):
                    conflicting = True
                    if web.get("candidates"):
                        unconfirmed_stream = {
                            "type": 2, "live_url": room_url, "anchor_name": web["anchor_name"], **web["candidates"]
                        }
            except (httpx.TimeoutException, KuaishouTimeoutError):
                result = {"room_status": "timeout"}
            except KuaishouLoginError:
                return {"room_status": "login_required"}
            except (KuaishouPageError, httpx.HTTPError):
                pass

            # Only revisit the share link and public profile if the room is still unresolved.
            if refresh_profile and (not profile or (data or {}).get("room_status") == "profile_invalid"):
                updated = await refresh_profile(self.proxy)
                if updated and updated.get("is_live"):
                    return updated
                if (updated or {}).get("room_status") == "waiting_stream":
                    status = updated
            if not status:
                try:
                    status = await self.live_stream.fetch_public_profile(room_url)
                except (httpx.HTTPError, KuaishouLoginError, KuaishouPageError):
                    pass
                if conflicting and (not status or status["room_status"] == "offline"):
                    return {"room_status": "pending"}
                if not status or status["room_status"] == "offline":
                    return status or result
            if unconfirmed_stream and status.get("room_status") == "waiting_stream":
                logger.info("[快手] 目标主播已由其他来源确认开播，使用匹配的直播间候选地址")
                return {**unconfirmed_stream, "is_live": True}
            if result.get("room_status") in ("pending", "waiting_stream"):
                return status
            return {**status, **result, "live_confirmed": True}

        try:
            json_data = await room_query(load) if room_query else await load(profile_url)
        except KuaishouRateLimitError:
            json_data = {"room_status": "rate_limited"}
        except KuaishouLoginError:
            json_data = {"room_status": "login_required"}
        except (httpx.TimeoutException, KuaishouTimeoutError):
            json_data = {"room_status": "timeout"}
        except KuaishouPageError:
            json_data = {"room_status": "page_error"}
        except httpx.HTTPError:
            return []
        key = live_url.split("?", 1)[0].rstrip("/").rsplit("/", 1)[-1]
        if not json_data.get("is_live"):
            status = json_data.get("room_status") or json_data.get("account_status")
            logger.debug("[快手] 主播={} 检测汇总={}", key, status)
        if json_data.get("account_status"):
            return StreamData(
                platform=self.platform, is_live=False, extra={"account_status": json_data["account_status"]}
            )
        if json_data.get("room_status") and not json_data.get("is_live"):
            return StreamData(
                platform="快手直播",
                anchor_name=json_data.get("anchor_name") or "",
                live_url=json_data.get("live_url", live_url),
                is_live=False,
                extra={
                    "room_status": json_data["room_status"],
                    "live_confirmed": json_data.get("live_confirmed", False),
                },
            )
        try:
            stream = await self.live_stream.fetch_stream_url(json_data, self.record_quality)
        except Exception as exc:
            logger.error("[快手] 主播={} 清晰度={} 选择地址失败={}", key, self.record_quality, type(exc).__name__)
            stream = None
        if stream and not stream.record_url and stream.m3u8_url:
            stream.record_url = stream.m3u8_url
        if not stream or not stream.record_url:
            logger.debug("[快手] 主播={} 检测汇总=waiting_stream，未选出播放地址", key)
            return StreamData(
                platform="快手直播", anchor_name=json_data.get("anchor_name") or "", live_url=live_url,
                is_live=False, extra={"room_status": "waiting_stream"},
            )
        logger.debug("[快手] 主播={} 检测汇总=live，已选出播放地址，清晰度={}", key, self.record_quality)
        return stream


class HuyaHandler(PlatformHandler):
    platform = "huya"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.HuyaLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.HuyaLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_app_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class DouyuHandler(PlatformHandler):
    platform = "douyu"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.DouyuLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.DouyuLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class YYHandler(PlatformHandler):
    platform = "YY"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.YYLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.YYLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class BilibiliHandler(PlatformHandler):
    platform = "bilibili"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.BilibiliLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.BilibiliLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class RedNoteHandler(PlatformHandler):
    platform = "rednote"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.RedNoteLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.RedNoteLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_app_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class BigoHandler(PlatformHandler):
    platform = "bigo"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.BigoLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.BigoLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class BluedHandler(PlatformHandler):
    platform = "blued"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.BluedLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.BluedLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class SoopHandler(PlatformHandler):
    platform = "soop"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
        username: str | None = None,
        password: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform, username, password)
        self.live_stream: streamget.SoopLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.SoopLiveStream(
                proxy_addr=self.proxy, cookies=self.cookies, username=self.username, password=self.password
            )
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class NeteaseHandler(PlatformHandler):
    platform = "netease"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.NeteaseLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.NeteaseLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


@deprecated(reason="Live platform has been shut down")
class QiandureboHandler(PlatformHandler):
    platform = "qiandurebo"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.QiandureboLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.QiandureboLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class PamdaTVHandler(PlatformHandler):
    platform = "pandatv"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.PandaLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.PandaLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class MaoerFMHandler(PlatformHandler):
    platform = "maoerfm"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.MaoerLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.MaoerLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class LookHandler(PlatformHandler):
    platform = "look"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.LookLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.LookLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


@deprecated(reason="Live platform has been shut down")
class WinkTVHandler(PlatformHandler):
    platform = "winktv"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.WinkTVLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.WinkTVLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class FlexTVHandler(PlatformHandler):
    platform = "flextv"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
        username: str | None = None,
        password: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform, username, password)
        self.live_stream: streamget.FlexTVLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.FlexTVLiveStream(
                proxy_addr=self.proxy, cookies=self.cookies, username=self.username, password=self.password
            )
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class PopkonTVHandler(PlatformHandler):
    platform = "popkontv"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
        username: str | None = None,
        password: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform, username, password)
        self.live_stream: streamget.PopkonTVLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.PopkonTVLiveStream(
                proxy_addr=self.proxy, cookies=self.cookies, username=self.username, password=self.password
            )
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class TwitcastingHandler(PlatformHandler):
    platform = "twitcasting"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
        username: str | None = None,
        password: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform, username, password)
        self.live_stream: streamget.TwitCastingLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.TwitCastingLiveStream(
                proxy_addr=self.proxy, cookies=self.cookies, username=self.username, password=self.password
            )
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class BaiduHandler(PlatformHandler):
    platform = "baidu"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.BaiduLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.BaiduLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class WeiboHandler(PlatformHandler):
    platform = "weibo"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.WeiboLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.WeiboLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class KugouHandler(PlatformHandler):
    platform = "kugou"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.KugouLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.KugouLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class TwitchHandler(PlatformHandler):
    platform = "twitch"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.TwitchLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.TwitchLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class LivemeHandler(PlatformHandler):
    platform = "liveme"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.LiveMeLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.LiveMeLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class HuajiaoHandler(PlatformHandler):
    platform = "huajiao"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.HuajiaoLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.HuajiaoLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_app_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class ShowRoomHandlerHandler(PlatformHandler):
    platform = "showroom"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.ShowRoomLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.ShowRoomLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class AcfunHandler(PlatformHandler):
    platform = "acfun"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.AcfunLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.AcfunLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class InkeHandler(PlatformHandler):
    platform = "inke"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.InkeLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.InkeLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


@deprecated(reason="Live platform has been shut down")
class YinboHandler(PlatformHandler):
    platform = "yinbo"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.YinboLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.YinboLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class ChangliaoHandler(PlatformHandler):
    platform = "changliao"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.ChangliaoLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.ChangliaoLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class ZhihuHandler(PlatformHandler):
    platform = "zhihu"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.ZhihuLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.ZhihuLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class ChzzkHandler(PlatformHandler):
    platform = "chzzk"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.ChzzkLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.ChzzkLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class HaixiuHandler(PlatformHandler):
    platform = "haixiu"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.HaixiuLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.HaixiuLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


@deprecated(reason="Live stream acquisition has been shut down")
class VVXQHandler(PlatformHandler):
    platform = "vvxqiu"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.VVXQLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.VVXQLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class YiqiLiveHandler(PlatformHandler):
    platform = "17live"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.YiqiLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.YiqiLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class LangLiveHandler(PlatformHandler):
    platform = "langlive"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.LangLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.LangLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


@deprecated(reason="Live stream acquisition has been shut down")
class PiaopiaoHandler(PlatformHandler):
    platform = "piaopiao"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.PiaopaioLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.PiaopaioLiveStream(proxy_addr=self.proxy, cookies=self.cookies)

        if "preview.html" not in live_url:
            json_data = await self.live_stream.fetch_app_stream_data(url=live_url)
        else:
            json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class SixRoomHandler(PlatformHandler):
    platform = "sixroom"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.SixRoomLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.SixRoomLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class LehaiHandler(PlatformHandler):
    platform = "lehai"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.LehaiLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.LehaiLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class HuamaoHandler(PlatformHandler):
    platform = "huamao"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.HuamaoLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.HuamaoLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class ShopeeHandler(PlatformHandler):
    platform = "shopee"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.ShopeeLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.ShopeeLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_app_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class YoutubeHandler(PlatformHandler):
    platform = "youtube"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.YoutubeLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.YoutubeLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class TaobaoHandler(PlatformHandler):
    platform = "taobao"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.TaobaoLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.TaobaoLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class JDHandler(PlatformHandler):
    platform = "jd"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.JDLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.JDLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class FaceitHandler(PlatformHandler):
    platform = "faceit"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.FaceitLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.FaceitLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class LianJieHandler(PlatformHandler):
    platform = "lianjie"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.LianJieLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.LianJieLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


@deprecated(reason="Live stream acquisition has been shut down")
class MiguHandler(PlatformHandler):
    platform = "migu"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.MiguLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.MiguLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class LaixiuHandler(PlatformHandler):
    platform = "laixiu"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.LaixiuLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.LaixiuLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class PicartoHandler(PlatformHandler):
    platform = "picarto"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.PicartoLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.PicartoLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


class XindongreboHandler(PlatformHandler):
    platform = "xindongrebo"

    def __init__(
        self,
        proxy: str | None = None,
        cookies: str | None = None,
        record_quality: str | None = None,
        platform: str | None = None,
    ) -> None:
        super().__init__(proxy, cookies, record_quality, platform)
        self.live_stream: streamget.XindongreboLiveStream | None = None

    @trace_error_decorator
    async def get_stream_info(self, live_url: str) -> StreamData:
        if not self.live_stream:
            self.live_stream = streamget.XindongreboLiveStream(proxy_addr=self.proxy, cookies=self.cookies)
        json_data = await self.live_stream.fetch_web_stream_data(url=live_url)
        return await self.live_stream.fetch_stream_url(json_data, self.record_quality)


CustomHandler.register(r"https?://.*\.(?:flv|m3u8)(\?.*)?$")
DouyinHandler.register(r"https://.*\.douyin\.com/")
TikTokHandler.register(r"https://.*\.tiktok\.com/")
KuaishouHandler.register(r"https://live\.kuaishou\.com/")
HuyaHandler.register(r"https://.*\.huya\.com/")
DouyuHandler.register(r"https://.*\.douyu\.com/")
YYHandler.register(r"https://.*\.yy\.com/")
BilibiliHandler.register(r"https://live\.bilibili\.com/")
RedNoteHandler.register(r"www\.xiaohongshu\.com/", r"xhslink\.com/")
BigoHandler.register(r"https://www\.bigo\.tv/", r"https://slink\.bigovideo\.tv/")
BluedHandler.register(r"https://app\.blued\.cn/")
SoopHandler.register(r"sooplive\.co\.kr/", r"sooplive\.com/")
NeteaseHandler.register(r"cc\.163\.com/")
QiandureboHandler.register(r"qiandurebo.com/")
PamdaTVHandler.register(r".*\.pandalive.co.kr/")
MaoerFMHandler.register(r"fm.missevan.com/")
LookHandler.register(r"look.163.com/")
WinkTVHandler.register(r"www.winktv.co.kr/")
FlexTVHandler.register(r"www\.flextv\.co\.kr/", r"www\.ttinglive\.com/")
PopkonTVHandler.register(r"www\.popkontv\.com/")
TwitcastingHandler.register(r"twitcasting\.tv")
BaiduHandler.register(r".*\.baidu\.com")
WeiboHandler.register(r"weibo\.com/")
KugouHandler.register(r".*\.kugou\.com")
TwitchHandler.register(r"https://.*\.twitch\.tv/")
LivemeHandler.register(r"https://.*\.liveme\.com/")
HuajiaoHandler.register(r".*\.huajiao\.com/")
ShowRoomHandlerHandler.register(r".*\.showroom-live\.com")
AcfunHandler.register(r"live.acfun.cn/")
InkeHandler.register(r"https://.*\.inke\.cn/")
YinboHandler.register(r"live.ybw1666.com")
ChangliaoHandler.register(r".*\.tlclw\.com")
ZhihuHandler.register(r"https://.*\.zhihu\.com/")
ChzzkHandler.register(r"chzzk\.naver\.com/")
HaixiuHandler.register(r"https://.*\.haixiutv\.com/")
VVXQHandler.register(r".*\.vvxqiu\.com")
YiqiLiveHandler.register(r"17\.live")
LangLiveHandler.register(r"https://.*\.lang\.live/")
PiaopiaoHandler.register(r".*\.weimipopo.com/")
SixRoomHandler.register(r"v.6.cn/")
LehaiHandler.register(r"https://.*\.lehaitv\.com/")
HuamaoHandler.register(r"h.catshow168.com")
ShopeeHandler.register(r".*.shp.ee/")
YoutubeHandler.register(r".*\.youtube\.com/")
TaobaoHandler.register(r".*\.tb\.cn/", r".*\.taobao\.com/")
JDHandler.register(r"3\.cn/")
FaceitHandler.register(r"https://.*\.faceit\.com/")
LianJieHandler.register(r"https://.*\.lailianjie\.com/")
MiguHandler.register(r"https://.*\.miguvideo\.com/")
LaixiuHandler.register(r"https://.*\.imkktv\.com/")
PicartoHandler.register(r"https://.*\.picarto\.tv/")
XindongreboHandler.register(r"xcqrkj.com")
