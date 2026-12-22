import asyncio
import hashlib
import os
import platform
import re
import shutil
import subprocess
import tempfile
import zipfile
from functools import cache
from pathlib import Path

import httpx

from ..core.runtime.paths import user_data_dir, windows_ffmpeg_dir
from ..utils.logger import logger
from ..utils.utils import get_startup_info

current_platform = platform.system()
startupinfo = get_startup_info()


FFMPEG_RELEASE = "9.1"
FFMPEG_SHA256 = "b9bbbb3acece000cbeec994f856649354e52c773807841e78908374b24d658fd"
RELEASES = "https://github.com/GyanD/codexffmpeg/releases/download"


def ffmpeg_version(executable="ffmpeg"):
    try:
        result = subprocess.run(
            [str(executable), "-version"], capture_output=True, startupinfo=startupinfo, timeout=15,
            text=True, errors="replace",
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        logger.warning("FFmpeg check failed: {}", exc)
        return None
    match = re.match(r"ffmpeg version (\S+)", result.stdout)
    if result.returncode or not match:
        return None
    logger.info("FFmpeg: {} ({})", match[1], executable)
    return match[1]


@cache
def ffmpeg_executable() -> str:
    if current_platform != "Windows":
        return "ffmpeg"
    # Using an absolute path keeps detection, recording and post-processing on the same executable.
    candidates = [windows_ffmpeg_dir]
    candidates.extend(Path(p.strip('"')) for p in os.get_exec_path() if p)
    for directory in dict.fromkeys(candidates):
        executable = directory / "ffmpeg.exe"
        if executable.is_absolute() and executable.is_file() and ffmpeg_version(executable):
            return str(executable)
    raise FileNotFoundError("FFmpeg not found in the application directory or PATH")


async def latest_windows_release(client):
    version, digest = FFMPEG_RELEASE, FFMPEG_SHA256
    try:
        response = await client.get("https://api.github.com/repos/GyanD/codexffmpeg/releases?per_page=30", timeout=8)
        response.raise_for_status()
        for release in response.json():
            tag = release["tag_name"]
            if release["prerelease"] or release["draft"] or not re.fullmatch(r"9\.\d+(?:\.\d+)?", tag):
                continue
            if tuple(map(int, tag.split("."))) <= tuple(map(int, version.split("."))):
                continue
            for asset in release["assets"]:
                checksum = asset.get("digest") or ""
                if (
                    asset["name"] == f"ffmpeg-{tag}-essentials_build.zip"
                    and re.fullmatch(r"sha256:[0-9a-f]{64}", checksum)
                ):
                    version, digest = tag, checksum[7:]
    except (httpx.HTTPError, KeyError, TypeError, ValueError) as exc:
        logger.warning("FFmpeg release check unavailable, using {} ({})", version, type(exc).__name__)
    return version, digest


def _install_windows_archive(archive, version):
    executable = archive.parent / "ffmpeg.exe"
    with zipfile.ZipFile(archive) as package:
        member = package.getinfo(f"ffmpeg-{version}-essentials_build/bin/ffmpeg.exe")
        with package.open(member) as src, executable.open("xb") as dst:
            shutil.copyfileobj(src, dst)
    installed = ffmpeg_version(executable)
    if not installed or installed.split("-")[0] != version:
        raise ValueError("Unexpected FFmpeg version")
    executable.replace(windows_ffmpeg_dir / executable.name)
    ffmpeg_executable.cache_clear()


async def install_ffmpeg_windows(update_progress):
    destination = windows_ffmpeg_dir
    destination.mkdir(parents=True, exist_ok=True)
    await update_progress(0.01, "ffmpeg_check")
    async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(20, connect=6)) as client:
        version, expected = await latest_windows_release(client)
        name = f"ffmpeg-{version}-essentials_build.zip"
        release = f"{RELEASES}/{version}/{name}"
        urls = (
            f"https://gh-proxy.com/{release}",
            f"https://ghproxy.net/{release}",
            f"https://www.gyan.dev/ffmpeg/builds/packages/{name}",
            release,
        )
        with tempfile.TemporaryDirectory(dir=destination) as work:
            archive = Path(work) / "ffmpeg.zip"
            for url in urls:
                host = httpx.URL(url).host
                try:
                    await update_progress(0.02, f"FFmpeg {version} · {host}")
                    checksum = hashlib.sha256()
                    async with client.stream("GET", url) as response:
                        response.raise_for_status()
                        total = int(response.headers.get("Content-Length", 0))
                        reported = 0
                        with archive.open("wb") as target:
                            async for chunk in response.aiter_bytes(256 * 1024):
                                if not target.tell() and not chunk.startswith(b"PK\x03\x04"):
                                    raise ValueError("Not a ZIP archive")
                                target.write(chunk)
                                checksum.update(chunk)
                                size = target.tell()
                                if size > 256 * 1024**2:
                                    raise ValueError("Unexpected archive size")
                                if size - reported >= 1024**2:
                                    reported = size
                                    fraction = min(size / total, 1) if total else 0
                                    await update_progress(
                                        0.02 + 0.88 * fraction, f"FFmpeg {version} · {size // 1024**2} MiB"
                                    )
                    if checksum.hexdigest() != expected:
                        raise ValueError("FFmpeg SHA-256 mismatch")
                    break
                except (httpx.HTTPError, ValueError) as exc:
                    logger.warning("FFmpeg download failed: {} ({})", host, type(exc).__name__)
            else:
                raise RuntimeError("No verified FFmpeg archive available")
            await update_progress(0.92, "ffmpeg_verify")
            await asyncio.to_thread(_install_windows_archive, archive, version)
    logger.success("FFmpeg {} installed", version)
    return True


