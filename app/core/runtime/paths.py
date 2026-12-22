import os
import shutil
import sys
from pathlib import Path

APP_NAME = "StreamCap"
EXECUTABLE_SUFFIX = ".exe" if sys.platform == "win32" else ""


def _executable_dir() -> Path:
    executable = sys.executable if getattr(sys, "frozen", False) else sys.argv[0]
    return Path(executable).resolve().parent


def _macos_bundle_contents_dir(executable_dir: Path) -> Path | None:
    contents_dir = executable_dir.parent
    app_dir = contents_dir.parent
    if (
        getattr(sys, "frozen", False)
        and sys.platform == "darwin"
        and executable_dir.name == "MacOS"
        and contents_dir.name == "Contents"
        and app_dir.suffix == ".app"
    ):
        return contents_dir
    return None


_EXECUTABLE_DIR = _executable_dir()
windows_ffmpeg_dir = _EXECUTABLE_DIR / "ffmpeg"
_CONTENTS_DIR = _macos_bundle_contents_dir(_EXECUTABLE_DIR)

if _CONTENTS_DIR is not None:
    resource_dir = _CONTENTS_DIR / "Resources"
    user_data_dir = Path.home() / "Library" / "Application Support" / APP_NAME
elif getattr(sys, "frozen", False) and sys.platform == "win32":
    internal_dir = _EXECUTABLE_DIR / "_internal"
    resource_dir = internal_dir if internal_dir.is_dir() else _EXECUTABLE_DIR
    user_data_dir = Path(os.environ.get("APPDATA", Path.home() / "AppData" / "Roaming")) / APP_NAME
else:
    resource_dir = _EXECUTABLE_DIR
    user_data_dir = _EXECUTABLE_DIR

if getattr(sys, "frozen", False) and sys.platform == "win32":
    config_dir = _EXECUTABLE_DIR / "config"
    default_recordings_dir = _EXECUTABLE_DIR / "downloads"
    log_dir = _EXECUTABLE_DIR / "logs"
else:
    config_dir = user_data_dir / "config"
    default_recordings_dir = user_data_dir / "downloads"
    log_dir = user_data_dir / "logs"


def prepare_user_data_dir() -> None:
    """Copy bundled defaults to the writable user data directory when needed."""
    user_data_dir.mkdir(parents=True, exist_ok=True)
    if user_data_dir == resource_dir:
        return

    for directory in ("config", "locales"):
        source = resource_dir / directory
        target = config_dir if directory == "config" else user_data_dir / directory
        if source.is_dir():
            if directory == "config" and getattr(sys, "frozen", False) and sys.platform == "win32":
                target.mkdir(parents=True, exist_ok=True)
                for filename in ("default_settings.json", "language.json", "version.json"):
                    source_file = source / filename
                    target_file = target / filename
                    if source_file.is_file() and not target_file.exists():
                        shutil.copy2(source_file, target_file)
            else:
                shutil.copytree(source, target, dirs_exist_ok=True)

    if sys.platform != "win32":
        prepare_bundled_ffmpeg()
    prepare_bundled_node()


def prepare_bundled_ffmpeg() -> None:
    source_executable = resource_dir / "ffmpeg" / f"ffmpeg{EXECUTABLE_SUFFIX}"
    target_dir = user_data_dir / "ffmpeg"
    target_executable = target_dir / f"ffmpeg{EXECUTABLE_SUFFIX}"
    if not source_executable.is_file() or target_executable.exists():
        return
    if shutil.which("ffmpeg"):
        return

    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_executable, target_executable)
    if sys.platform != "win32":
        target_executable.chmod(target_executable.stat().st_mode | 0o755)


def prepare_bundled_node() -> None:
    source_executable = resource_dir / "node" / f"node{EXECUTABLE_SUFFIX}"
    target_dir = user_data_dir / "node"
    target_executable = target_dir / f"node{EXECUTABLE_SUFFIX}"
    if not source_executable.is_file() or target_executable.exists():
        return
    if shutil.which("node"):
        return

    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copy2(source_executable, target_executable)
    if sys.platform != "win32":
        target_executable.chmod(target_executable.stat().st_mode | 0o755)


def prepend_user_bin_dirs() -> None:
    directories = [user_data_dir / "node"]
    if sys.platform != "win32":
        directories.append(user_data_dir / "ffmpeg")
    for directory in directories:
        if directory.is_dir():
            os.environ["PATH"] = str(directory) + os.pathsep + os.environ.get("PATH", "")
