"""Environment health check and automatic FFmpeg provisioning for clean machines."""

from __future__ import annotations

import importlib.util
import json
import shutil
import threading
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

import config as _cfg
from config import BIN_DIR, DATA_ROOT, IS_FROZEN, download_file_atomic, refresh_ffmpeg_paths
from version import APP_VERSION

FFMPEG_DIR = BIN_DIR / "ffmpeg"
FFMPEG_RELEASES_API = "https://api.github.com/repos/BtbN/FFmpeg-Builds/releases/latest"
FFMPEG_FALLBACK_URL = "https://www.gyan.dev/ffmpeg/builds/ffmpeg-release-essentials.zip"

_FFMPEG_LOCK = threading.Lock()
_FFMPEG_STATE: dict[str, Any] = {
    "installing": False,
    "progress": "",
    "percent": 0,
    "error": "",
}


def _set_ffmpeg_state(
    *,
    installing: bool | None = None,
    progress: str | None = None,
    percent: int | None = None,
    error: str | None = None,
) -> None:
    with _FFMPEG_LOCK:
        if installing is not None:
            _FFMPEG_STATE["installing"] = installing
        if progress is not None:
            _FFMPEG_STATE["progress"] = progress
        if percent is not None:
            _FFMPEG_STATE["percent"] = max(0, min(100, int(percent)))
        if error is not None:
            _FFMPEG_STATE["error"] = error


def _is_executable_available(resolved: str) -> bool:
    p = Path(resolved)
    if p.exists() and p.is_file():
        return True
    return shutil.which(resolved) is not None


def _is_tool_available(binary_name: str, python_module: str) -> bool:
    if shutil.which(binary_name) is not None:
        return True
    return importlib.util.find_spec(python_module) is not None


def get_environment_status() -> dict[str, Any]:
    """Returns diagnostic availability of runtime tools and install state."""
    refresh_ffmpeg_paths()
    ffmpeg_ok = _is_executable_available(_cfg.FFMPEG_BIN)
    ffprobe_ok = _is_executable_available(_cfg.FFPROBE_BIN)
    streamlink_ok = _is_tool_available("streamlink", "streamlink")
    ytdlp_ok = _is_tool_available("yt-dlp", "yt_dlp")
    whisper_ok = importlib.util.find_spec("faster_whisper") is not None

    with _FFMPEG_LOCK:
        ff_state = dict(_FFMPEG_STATE)

    return {
        "app_version": APP_VERSION,
        "is_frozen": IS_FROZEN,
        "data_root": str(DATA_ROOT),
        "ffmpeg_ok": ffmpeg_ok and ffprobe_ok,
        "ffmpeg_path": _cfg.FFMPEG_BIN if ffmpeg_ok else "",
        "ffprobe_path": _cfg.FFPROBE_BIN if ffprobe_ok else "",
        "streamlink_ok": streamlink_ok,
        "ytdlp_ok": ytdlp_ok,
        "whisper_ok": whisper_ok,
        "ffmpeg_install": ff_state,
    }


def _pick_ffmpeg_zip_url() -> tuple[str, str]:
    """Finds Windows x64 GPL static zip from BtbN GitHub Releases with gyan.dev fallback."""
    try:
        req = urllib.request.Request(
            FFMPEG_RELEASES_API,
            headers={"User-Agent": "AutoClipStream/1.0", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            rel = json.loads(resp.read().decode("utf-8"))
        assets = rel.get("assets", [])
        preferred = (
            "ffmpeg-master-latest-win64-gpl.zip",
            "-win64-gpl.zip",
        )
        for suffix in preferred:
            for asset in assets:
                name = str(asset.get("name") or "")
                low = name.lower()
                if low.endswith(".zip") and "shared" not in low and suffix in low:
                    dl = str(asset.get("browser_download_url") or "")
                    if dl:
                        return dl, name
    except Exception:
        pass
    return FFMPEG_FALLBACK_URL, "ffmpeg-release-essentials.zip"


def _execute_ffmpeg_install(on_progress: Callable[[str], None] | None = None) -> None:
    def _log(msg: str) -> None:
        if on_progress:
            on_progress(msg)

    try:
        _set_ffmpeg_state(progress="Consultando build oficial do FFmpeg Windows x64...", percent=4, error="")
        url, filename = _pick_ffmpeg_zip_url()
        _log(f"Baixando {filename}...")
        FFMPEG_DIR.mkdir(parents=True, exist_ok=True)
        zip_path = FFMPEG_DIR / filename

        download_file_atomic(
            url,
            zip_path,
            filename,
            on_progress=_log,
            on_percent=lambda pct, msg: _set_ffmpeg_state(progress=msg, percent=6 + int(pct * 0.78)),
            timeout=90,
        )

        _set_ffmpeg_state(progress="Extraindo ffmpeg.exe e ffprobe.exe...", percent=88)
        _log("Extraindo ffmpeg.exe e ffprobe.exe...")
        extracted_count = 0
        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                base_name = Path(member.filename).name.lower()
                if base_name in ("ffmpeg.exe", "ffprobe.exe"):
                    dest = FFMPEG_DIR / base_name
                    with zf.open(member, "r") as src, dest.open("wb") as dst:
                        shutil.copyfileobj(src, dst)
                    extracted_count += 1
        zip_path.unlink(missing_ok=True)

        refresh_ffmpeg_paths()
        if extracted_count < 2 or not (FFMPEG_DIR / "ffmpeg.exe").exists():
            raise RuntimeError("Não foi possível extrair ffmpeg.exe/ffprobe.exe do pacote.")

        _set_ffmpeg_state(
            installing=False,
            progress="FFmpeg instalado com sucesso!",
            percent=100,
            error="",
        )
        _log(f"FFmpeg instalado em {FFMPEG_DIR}")
    except Exception as exc:
        err_msg = str(exc) or "Erro ao baixar FFmpeg."
        _set_ffmpeg_state(installing=False, progress="", percent=0, error=err_msg)
        _log(f"ERRO ao instalar FFmpeg: {err_msg}")


def start_ffmpeg_install_async(on_progress: Callable[[str], None] | None = None) -> bool:
    """Starts FFmpeg download/extraction in background. Returns False if already running."""
    with _FFMPEG_LOCK:
        if _FFMPEG_STATE["installing"]:
            return False
        _FFMPEG_STATE["installing"] = True
        _FFMPEG_STATE["error"] = ""
        _FFMPEG_STATE["percent"] = 2
        _FFMPEG_STATE["progress"] = "Preparando download do FFmpeg..."

    threading.Thread(
        target=_execute_ffmpeg_install,
        kwargs={"on_progress": on_progress},
        daemon=True,
        name="ffmpeg-setup",
    ).start()
    return True
