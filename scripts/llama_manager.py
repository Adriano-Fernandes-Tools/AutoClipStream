"""Gerenciador integrado e portátil do llama.cpp (llama-server.exe + modelos GGUF).

Elimina a necessidade de o usuário instalar e configurar o Ollama manualmente.
Baixa os binários oficiais do GitHub (CPU ou CUDA conforme o perfil de hardware),
faz download atômico do modelo GGUF recomendado e gerencia o ciclo de vida do
servidor HTTP compatível com OpenAI em http://127.0.0.1:8081.
"""

from __future__ import annotations

import atexit
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path
from typing import Any, Callable

from config import PROJECT_ROOT, SUBPROCESS_FLAGS
from hardware_profile import detect_hardware_profile

LLAMA_BIN_DIR = PROJECT_ROOT / "bin" / "llama"
LLAMA_MODELS_DIR = PROJECT_ROOT / "models" / "gguf"
LLAMA_SERVER_PORT = 8081
LLAMA_SERVER_URL = f"http://127.0.0.1:{LLAMA_SERVER_PORT}"
LLAMA_RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases/latest"

_SERVER_LOCK = threading.Lock()
_SERVER_PROC: subprocess.Popen[str] | None = None


def get_llama_server_exe() -> Path | None:
    """Retorna o caminho de llama-server.exe se já instalado localmente."""
    direct = LLAMA_BIN_DIR / "llama-server.exe"
    if direct.exists():
        return direct
    if LLAMA_BIN_DIR.exists():
        for match in LLAMA_BIN_DIR.rglob("llama-server.exe"):
            return match
    return None


def get_recommended_gguf_path() -> tuple[Path, dict[str, Any]]:
    """Retorna (caminho_local_gguf, metadados_modelo) para o perfil de hardware atual."""
    profile = detect_hardware_profile()
    model_info = profile["recommended"]["llama_model"]
    LLAMA_MODELS_DIR.mkdir(parents=True, exist_ok=True)
    return LLAMA_MODELS_DIR / model_info["filename"], model_info


