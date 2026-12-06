import errno
import os
from pathlib import Path

from ...models.recording.recording_model import Recording
from ...utils.logger import logger

# StreamGet uses stream_info.platform for folders, which can differ from the UI label.
PLATFORM_FOLDERS = {
    "douyin": "抖音",
    "xiaohongshu": "小红书",
    "xhs": "小红书",
    "kuaishou": "快手直播",
    "bilibili": "哔哩哔哩",
    "huya": "虎牙直播",
    "douyu": "斗鱼直播",
    "yy": "YY直播",
    "baidu": "百度",
    "changliao": "畅聊直播",
    "haixiu": "嗨秀直播",
    "huajiao": "花椒直播",
    "catshow": "花猫直播",
    "inke": "映客直播",
    "jd": "京东直播",
    "kugou": "酷狗直播",
    "laixiu": "来秀直播",
    "lang": "浪Live",
    "lehai": "乐嗨直播",
    "lianjie": "连接直播",
    "maoerfm": "猫耳FM直播",
    "migu": "咪咕直播",
    "netease": "网易CC直播",
    "piaopiao": "飘飘直播",
    "qiandurebo": "千度热播直播",
    "6room": "六间房直播",
    "taobao": "淘宝直播",
    "vvxq": "VV星球直播",
    "weibo": "微博直播",
    "xindongrebo": "心动热播直播",
    "yingbo": "音播直播",
    "17live": "17直播",
    "zhihu": "知乎直播",
    "acfun": "Acfun",
    "bigo": "Bigo",
    "blued": "Blued",
    "chzzk": "CHZZK",
    "custom": "Custom",
    "faceit": "Faceit",
    "flextv": "FlexTV",
    "liveme": "Liveme",
    "look": "Look",
    "pandalive": "PandaTV",
    "picarto": "Picarto",
    "popkontv": "PopkonTV",
    "shopee": "Shopee",
    "showroom": "ShowRoom",
    "sooplive": "SOOP",
    "tiktok": "TikTok",
    "twitcasting": "TwitCasting",
    "twitch": "Twitch",
    "winktv": "WinkTV",
    "youtube": "Youtube",
}


class DirectoryRestoreError(Exception):
    pass


def platform_directories(root: Path, recordings: list[Recording]) -> list[Path]:
    root = root.absolute()
    names = set(PLATFORM_FOLDERS.values()) | {"快手"}
    candidates = {root / name for name in names}
    for rec in recordings:
        if not rec.recording_dir or rec.platform_key not in PLATFORM_FOLDERS:
            continue
        path = Path(rec.recording_dir).absolute()
        if path.is_relative_to(root):
            continue
        # A saved task can still point to a previous recording location.
        expected = {PLATFORM_FOLDERS[rec.platform_key]}
        if rec.platform_key == "kuaishou":
            expected.add("快手")
        # Below the platform, the generated path can contain author, date and title.
        for parent in (path, *path.parents[:3]):
            if parent.name in expected and not root.is_relative_to(parent):
                candidates.add(parent)
                break

    directories = []
    for path in sorted(candidates):
        if not path.is_dir() or path.is_symlink() or (hasattr(path, "is_junction") and path.is_junction()):
            continue
        if not any(path.is_relative_to(other) for other in directories):
            directories.append(path)
    return directories


def rotate_platform_directories(directories: list[Path]) -> str | None:
    index = 0
    while True:
        index += 1
        number = index
        suffix = ""
        while number:
            number, digit = divmod(number - 1, 26)
            suffix = chr(65 + digit) + suffix
        destinations = [path.with_name(path.name + suffix) for path in directories]
        if not any(os.path.lexists(path) for path in destinations):
            break

    moved = []
    created = set()
    try:
        for source, target in zip(directories, destinations, strict=True):
            source.rename(target)
            moved.append((source, target))
        for source in directories:
            source.mkdir()
            created.add(source)
    except OSError as exc:
        failed = []
        for source, target in reversed(moved):
            try:
                if source in created:
                    source.rmdir()
                if os.path.lexists(source):
                    raise FileExistsError(source)
                target.rename(source)
            except OSError:
                logger.exception("Could not restore platform directory {}", target)
                failed.append(target.name)
        if failed:
            raise DirectoryRestoreError(", ".join(failed)) from exc
        if isinstance(exc, PermissionError) or exc.errno == errno.EBUSY or getattr(exc, "winerror", None) in (32, 33):
            return None
        raise
    return suffix
