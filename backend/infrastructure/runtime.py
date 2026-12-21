from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path


def executable_name(name: str) -> str:
    return f"{name}.exe" if sys.platform == "win32" else name


def missing_media_tools(directory: Path) -> list[str]:
    names = (executable_name("ffmpeg"), executable_name("ffprobe"))
    return [name for name in names if not (directory / name).is_file()]


def require_media_tools(directory: Path) -> None:
    missing = missing_media_tools(directory)
    if missing:
        raise RuntimeError(f"音频工具目录 {directory} 缺少 {'、'.join(missing)}。"
                           "请将 VIDEODREAM_FFMPEG_DIR 指向包含 ffmpeg 和 ffprobe 的目录并重启后端。")


def ffmpeg_directory() -> Path:
    configured = os.environ.get("VIDEODREAM_FFMPEG_DIR")
    if configured:
        return Path(configured).expanduser()
    locations = [Path(found).parent for name in ("ffmpeg", "ffprobe") if (found := shutil.which(name))]
    if sys.platform == "win32":
        shared = Path(__file__).resolve().parents[3] / "dev-infra/tools/media/ffmpeg/binaries/bin"
        candidates = (shared, Path(r"C:\softWare\environment\ffmpeg"))
    elif sys.platform == "darwin":
        candidates = (Path("/opt/homebrew/bin"), Path("/usr/local/bin"))
    else:
        candidates = (Path("/usr/bin"), Path("/usr/local/bin"))
    partial = None
    for directory in dict.fromkeys([*locations, *candidates]):
        missing = missing_media_tools(directory)
        if not missing:
            return directory
        if len(missing) == 1 and partial is None:
            partial = directory
    return partial or (locations[0] if locations else candidates[0])


def node_executable() -> Path | None:
    configured = os.environ.get("VIDEODREAM_NODE_EXE")
    if configured:
        return Path(configured).expanduser()
    location = shutil.which("node")
    if location:
        return Path(location)
    legacy = Path(r"C:\softWare\environment\nodejs\node.exe")
    if sys.platform == "win32" and legacy.is_file():
        return legacy
    return None


def browser_executable() -> Path | None:
    configured = os.environ.get("VIDEODREAM_BROWSER_EXE")
    if configured:
        return Path(configured).expanduser()
    candidates = []
    if sys.platform == "win32":
        local = Path(os.environ.get("LOCALAPPDATA", Path.home() / "AppData" / "Local"))
        program_files = Path(os.environ.get("PROGRAMFILES", r"C:\Program Files"))
        program_files_x86 = Path(os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"))
        for directory in (local, program_files, program_files_x86):
            candidates.extend((directory / "Google/Chrome/Application/chrome.exe",
                               directory / "Microsoft/Edge/Application/msedge.exe"))
        candidates.append(Path(r"C:\Program Files (x86)\Microsoft\EdgeCore\126.0.2592.113\msedge.exe"))
    elif sys.platform == "darwin":
        for directory in (Path("/Applications"), Path.home() / "Applications"):
            candidates.extend((directory / "Google Chrome.app/Contents/MacOS/Google Chrome",
                               directory / "Microsoft Edge.app/Contents/MacOS/Microsoft Edge"))
    for candidate in candidates:
        if candidate.is_file():
            return candidate
    for name in ("chrome", "msedge", "google-chrome", "chromium", "chromium-browser"):
        location = shutil.which(name)
        if location:
            return Path(location)
    return None