def is_llama_server_healthy(timeout: float = 2.0) -> bool:
    """Verifica se o llama-server local está respondendo em /health."""
    try:
        req = urllib.request.Request(f"{LLAMA_SERVER_URL}/health", method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status == 200
    except Exception:
        return False


def get_llamacpp_status() -> dict[str, Any]:
    """Retorna o estado completo do runtime llama.cpp e do modelo GGUF."""
    exe = get_llama_server_exe()
    model_path, model_info = get_recommended_gguf_path()
    running = is_llama_server_healthy(timeout=1.5)
    profile = detect_hardware_profile()
    return {
        "installed": exe is not None,
        "exe_path": str(exe) if exe else "",
        "model_installed": model_path.exists() and model_path.stat().st_size > 10_000_000,
        "model_path": str(model_path),
        "model_label": model_info["label"],
        "model_filename": model_info["filename"],
        "backend": profile["recommended"]["llama_backend"],
        "ngl": profile["recommended"]["llama_ngl"],
        "running": running,
        "url": f"{LLAMA_SERVER_URL}/v1",
    }


def _download_file(
    url: str,
    dest_path: Path,
    label: str,
    on_progress: Callable[[str], None] | None = None,
) -> Path:
    """Faz download atômico (.part -> final) reportando progresso percentual."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AutoClipStream/1.0"},
    )
    last_pct = -10
    with urllib.request.urlopen(req, timeout=60) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        downloaded = 0
        with tmp_path.open("wb") as fp:
            while True:
                chunk = resp.read(1024 * 512)
                if not chunk:
                    break
                fp.write(chunk)
                downloaded += len(chunk)
                if total > 0 and on_progress:
                    pct = int((downloaded * 100) / total)
                    if pct >= last_pct + 10:
                        last_pct = pct
                        mb_done = downloaded / (1024 * 1024)
                        mb_tot = total / (1024 * 1024)
                        on_progress(f"Baixando {label}: {pct}% ({mb_done:.1f}/{mb_tot:.1f} MB)")
    os.replace(str(tmp_path), str(dest_path))
    return dest_path


def _pick_llama_release_assets(assets: list[dict[str, Any]], use_cuda: bool) -> list[dict[str, Any]]:
    """Seleciona o ZIP binário do llama.cpp para Windows x64 (CUDA ou CPU)."""
    selected: list[dict[str, Any]] = []
    if use_cuda:
        cuda_zips = [
            a for a in assets
            if a.get("name", "").lower().endswith(".zip")
            and "bin-win-cuda" in a.get("name", "").lower()
            and "x64" in a.get("name", "").lower()
        ]
        # Prefere CUDA 12.4 quando disponível; caso contrário pega o primeiro CUDA win x64
        cuda_12 = [a for a in cuda_zips if "cu12" in a["name"].lower() or "12." in a["name"].lower()]
        main_zip = cuda_12[0] if cuda_12 else (cuda_zips[0] if cuda_zips else None)
        if main_zip:
            selected.append(main_zip)
            # Releases CUDA do llama.cpp às vezes trazem cudart separado
            cudarts = [
                a for a in assets
                if "cudart-llama-bin-win-cuda" in a.get("name", "").lower()
                and "x64" in a.get("name", "").lower()
            ]
            if cudarts:
                selected.append(cudarts[0])
            return selected

    # Fallback CPU (AVX2 x64)
    for pattern in ("bin-win-avx2-x64", "bin-win-cpu-x64", "bin-win-x64"):
        for a in assets:
            name = a.get("name", "").lower()
            if name.endswith(".zip") and pattern in name:
                return [a]
    return []


def install_llama_binary(on_progress: Callable[[str], None] | None = None) -> Path:
    """Baixa e extrai o binário oficial do llama.cpp (CPU ou CUDA) em bin/llama/."""
    existing = get_llama_server_exe()
    if existing is not None:
        return existing

    profile = detect_hardware_profile()
    use_cuda = profile["recommended"]["llama_backend"] == "cuda"
    if on_progress:
        on_progress(f"Consultando release oficial do llama.cpp ({'CUDA' if use_cuda else 'CPU'})...")

    req = urllib.request.Request(
        LLAMA_RELEASES_API,
        headers={"User-Agent": "AutoClipStream/1.0", "Accept": "application/vnd.github+json"},
    )
    with urllib.request.urlopen(req, timeout=20) as resp:
        release = json.loads(resp.read().decode("utf-8"))

    assets = release.get("assets", [])
    chosen = _pick_llama_release_assets(assets, use_cuda=use_cuda)
    if not chosen and use_cuda:
        if on_progress:
            on_progress("Asset CUDA não encontrado nesta release; usando build CPU AVX2...")
        chosen = _pick_llama_release_assets(assets, use_cuda=False)

    if not chosen:
        raise RuntimeError("Não foi possível localizar o binário Windows x64 na release do llama.cpp.")

    LLAMA_BIN_DIR.mkdir(parents=True, exist_ok=True)
    for asset in chosen:
        zip_path = LLAMA_BIN_DIR / asset["name"]
        _download_file(asset["browser_download_url"], zip_path, asset["name"], on_progress=on_progress)
        if on_progress:
            on_progress(f"Extraindo {asset['name']}...")
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(LLAMA_BIN_DIR)
        zip_path.unlink(missing_ok=True)

    exe = get_llama_server_exe()
    if exe is None:
        raise RuntimeError("Arquivo llama-server.exe não encontrado após extração.")
    if on_progress:
        on_progress(f"llama.cpp instalado com sucesso em {exe.parent}")
    return exe


def install_recommended_gguf(on_progress: Callable[[str], None] | None = None) -> Path:
    """Baixa o modelo GGUF recomendado para o perfil de hardware se ainda não existir."""
    model_path, model_info = get_recommended_gguf_path()
    if model_path.exists() and model_path.stat().st_size > 10_000_000:
        return model_path

    url = f"https://huggingface.co/{model_info['repo']}/resolve/main/{model_info['filename']}?download=true"
    if on_progress:
        on_progress(f"Iniciando download do modelo {model_info['label']}...")
    return _download_file(url, model_path, model_info["filename"], on_progress=on_progress)


def ensure_llama_server_running(
    on_progress: Callable[[str], None] | None = None,
    wait_seconds: float = 45.0,
) -> str:
    """Garante que o llama-server.exe esteja rodando e retorna a URL base /v1."""
    if is_llama_server_healthy(timeout=1.5):
        return f"{LLAMA_SERVER_URL}/v1"

    with _SERVER_LOCK:
        global _SERVER_PROC
        if is_llama_server_healthy(timeout=1.5):
            return f"{LLAMA_SERVER_URL}/v1"

        exe = get_llama_server_exe()
        model_path, model_info = get_recommended_gguf_path()
        if exe is None or not model_path.exists():
            raise RuntimeError(
                "llama.cpp ou modelo GGUF ainda não instalados. Clique em 'Instalar / Baixar IA Local' na barra lateral."
            )

        profile = detect_hardware_profile()
        ngl = int(profile["recommended"]["llama_ngl"])
        threads = max(2, int(profile["cpu"]["threads"]) - 2)
        ctx_size = int(model_info.get("ctx_size", 4096))

        cmd = [
            str(exe),
            "-m", str(model_path),
            "--host", "127.0.0.1",
            "--port", str(LLAMA_SERVER_PORT),
            "-c", str(ctx_size),
            "-ngl", str(ngl),
            "-t", str(threads),
        ]
        if on_progress:
            on_progress(f"Iniciando llama-server ({model_info['filename']}, ngl={ngl}, threads={threads})...")

        _SERVER_PROC = subprocess.Popen(
            cmd,
            cwd=str(exe.parent),
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            text=True,
            creationflags=SUBPROCESS_FLAGS,
        )

        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            if _SERVER_PROC.poll() is not None:
                raise RuntimeError(f"llama-server encerrou inesperadamente (código {_SERVER_PROC.returncode}).")
            if is_llama_server_healthy(timeout=1.0):
                return f"{LLAMA_SERVER_URL}/v1"
            time.sleep(0.6)

        raise TimeoutError("llama-server não respondeu ao healthcheck dentro do tempo limite.")


def stop_llama_server() -> None:
    """Encerra o processo llama-server se iniciado pelo AutoClipStream."""
    global _SERVER_PROC
    with _SERVER_LOCK:
        proc = _SERVER_PROC
        _SERVER_PROC = None
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=5)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass


atexit.register(stop_llama_server)
