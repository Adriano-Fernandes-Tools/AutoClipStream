"""Environment health check and automatic FFmpeg provisioning for clean machines."""

from __future__ import annotations

import importlib.util
import json
import os
import re
import shutil
import subprocess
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


_STABLE_ASSET_RE = re.compile(r"^ffmpeg-n(\d+)\.(\d+)-latest-win64-gpl-[\d.]+\.zip$", re.IGNORECASE)
_BUILD_MARKER = FFMPEG_DIR / "build.txt"


def _pick_ffmpeg_candidates() -> list[tuple[str, str]]:
    """Lista builds ESTÁVEIS (nX.Y) do BtbN, da mais nova para a mais antiga, + fallback gyan.dev.

    A build "master" é evitada de propósito: ela acompanha os headers NVENC mais novos e
    exige drivers NVIDIA recém-lançados (ex.: NVENC API 13.1), derrubando o corte para CPU.
    """
    candidates: list[tuple[tuple[int, int], str, str]] = []
    try:
        req = urllib.request.Request(
            FFMPEG_RELEASES_API,
            headers={"User-Agent": "AutoClipStream/1.0", "Accept": "application/vnd.github+json"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            rel = json.loads(resp.read().decode("utf-8"))
        for asset in rel.get("assets", []):
            name = str(asset.get("name") or "")
            m = _STABLE_ASSET_RE.match(name)
            dl = str(asset.get("browser_download_url") or "")
            if m and dl:
                candidates.append(((int(m.group(1)), int(m.group(2))), dl, name))
    except Exception:
        pass
    candidates.sort(key=lambda c: c[0], reverse=True)
    out = [(dl, name) for _, dl, name in candidates]
    out.append((FFMPEG_FALLBACK_URL, "ffmpeg-release-essentials.zip"))
    return out


def _has_nvidia_gpu() -> bool:
    return shutil.which("nvidia-smi") is not None


def probe_nvenc(ffmpeg_bin: str | None = None) -> tuple[bool, str]:
    """Faz um encode minúsculo com h264_nvenc. Retorna (ok, mensagem de erro)."""
    exe = ffmpeg_bin or _cfg.FFMPEG_BIN
    try:
        res = subprocess.run(
            [
                exe, "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "color=c=black:s=256x256:d=0.2",
                "-c:v", "h264_nvenc", "-f", "null", "-",
            ],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return res.returncode == 0, (res.stderr or "").strip()
    except Exception as exc:
        return False, str(exc)


def _installed_is_master_build() -> bool:
    """True se o ffmpeg gerenciado pelo app (bin/ffmpeg) é uma build master/nightly (versão 'N-...')."""
    exe = FFMPEG_DIR / "ffmpeg.exe"
    if not exe.exists():
        return False
    try:
        res = subprocess.run(
            [str(exe), "-hide_banner", "-version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        first = (res.stdout or "").splitlines()[0] if res.stdout else ""
        return first.startswith("ffmpeg version N-")
    except Exception:
        return False


def maybe_upgrade_ffmpeg_to_stable(on_progress: Callable[[str], None] | None = None) -> bool:
    """Troca uma build master já instalada pela estável quando o NVENC dela não funciona.

    Só age se há GPU NVIDIA e o NVENC da build atual falha; assim não baixa nada à toa.
    """
    if not _has_nvidia_gpu() or not _installed_is_master_build():
        return False
    ok, _ = probe_nvenc(str(FFMPEG_DIR / "ffmpeg.exe"))
    if ok:
        return False
    if on_progress:
        on_progress("FFmpeg atual (build master) não consegue usar o NVENC da GPU. Instalando build estável...")
    return start_ffmpeg_install_async(on_progress=on_progress)


def _extract_ffmpeg(zip_path: Path) -> int:
    extracted_count = 0
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            base_name = Path(member.filename).name.lower()
            if base_name in ("ffmpeg.exe", "ffprobe.exe"):
                dest = FFMPEG_DIR / base_name
                tmp = dest.with_suffix(".exe.new")
                with zf.open(member, "r") as src, tmp.open("wb") as dst:
                    shutil.copyfileobj(src, dst)
                os.replace(tmp, dest)
                extracted_count += 1
    return extracted_count


def _execute_ffmpeg_install(on_progress: Callable[[str], None] | None = None) -> None:
    def _log(msg: str) -> None:
        if on_progress:
            on_progress(msg)

    try:
        _set_ffmpeg_state(progress="Consultando build estável do FFmpeg Windows x64...", percent=4, error="")
        candidates = _pick_ffmpeg_candidates()
        check_nvenc = _has_nvidia_gpu()
        FFMPEG_DIR.mkdir(parents=True, exist_ok=True)

        installed_name = ""
        for idx, (url, filename) in enumerate(candidates):
            is_last = idx == len(candidates) - 1
            _log(f"Baixando {filename}...")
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
            extracted_count = _extract_ffmpeg(zip_path)
            zip_path.unlink(missing_ok=True)

            refresh_ffmpeg_paths()
            if extracted_count < 2 or not (FFMPEG_DIR / "ffmpeg.exe").exists():
                raise RuntimeError("Não foi possível extrair ffmpeg.exe/ffprobe.exe do pacote.")
            installed_name = filename

            if not check_nvenc:
                break
            _set_ffmpeg_state(progress="Testando aceleração NVENC da GPU...", percent=94)
            ok, err = probe_nvenc(str(FFMPEG_DIR / "ffmpeg.exe"))
            if ok:
                _log("NVENC (GPU NVIDIA) funcionando com esta build.")
                break
            needs_older = "nvenc api version" in err.lower()
            if needs_older and not is_last:
                _log(f"{filename}: NVENC exige driver mais novo ({err[:160]}). Tentando build anterior...")
                continue
            _log(
                "[AVISO] NVENC indisponível com o driver atual; os cortes vão usar CPU (libx264). "
                f"Atualize o driver NVIDIA para usar a GPU. Detalhe: {err[:160]}"
            )
            break

        try:
            _BUILD_MARKER.write_text(installed_name, encoding="utf-8")
        except OSError:
            pass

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