async def install_ffmpeg_mac(update_progress):
    logger.warning("FFmpeg is not installed.")
    logger.debug("Installing the stable version of ffmpeg for macOS...")
    await update_progress(0.1, "Get FFmpeg installation resources")
    await asyncio.sleep(2)
    await update_progress(0.3, "Please be patient and wait...")
    timeout = 300
    try:
        result = subprocess.run(
            ["brew", "install", "ffmpeg"], capture_output=True, startupinfo=startupinfo, timeout=timeout
        )
        if result.returncode == 0:
            logger.success("FFmpeg installation was successful. Restart for changes to take effect.")
            return True
        else:
            logger.error("FFmpeg installation failed")
            raise Exception("Please manually install FFmpeg by yourself")
    except subprocess.CalledProcessError as e:
        logger.error(f"Failed to install ffmpeg using Homebrew. {e}")
        logger.error("Please install ffmpeg manually or check your Homebrew installation.")
        raise Exception("Please check if Homebrew has been installed") from None
    except Exception as e:
        logger.error(f"An unexpected error occurred: {e}")
        raise Exception(e) from None


async def install_ffmpeg_linux(update_progress):
    is_rhs = True
    timeout = 180

    try:
        logger.warning("ffmpeg is not installed.")
        logger.debug("Trying to install the stable version of ffmpeg")
        await update_progress(0.1, "Get FFmpeg installation resources")
        try:
            result = subprocess.run(
                ["yum", "-y", "update"], capture_output=True, startupinfo=startupinfo, timeout=timeout
            )
            if result.returncode != 0:
                logger.error("Failed to update package lists using yum.")
                return False

            result = subprocess.run(
                ["yum", "install", "-y", "ffmpeg"], capture_output=True, startupinfo=startupinfo, timeout=timeout
            )
            if result.returncode == 0:
                logger.success("ffmpeg installation was successful using yum. Restart for changes to take effect.")
                return True
            logger.error(result.stderr.decode("utf-8").strip())
        except subprocess.TimeoutExpired:
            logger.error("Command execution timed out. Please try to manually install ffmpeg.")
            raise Exception("Command execution timed out after {} seconds".format(timeout))
    except FileNotFoundError:
        logger.error("yum command not found, trying to install using apt...")
        is_rhs = False
    except Exception as e:
        logger.error(f"An error occurred while trying to install ffmpeg using yum: {e}")

    if not is_rhs:
        try:
            logger.debug("Trying to install the stable version of ffmpeg for Linux using apt...")
            try:
                result = subprocess.run(
                    ["apt", "update"], capture_output=True, startupinfo=startupinfo, timeout=timeout
                )
                if result.returncode != 0:
                    logger.error("Failed to update package lists using apt")
                    return False

                result = subprocess.run(
                    ["apt", "install", "-y", "ffmpeg"], capture_output=True, startupinfo=startupinfo, timeout=timeout
                )
                if result.returncode == 0:
                    logger.success("ffmpeg installation was successful using apt. Restart for changes to take effect.")
                    return True
                else:
                    logger.error(result.stderr.decode("utf-8").strip())
            except subprocess.TimeoutExpired:
                logger.error("Command execution timed out. Please try to manually install ffmpeg.")
                raise Exception("Command execution timed out after {} seconds".format(timeout))
        except FileNotFoundError:
            logger.error("apt command not found, unable to install ffmpeg. Please manually install ffmpeg by yourself")
        except Exception as e:
            logger.error(f"An error occurred while trying to install ffmpeg using apt: {e}")
    logger.error("Manual installation of ffmpeg is required. Please manually install ffmpeg by yourself.")
    raise Exception("Please manually install FFmpeg by yourself")


async def install_ffmpeg(update_progress) -> bool:
    if current_platform == "Windows":
        return await install_ffmpeg_windows(update_progress)
    elif current_platform == "Linux":
        return await install_ffmpeg_linux(update_progress)
    elif current_platform == "Darwin":
        return await install_ffmpeg_mac(update_progress)
    else:
        logger.warning(
            f"ffmpeg auto installation is not supported on this platform: {current_platform}. Please "
            f"install ffmpeg manually."
        )
    return False


async def check_ffmpeg_installed() -> bool:
    if current_platform == "Windows":
        try:
            await asyncio.to_thread(ffmpeg_executable)
            return True
        except FileNotFoundError:
            return False
    paths = [str(user_data_dir / "ffmpeg"), "/usr/bin/", "/usr/local/bin", "/opt/homebrew/bin", *os.get_exec_path()]
    os.environ["PATH"] = os.pathsep.join(dict.fromkeys(paths))
    return bool(await asyncio.to_thread(ffmpeg_version))
