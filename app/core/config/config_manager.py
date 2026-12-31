import asyncio
import json
import os
import shutil
import sys
import tempfile
import threading
from typing import TypeVar

from ...utils.logger import logger
from ..runtime.paths import config_dir

T = TypeVar("T")
DEFAULT_DETECTION_CONCURRENCY = 10


def detection_concurrency(value) -> int | None:
    try:
        limit = int(str(value))
    except ValueError:
        return None
    return limit if limit > 0 else None


class ConfigManager:
    def __init__(self, run_path):
        self.config_path = os.path.join(run_path, "config")
        if getattr(sys, "frozen", False) and sys.platform == "win32":
            self.config_path = str(config_dir)
        self.language_config_path = os.path.join(self.config_path, "language.json")
        self.default_config_path = os.path.join(self.config_path, "default_settings.json")
        self.user_config_path = os.path.join(self.config_path, "user_settings.json")
        self.cookies_config_path = os.path.join(self.config_path, "cookies.json")
        self.about_config_path = os.path.join(self.config_path, "version.json")
        self.recordings_config_path = os.path.join(self.config_path, "recordings.json")
        self.accounts_config_path = os.path.join(self.config_path, "accounts.json")
        self.web_auth_config_path = os.path.join(self.config_path, "web_auth.json")

        os.makedirs(os.path.dirname(self.default_config_path), exist_ok=True)
        self.init()

    def init(self):
        self.init_default_config()
        self.init_user_config()
        self.init_cookies_config()
        self.init_accounts_config()
        self.init_recordings_config()
        self.init_web_auth_config()

    @staticmethod
    def _init_config(config_path, default_config=None):
        """Initialize a configuration file with default values if it does not exist."""
        if not os.path.exists(config_path):
            if default_config is None:
                default_config = {}
            try:
                with open(config_path, "w", encoding="utf-8") as file:
                    json.dump(default_config, file, ensure_ascii=False, indent=4)
                logger.info(f"Initialized configuration file: {config_path}")
            except Exception as e:
                logger.error(f"Failed to initialize configuration file {config_path}: {e}")

    def init_default_config(self):
        default_config = {}
        self._init_config(self.default_config_path, default_config)

    def init_user_config(self):
        if not os.path.exists(self.user_config_path):
            shutil.copy(self.default_config_path, self.user_config_path)
        config = self.load_user_config()
        if not config and not (getattr(sys, "frozen", False) and sys.platform == "win32"):
            shutil.copy(self.default_config_path, self.user_config_path)
            config = self.load_user_config()
        if not config or not self._upgrade_settings(config):
            return
        try:
            self._write_config(self.user_config_path, json.dumps(config, ensure_ascii=False, indent=4))
        except OSError as exc:
            logger.warning("保存升级后的设置失败，暂时沿用原配置：{}", exc)
            return
        logger.info("已更新旧版设置")

    @staticmethod
    def _upgrade_settings(config):
        changed = False
        if not config.get("hls_default_migrated"):
            config.update(default_live_source="HLS", hls_default_migrated=True)
            changed = True
        limit = detection_concurrency(config.get("platform_max_concurrent_requests"))
        if not config.get("detection_concurrency_migrated") or limit is None:
            if limit is None or limit == 3:
                config["platform_max_concurrent_requests"] = str(DEFAULT_DETECTION_CONCURRENCY)
            config["detection_concurrency_migrated"] = True
            changed = True
        return changed

    def init_cookies_config(self):
        cookies_config = {}
        self._init_config(self.cookies_config_path, cookies_config)

    def init_accounts_config(self):
        cookies_config = {}
        self._init_config(self.accounts_config_path, cookies_config)

    def init_recordings_config(self):
        cookies_config = {}
        self._init_config(self.recordings_config_path, cookies_config)

    def init_web_auth_config(self):
        cookies_config = {}
        self._init_config(self.web_auth_config_path, cookies_config)

    @staticmethod
    def _load_config(config_path, error_message):
        """Load configuration from a JSON file."""
        try:
            with open(config_path, encoding="utf-8") as file:
                return json.load(file)
        except json.JSONDecodeError:
            logger.error(f"Invalid JSON format in file: {config_path}")
            return {}
        except FileNotFoundError:
            logger.error(f"Configuration file not found: {config_path}")
            return {}
        except Exception as e:
            logger.error(f"{error_message}: {e}")
            return {}

    def load_default_config(self):
        defaults = self._load_config(self.default_config_path, "An error occurred while loading default config")
        # Windows upgrades preserve the original config/default_settings.json beside the executable.
        if defaults:
            self._upgrade_settings(defaults)
        return defaults

    def load_user_config(self):
        return self._load_config(self.user_config_path, "An error occurred while loading user config")

    def load_recordings_config(self):
        return self._load_config(self.recordings_config_path, "An error occurred while loading recordings config")

    def load_accounts_config(self):
        return self._load_config(self.accounts_config_path, "An error occurred while loading accounts config")

    def load_cookies_config(self):
        return self._load_config(self.cookies_config_path, "An error occurred while loading cookies config")

    def load_about_config(self):
        return self._load_config(self.about_config_path, "An error occurred while loading about config")

    def load_language_config(self):
        return self._load_config(self.language_config_path, "An error occurred while loading language config")

    def load_i18n_config(self, path):
        """Load i18n configuration from a JSON file."""
        return self._load_config(path, "An error occurred while loading i18n config")

    def load_web_auth_config(self):
        return self._load_config(self.web_auth_config_path, "An error occurred while loading web auth config")

    _write_lock = threading.Lock()

    @staticmethod
    def _write_config(config_path, content):
        with ConfigManager._write_lock:
            dir_name = os.path.dirname(config_path)
            fd, tmp_path = tempfile.mkstemp(suffix=".tmp", prefix=".cfg_", dir=str(dir_name))
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as f:
                    f.write(content)
                os.replace(tmp_path, config_path)
            except BaseException:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
                raise

    @staticmethod
    async def _save_config(config_path, config, success_message, error_message):
        """Save configuration to a JSON file (thread-safe, atomic write)."""
        try:
            content = json.dumps(config, ensure_ascii=False, indent=4)
            await asyncio.to_thread(ConfigManager._write_config, config_path, content)
            logger.info(success_message)
            return True
        except Exception as e:
            logger.error(f"{error_message}: {e}")
            return False

    async def save_recordings_config(self, config):
        return await self._save_config(
            self.recordings_config_path,
            config,
            success_message="Recordings configuration saved.",
            error_message="An error occurred while saving recordings config",
        )

    async def save_accounts_config(self, config):
        await self._save_config(
            self.accounts_config_path,
            config,
            success_message="Accounts configuration saved.",
            error_message="An error occurred while saving accounts config",
        )

    async def save_web_auth_config(self, config):
        await self._save_config(
            self.web_auth_config_path,
            config,
            success_message="Web auth configuration saved.",
            error_message="An error occurred while saving web auth config",
        )

    async def save_user_config(self, config):
        await self._save_config(
            self.user_config_path,
            config,
            success_message="User configuration saved.",
            error_message="An error occurred while saving user config",
        )

    async def save_cookies_config(self, config):
        await self._save_config(
            self.cookies_config_path,
            config,
            success_message="Cookies configuration saved.",
            error_message="An error occurred while saving cookies config",
        )

    def get_config_value(self, key: str, default: T = None) -> T:
        user_config = self.load_user_config()
        default_config = self.load_default_config()
        return user_config.get(key, default_config.get(key, default))
