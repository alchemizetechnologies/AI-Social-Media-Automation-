"""Configured local FFmpeg executable resolution for media validation/import."""
import os
from pathlib import Path
import shutil


class MediaExecutableUnavailable(RuntimeError):
    pass


def resolve_media_executable(tool: str) -> str:
    if tool not in ("ffmpeg", "ffprobe"):
        raise ValueError("Unsupported media executable.")
    variable = "INSTAGRAM_AUTO_SYNC_" + tool.upper() + "_PATH"
    configured = os.getenv(variable)
    if configured:
        candidate = Path(configured).expanduser()
        if not candidate.is_file():
            raise MediaExecutableUnavailable(f"Configured {tool} executable is unavailable.")
        return str(candidate.resolve())
    executable = shutil.which(tool)
    if not executable:
        raise MediaExecutableUnavailable(f"{tool} executable is unavailable.")
    return executable
