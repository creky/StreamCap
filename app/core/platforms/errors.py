import functools
import re

from streamget import StreamData

from ...utils.utils import trace_error_decorator as trace_errors


def account_error_status(message: str) -> str | None:
    patterns = {
        "user_deleted": r"(?:用户|账号|帐号)(?:已经|已被|已|被)?注销|account has been deleted",
        "user_not_found": r"(?:用户|账号|帐号)不存在|(?:user|account) (?:does not exist|not found)",
        "user_muted": r"(?:用户|账号|帐号)(?:已经|已被|已|被)?禁言|(?:user|account) (?:has been |is )?muted",
        "user_banned": r"(?:用户|账号|帐号)(?:已经|已被|已|被)?封禁|(?:user|account) (?:has been |is )?banned",
    }
    return next((status for status, pattern in patterns.items() if re.search(pattern, message, re.IGNORECASE)), None)


def trace_error_decorator(func):
    @trace_errors
    @functools.wraps(func)
    async def wrapper(self, *args, **kwargs):
        try:
            return await func(self, *args, **kwargs)
        except Exception as exc:
            message = str(exc)
            status = account_error_status(message)
            if status:
                return StreamData(platform=self.platform, is_live=False, extra={"account_status": status})
            response = getattr(exc, "response", None)
            if getattr(response, "status_code", None) == 429 or re.search(
                r"\b429\b|too many requests|rate limit exceeded|(?:访问|请求|操作)过于频繁", message, re.IGNORECASE
            ):
                return StreamData(platform=self.platform, extra={"room_status": "room_limited"})
            raise

    return wrapper
