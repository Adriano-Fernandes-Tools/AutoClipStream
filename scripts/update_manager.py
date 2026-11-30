"""GitHub Releases self-updater for AutoClipStream.

Follows the ThermoSync update pattern: checks GitHub Releases against APP_VERSION,
downloads the Windows installer atomically, and launches a detached batch script that
waits for the app to exit before running silent installation and relaunching.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Callable

from config import IS_FROZEN, SUBPROCESS_FLAGS, download_file_atomic
from version import APP_NAME, APP_VERSION, GITHUB_OWNER, GITHUB_REPO

RELEASES_LATEST_URL = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases/latest"
RELEASES_LIST_URL = f"https://api.github.com/repos/{GITHUB_OWNER}/{GITHUB_REPO}/releases?per_page=5"
RELEASES_HTML_URL = f"https://github.com/{GITHUB_OWNER}/{GITHUB_REPO}/releases"

CHECK_CACHE_TTL_SEC = 600.0

_STATE_LOCK = threading.Lock()
_UPDATE_STATE: dict[str, Any] = {
    "updating": False,
    "restarting": False,
    "progress": "",
    "percent": 0,
    "error": "",
}
_LAST_CHECK: dict[str, Any] = {
    "ts": 0.0,
    "result": None,
}


def _set_update_state(
    *,
    updating: bool | None = None,
    restarting: bool | None = None,
    progress: str | None = None,
    percent: int | None = None,
    error: str | None = None,
) -> None:
    with _STATE_LOCK:
        if updating is not None:
            _UPDATE_STATE["updating"] = updating
        if restarting is not None:
            _UPDATE_STATE["restarting"] = restarting
        if progress is not None:
            _UPDATE_STATE["progress"] = progress
        if percent is not None:
            _UPDATE_STATE["percent"] = max(0, min(100, int(percent)))
        if error is not None:
            _UPDATE_STATE["error"] = error


def get_update_status() -> dict[str, Any]:
    """Returns current background update progress and last cached check result."""
    with _STATE_LOCK:
        state = dict(_UPDATE_STATE)
        cached = dict(_LAST_CHECK["result"]) if _LAST_CHECK["result"] else None
    return {
        "current_version": f"v{APP_VERSION}",
        "is_frozen": IS_FROZEN,
        **state,
        "last_check": cached,
    }


def _parse_version_tuple(raw: str) -> tuple[int, ...] | None:
    clean = (raw or "").strip().lstrip("vV")
    m = re.search(r"(\d+(?:\.\d+)+)", clean)
    if not m:
        return None
    try:
        return tuple(int(p) for p in m.group(1).split("."))
    except ValueError:
        return None


def _is_remote_newer(remote_str: str, current_str: str) -> bool:
    try:
        from packaging.version import Version

        return Version(remote_str.lstrip("vV")) > Version(current_str.lstrip("vV"))
    except Exception:
        r_tup = _parse_version_tuple(remote_str)
        c_tup = _parse_version_tuple(current_str)
        if r_tup is None or c_tup is None:
            return False
        max_len = max(len(r_tup), len(c_tup))
        r_pad = r_tup + (0,) * (max_len - len(r_tup))
        c_pad = c_tup + (0,) * (max_len - len(c_tup))
        return r_pad > c_pad


def _extract_remote_version(release: dict[str, Any]) -> str | None:
    tag_name = str(release.get("tag_name") or "").strip()
    if _parse_version_tuple(tag_name) is not None:
        return tag_name.lstrip("vV")

    title = str(release.get("name") or "")
    body = str(release.get("body") or "")
    m = re.search(
        r"(?:vers[aã]o(?:\s+mais\s+recente)?\s*[:\-]?\s*v?|v)\s*(\d+\.\d+(?:\.\d+)?)",
        f"{title}\n{body}",
        re.IGNORECASE,
    )
    return m.group(1) if m else None


def _pick_release_asset(assets: list[dict[str, Any]]) -> tuple[str, str, int]:
    """Selects the preferred Windows installer asset (or zip/exe fallback) from release assets."""
    if not assets:
        return "", "", 0

    def _info(asset: dict[str, Any]) -> tuple[str, str, int]:
        return (
            str(asset.get("name") or ""),
            str(asset.get("browser_download_url") or ""),
            int(asset.get("size") or 0),
        )

    priorities = (
        lambda n: n.endswith(".exe") and ("setup" in n or "installer" in n),
        lambda n: n.endswith(".msi"),
        lambda n: n.endswith(".exe"),
        lambda n: n.endswith(".zip") and "win" in n,
    )
    for pred in priorities:
        for asset in assets:
            name = str(asset.get("name") or "").lower()
            if pred(name) and asset.get("browser_download_url"):
                return _info(asset)
    return "", "", 0


def _fetch_latest_release_web() -> dict[str, Any] | None:
    """Fallback without REST API quota: resolves /releases/latest redirect and expanded_assets."""
    headers = {"User-Agent": f"{APP_NAME}/{APP_VERSION}"}
    req = urllib.request.Request(f"{RELEASES_HTML_URL}/latest", headers=headers)
    with urllib.request.urlopen(req, timeout=15) as resp:
        final_url = resp.geturl()
        html = resp.read().decode("utf-8", errors="replace")

    tag = final_url.rstrip("/").split("/")[-1]
    if not tag or tag == "releases":
        return None

    title_m = re.search(r"<title>(.*?)</title>", html, re.S)
    page_title = title_m.group(1).strip() if title_m else tag
    clean_title = re.sub(r"^\s*Release\s+", "", page_title).split("·")[0].strip()

    exp_url = f"{RELEASES_HTML_URL}/expanded_assets/{tag}"
    exp_req = urllib.request.Request(exp_url, headers=headers)
    with urllib.request.urlopen(exp_req, timeout=15) as exp_resp:
        exp_html = exp_resp.read().decode("utf-8", errors="replace")

    hrefs = re.findall(
        rf'href="(/{re.escape(GITHUB_OWNER)}/{re.escape(GITHUB_REPO)}/releases/download/[^"]+)"',
        exp_html,
    )
    assets = [
        {
            "name": h.rsplit("/", 1)[-1],
            "browser_download_url": f"https://github.com{h}",
            "size": 0,
        }
        for h in dict.fromkeys(hrefs)
    ]
    return {
        "tag_name": tag,
        "name": clean_title,
        "html_url": final_url,
        "body": "",
        "assets": assets,
    }


def _fetch_latest_release() -> dict[str, Any] | None:
    headers = {
        "User-Agent": f"{APP_NAME}/{APP_VERSION}",
        "Accept": "application/vnd.github+json",
    }
    try:
        req = urllib.request.Request(RELEASES_LATEST_URL, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        if isinstance(data, dict) and data.get("tag_name"):
            return data
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            return _fetch_latest_release_web()
        if exc.code not in (404,):
            raise
    except Exception:
        web_rel = _fetch_latest_release_web()
        if web_rel:
            return web_rel

    try:
        req = urllib.request.Request(RELEASES_LIST_URL, headers=headers)
        with urllib.request.urlopen(req, timeout=15) as resp:
            releases = json.loads(resp.read().decode("utf-8"))
        if isinstance(releases, list):
            for rel in releases:
                if isinstance(rel, dict) and not rel.get("draft") and not rel.get("prerelease"):
                    return rel
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 429):
            return _fetch_latest_release_web()
        raise
    return None


def check_for_update(*, force: bool = False) -> dict[str, Any]:
    """Checks GitHub Releases for a newer version (cached for 10 min unless forced)."""
    now = time.monotonic()
    with _STATE_LOCK:
        cached = _LAST_CHECK["result"]
        if not force and cached is not None and (now - float(_LAST_CHECK["ts"])) < CHECK_CACHE_TTL_SEC:
            return dict(cached)

    base = {
        "ok": True,
        "has_update": False,
        "can_auto_apply": IS_FROZEN,
        "current_version": f"v{APP_VERSION}",
        "remote_version": f"v{APP_VERSION}",
        "asset_name": "",
        "download_url": "",
        "asset_size": 0,
        "release_notes": "",
        "release_url": RELEASES_HTML_URL,
        "error": "",
    }

    try:
        release = _fetch_latest_release()
        if not release:
            base["release_notes"] = "Nenhuma release publicada ainda no repositório."
            with _STATE_LOCK:
                _LAST_CHECK["ts"] = now
                _LAST_CHECK["result"] = dict(base)
            return base

        remote_ver = _extract_remote_version(release)
        release_url = str(release.get("html_url") or RELEASES_HTML_URL)
        notes = str(release.get("body") or "")
        assets = release.get("assets") or []
        asset_name, dl_url, asset_size = _pick_release_asset(assets)

        if not remote_ver:
            base["remote_version"] = str(release.get("tag_name") or "N/A")
            base["release_url"] = release_url
            base["release_notes"] = notes
        else:
            is_newer = _is_remote_newer(remote_ver, APP_VERSION)
            base.update(
                {
                    "has_update": bool(is_newer),
                    "remote_version": f"v{remote_ver}",
                    "asset_name": asset_name,
                    "download_url": dl_url,
                    "asset_size": asset_size,
                    "release_notes": notes,
                    "release_url": release_url,
                }
            )

        with _STATE_LOCK:
            _LAST_CHECK["ts"] = now
            _LAST_CHECK["result"] = dict(base)
        return base
    except Exception as exc:
        base["ok"] = False
        base["error"] = str(exc) or "Falha ao consultar atualizações."
        return base


def _execute_update(
    download_url: str,
    on_progress: Callable[[str], None] | None,
    on_shutdown: Callable[[], None] | None,
) -> None:
    def _log(msg: str) -> None:
        if on_progress:
            on_progress(msg)

    try:
        if not IS_FROZEN:
            raise RuntimeError(
                "Auto-atualização direta só se aplica à versão instalada (.exe). "
                "Baixe a release manualmente ou execute git pull."
            )

        if not download_url:
            check = check_for_update(force=True)
            if not check.get("has_update") or not check.get("download_url"):
                raise RuntimeError("Nenhum instalador de atualização disponível nesta release.")
            download_url = str(check["download_url"])

        if not download_url.lower().endswith(".exe"):
            raise RuntimeError(
                "O ativo encontrado nesta release não é um instalador Windows (.exe)."
            )

        temp_dir = Path(tempfile.gettempdir()) / f"{APP_NAME}_Update"
        temp_dir.mkdir(parents=True, exist_ok=True)
        setup_path = temp_dir / f"{APP_NAME}-Setup-Update.exe"

        _set_update_state(progress="Baixando atualização...", percent=4, error="")
        _log("Iniciando download da atualização do AutoClipStream...")

        download_file_atomic(
            download_url,
            setup_path,
            "AutoClipStream-Setup.exe",
            on_progress=_log,
            on_percent=lambda pct, msg: _set_update_state(progress=msg, percent=4 + int(pct * 0.86)),
            timeout=120,
        )

        # Basic Windows PE executable validation (size + MZ magic header)
        if not setup_path.exists() or setup_path.stat().st_size < 1_000_000:
            raise RuntimeError("Arquivo de atualização corrompido ou incompleto.")
        with setup_path.open("rb") as fp:
            if fp.read(2) != b"MZ":
                raise RuntimeError("Arquivo baixado não é um executável Windows válido.")

        current_exe = Path(sys.executable).resolve()
        current_pid = os.getpid()
        cmd_script = temp_dir / "apply_update.cmd"
        cmd_content = (
            "@echo off\n"
            "chcp 65001 > nul\n"
            f'set "PID={current_pid}"\n'
            "set /a TRIES=0\n"
            ":wait_exit\n"
            'tasklist /FI "PID eq %PID%" 2>nul | find "%PID%" >nul\n'
            "if not errorlevel 1 (\n"
            "  set /a TRIES+=1\n"
            "  if %TRIES% lss 25 (\n"
            "    timeout /t 1 /nobreak > nul\n"
            "    goto wait_exit\n"
            "  )\n"
            ")\n"
            f'"{setup_path}" /VERYSILENT /SUPPRESSMSGBOXES /NORESTART /SP-\n'
            f'if exist "{current_exe}" start "" "{current_exe}" --open-app\n'
            f'del /f /q "{setup_path}" > nul 2>&1\n'
            'del "%~f0"\n'
        )
        cmd_script.write_text(cmd_content, encoding="utf-8")

        _set_update_state(updating=True, restarting=True, progress="Reiniciando para concluir...", percent=100, error="")
        _log("Executando instalador silencioso e encerrando instância atual...")

        # Do not combine DETACHED_PROCESS with CREATE_NO_WINDOW; CREATE_NO_WINDOW keeps cmd hidden.
        hidden_flags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | SUBPROCESS_FLAGS
        subprocess.Popen(
            ["cmd.exe", "/c", str(cmd_script)],
            creationflags=hidden_flags,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
        )

        if on_shutdown:
            on_shutdown()
    except Exception as exc:
        err = str(exc) or "Falha ao aplicar atualização."
        _set_update_state(updating=False, restarting=False, progress="", percent=0, error=err)
        _log(f"ERRO na atualização: {err}")


def start_update_async(
    download_url: str = "",
    on_progress: Callable[[str], None] | None = None,
    on_shutdown: Callable[[], None] | None = None,
) -> bool:
    """Starts update download and handoff script in background."""
    with _STATE_LOCK:
        if _UPDATE_STATE["updating"]:
            return False
        _UPDATE_STATE["updating"] = True
        _UPDATE_STATE["restarting"] = False
        _UPDATE_STATE["error"] = ""
        _UPDATE_STATE["percent"] = 2
        _UPDATE_STATE["progress"] = "Preparando atualização..."

    threading.Thread(
        target=_execute_update,
        args=(download_url, on_progress, on_shutdown),
        daemon=True,
        name="app-updater",
    ).start()
    return True
