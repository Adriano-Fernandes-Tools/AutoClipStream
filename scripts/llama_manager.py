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

from config import BIN_DIR, MODELS_DIR, SUBPROCESS_FLAGS, download_file_atomic
from hardware_profile import detect_hardware_profile

LLAMA_BIN_DIR = BIN_DIR / "llama"
LLAMA_MODELS_DIR = MODELS_DIR / "gguf"
LLAMA_SERVER_PORT = 8081
LLAMA_SERVER_URL = f"http://127.0.0.1:{LLAMA_SERVER_PORT}"
LLAMA_RELEASES_API = "https://api.github.com/repos/ggml-org/llama.cpp/releases?per_page=10"

_SERVER_LOCK = threading.Lock()
_SERVER_PROC: subprocess.Popen[str] | None = None

# Descarrega o modelo (encerra o llama-server iniciado pelo app) depois de um tempo sem uso.
DEFAULT_IDLE_UNLOAD_MINUTES = 10
_LAST_USE = 0.0
_BUSY = 0
_USAGE_LOCK = threading.Lock()
_IDLE_THREAD: threading.Thread | None = None
_ON_UNLOAD: Callable[[str], None] | None = None
_KEEP_ALIVE: Callable[[], bool] | None = None

_INSTALL_LOCK = threading.Lock()
_INSTALL_STATE: dict[str, Any] = {
    "installing": False,
    "progress": "",
    "percent": 0,
    "error": "",
}


def _set_install_state(
    *,
    installing: bool | None = None,
    progress: str | None = None,
    percent: int | None = None,
    error: str | None = None,
) -> None:
    """Atualiza de forma thread-safe o estado do setup do llama.cpp."""
    with _INSTALL_LOCK:
        if installing is not None:
            _INSTALL_STATE["installing"] = installing
        if progress is not None:
            _INSTALL_STATE["progress"] = progress
        if percent is not None:
            _INSTALL_STATE["percent"] = max(0, min(100, int(percent)))
        if error is not None:
            _INSTALL_STATE["error"] = error


def get_install_state() -> dict[str, Any]:
    """Retorna uma cópia do estado atual de instalação."""
    with _INSTALL_LOCK:
        return dict(_INSTALL_STATE)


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
    inst = get_install_state()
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
        "installing": inst["installing"],
        "progress": inst["progress"],
        "percent": inst["percent"],
        "error": inst["error"],
    }


def _download_file(
    url: str,
    dest_path: Path,
    label: str,
    on_progress: Callable[[str], None] | None = None,
    on_percent: Callable[[int, str], None] | None = None,
) -> Path:
    """Faz download atômico (.part -> final) reportando progresso percentual."""
    return download_file_atomic(
        url,
        dest_path,
        label,
        on_progress=on_progress,
        on_percent=on_percent,
    )


def _pick_llama_release_assets(assets: list[dict[str, Any]], use_cuda: bool) -> list[dict[str, Any]]:
    """Seleciona o ZIP binário do llama.cpp para Windows x64 (CUDA ou CPU).

    Esquema de nomes atual (ggml-org/llama.cpp, tags bNNNN):
      CPU:  llama-bNNNN-bin-win-cpu-x64.zip
      CUDA: llama-bNNNN-bin-win-cuda-12.4-x64.zip  +  cudart-llama-bin-win-cuda-12.4-x64.zip
    """
    if use_cuda:
        # Prefere CUDA 12.x; qualquer win-cuda-xx.x-x64 serve como fallback
        cuda_zips = [
            a for a in assets
            if a.get("name", "").lower().endswith(".zip")
            and "bin-win-cuda-" in a.get("name", "").lower()
            and "x64" in a.get("name", "").lower()
            and not a.get("name", "").lower().startswith("cudart-")
        ]
        cuda_12 = [a for a in cuda_zips if "-cuda-12." in a["name"].lower()]
        main_zip = cuda_12[0] if cuda_12 else (cuda_zips[0] if cuda_zips else None)
        if main_zip:
            # cudart companion que casa com a versão CUDA do main_zip escolhido (ex: -cuda-12.4-)
            import re

            m = re.search(r"-cuda-(\d+\.\d+)-", main_zip["name"].lower())
            cuda_tag = f"-cuda-{m.group(1)}-" if m else ""
            cudart_zips = [
                a for a in assets
                if a.get("name", "").lower().startswith("cudart-llama-bin-win-cuda-")
                and "x64" in a.get("name", "").lower()
                and (not cuda_tag or cuda_tag in a["name"].lower())
            ]
            return [main_zip] + (cudart_zips[:1] if cudart_zips else [])

    # CPU: bin-win-cpu-x64 (esquema novo) ou padrões legacy por compatibilidade
    for pattern in ("bin-win-cpu-x64", "bin-win-avx2-x64", "bin-win-x64"):
        for a in assets:
            name = a.get("name", "").lower()
            if name.endswith(".zip") and pattern in name and "cudart" not in name:
                return [a]
    return []


def _fetch_llama_releases_web(max_tags: int = 3) -> list[dict[str, Any]]:
    """Fallback sem rate-limit da API REST: lê tags bNNNN e expanded_assets do GitHub."""
    import re

    headers = {"User-Agent": "AutoClipStream/1.0"}
    req = urllib.request.Request("https://github.com/ggml-org/llama.cpp/releases", headers=headers)
    with urllib.request.urlopen(req, timeout=20) as resp:
        html = resp.read().decode("utf-8", errors="replace")

    tags = list(dict.fromkeys(re.findall(r"/ggml-org/llama\.cpp/releases/tag/(b\d+)", html)))
    releases: list[dict[str, Any]] = []
    for tag in tags[:max_tags]:
        exp_url = f"https://github.com/ggml-org/llama.cpp/releases/expanded_assets/{tag}"
        exp_req = urllib.request.Request(exp_url, headers=headers)
        with urllib.request.urlopen(exp_req, timeout=20) as exp_resp:
            exp_html = exp_resp.read().decode("utf-8", errors="replace")
        hrefs = re.findall(r'href="(/ggml-org/llama\.cpp/releases/download/[^"]+\.zip)"', exp_html)
        assets = [
            {"name": h.rsplit("/", 1)[-1], "browser_download_url": f"https://github.com{h}"}
            for h in dict.fromkeys(hrefs)
        ]
        if assets:
            releases.append({"tag_name": tag, "assets": assets})
    return releases


def _fetch_llama_releases() -> list[dict[str, Any]]:
    """Consulta releases do llama.cpp na API oficial com fallback web em caso de rate limit."""
    req = urllib.request.Request(
        LLAMA_RELEASES_API,
        headers={"User-Agent": "AutoClipStream/1.0", "Accept": "application/vnd.github+json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            releases = json.loads(resp.read().decode("utf-8"))
        if isinstance(releases, dict):
            return [releases]
        if isinstance(releases, list) and releases:
            return releases
    except urllib.error.HTTPError as exc:
        if exc.code not in (403, 429):
            raise
    except Exception:
        pass
    return _fetch_llama_releases_web()


def install_llama_binary(on_progress: Callable[[str], None] | None = None) -> Path:
    """Baixa e extrai o binário oficial do llama.cpp (CPU ou CUDA) em bin/llama/."""
    existing = get_llama_server_exe()
    if existing is not None:
        return existing

    def _progress(msg: str, pct: int | None = None) -> None:
        _set_install_state(progress=msg, percent=pct)
        if on_progress:
            on_progress(msg)

    profile = detect_hardware_profile()
    use_cuda = profile["recommended"]["llama_backend"] == "cuda"
    _progress(f"Consultando release oficial do llama.cpp ({'CUDA' if use_cuda else 'CPU'})...", 2)

    releases = _fetch_llama_releases()

    chosen: list[dict[str, Any]] = []
    for release in releases:
        assets = release.get("assets", [])
        chosen = _pick_llama_release_assets(assets, use_cuda=use_cuda)
        if not chosen and use_cuda:
            chosen = _pick_llama_release_assets(assets, use_cuda=False)
            if chosen:
                _progress("Asset CUDA não encontrado; usando build CPU AVX2...", 4)
        if chosen:
            break

    if not chosen:
        raise RuntimeError(
            "Não foi possível localizar o binário Windows x64 nas releases recentes do llama.cpp."
        )

    LLAMA_BIN_DIR.mkdir(parents=True, exist_ok=True)
    for asset in chosen:
        zip_path = LLAMA_BIN_DIR / asset["name"]
        _download_file(
            asset["browser_download_url"],
            zip_path,
            asset["name"],
            on_progress=lambda m: _progress(m),
            on_percent=lambda pct, m: _set_install_state(progress=m, percent=5 + int(pct * 0.12)),
        )
        _progress(f"Extraindo {asset['name']}...", 18)
        with zipfile.ZipFile(zip_path, "r") as zf:
            zf.extractall(LLAMA_BIN_DIR)
        zip_path.unlink(missing_ok=True)

    exe = get_llama_server_exe()
    if exe is None:
        raise RuntimeError("Arquivo llama-server.exe não encontrado após extração.")
    _progress(f"llama.cpp instalado com sucesso em {exe.parent}", 20)
    return exe


def install_recommended_gguf(on_progress: Callable[[str], None] | None = None) -> Path:
    """Baixa o modelo GGUF recomendado para o perfil de hardware se ainda não existir."""
    model_path, model_info = get_recommended_gguf_path()
    if model_path.exists() and model_path.stat().st_size > 10_000_000:
        return model_path

    url = f"https://huggingface.co/{model_info['repo']}/resolve/main/{model_info['filename']}?download=true"
    msg_start = f"Iniciando download do modelo {model_info['label']}..."
    _set_install_state(progress=msg_start, percent=22)
    if on_progress:
        on_progress(msg_start)

    return _download_file(
        url,
        model_path,
        model_info["filename"],
        on_progress=on_progress,
        on_percent=lambda pct, m: _set_install_state(progress=m, percent=22 + int(pct * 0.72)),
    )


def _execute_llamacpp_setup(on_progress: Callable[[str], None] | None = None) -> None:
    """Worker interno do setup completo do llama.cpp."""
    def _log(msg: str) -> None:
        if on_progress:
            on_progress(msg)

    try:
        install_llama_binary(on_progress=_log)
        install_recommended_gguf(on_progress=_log)
        _set_install_state(progress="Iniciando servidor local llama.cpp...", percent=95)
        ensure_llama_server_running(on_progress=_log)
        _set_install_state(
            installing=False,
            progress="IA Local integrada (llama.cpp) pronta para uso!",
            percent=100,
            error="",
        )
        _log("IA Local integrada (llama.cpp) pronta para uso!")
    except Exception as exc:
        err_msg = str(exc) or "Erro desconhecido no setup do llama.cpp."
        _set_install_state(installing=False, progress="", percent=0, error=err_msg)
        _log(f"ERRO no setup llama.cpp: {err_msg}")


def run_llamacpp_setup(on_progress: Callable[[str], None] | None = None) -> bool:
    """Executa instalação completa de forma síncrona. Retorna False se já estiver rodando."""
    with _INSTALL_LOCK:
        if _INSTALL_STATE["installing"]:
            return False
        _INSTALL_STATE["installing"] = True
        _INSTALL_STATE["error"] = ""
        _INSTALL_STATE["percent"] = 2
        _INSTALL_STATE["progress"] = "Preparando instalação da IA integrada..."
    _execute_llamacpp_setup(on_progress=on_progress)
    return True


def start_llamacpp_setup_async(on_progress: Callable[[str], None] | None = None) -> bool:
    """Agenda instalação em thread background garantindo installing=True antes de retornar."""
    with _INSTALL_LOCK:
        if _INSTALL_STATE["installing"]:
            return False
        _INSTALL_STATE["installing"] = True
        _INSTALL_STATE["error"] = ""
        _INSTALL_STATE["percent"] = 2
        _INSTALL_STATE["progress"] = "Preparando instalação da IA integrada..."
    threading.Thread(
        target=_execute_llamacpp_setup,
        kwargs={"on_progress": on_progress},
        daemon=True,
        name="llamacpp-setup",
    ).start()
    return True


def ensure_llama_server_running(
    on_progress: Callable[[str], None] | None = None,
    wait_seconds: float = 45.0,
) -> str:
    """Garante que o llama-server.exe esteja rodando e retorna a URL base /v1."""
    touch_llama_usage()
    if is_llama_server_healthy(timeout=1.5):
        return f"{LLAMA_SERVER_URL}/v1"

    with _SERVER_LOCK:
        global _SERVER_PROC
        if is_llama_server_healthy(timeout=1.5):
            return f"{LLAMA_SERVER_URL}/v1"
        _start_idle_watcher()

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


def touch_llama_usage() -> None:
    """Marca que a IA local acabou de ser usada (zera o contador de ociosidade)."""
    global _LAST_USE
    with _USAGE_LOCK:
        _LAST_USE = time.time()


class llama_busy:
    """Contexto que impede o descarregamento enquanto uma requisição à IA está em andamento."""

    def __enter__(self) -> "llama_busy":
        global _BUSY
        with _USAGE_LOCK:
            _BUSY += 1
        touch_llama_usage()
        return self

    def __exit__(self, *_exc: Any) -> None:
        global _BUSY
        with _USAGE_LOCK:
            _BUSY = max(0, _BUSY - 1)
        touch_llama_usage()


def set_unload_callback(cb: Callable[[str], None] | None) -> None:
    """Função chamada (com uma mensagem) quando a IA é descarregada por ociosidade."""
    global _ON_UNLOAD
    _ON_UNLOAD = cb


def set_keep_alive_check(fn: Callable[[], bool] | None) -> None:
    """Função que diz se a IA deve continuar carregada mesmo ociosa (ex.: canal gravando
    com cortes automáticos — o próximo bloco vai precisar dela)."""
    global _KEEP_ALIVE
    _KEEP_ALIVE = fn


def _keep_alive() -> bool:
    if _KEEP_ALIVE is None:
        return False
    try:
        return bool(_KEEP_ALIVE())
    except Exception:
        return False


def get_idle_unload_minutes() -> int:
    """Minutos sem uso antes de descarregar (padroes.ia_descarregar_minutos; 0 = nunca)."""
    try:
        from config import load_channels_config

        raw = load_channels_config().get("padroes", {}).get("ia_descarregar_minutos", DEFAULT_IDLE_UNLOAD_MINUTES)
        return max(0, int(raw))
    except Exception:
        return DEFAULT_IDLE_UNLOAD_MINUTES


def _start_idle_watcher() -> None:
    global _IDLE_THREAD
    if _IDLE_THREAD is not None and _IDLE_THREAD.is_alive():
        return
    _IDLE_THREAD = threading.Thread(target=_idle_loop, name="llama-idle-unload", daemon=True)
    _IDLE_THREAD.start()


def _idle_loop() -> None:
    while True:
        time.sleep(20)
        proc = _SERVER_PROC
        if proc is None or proc.poll() is not None:
            return  # servidor parado: o watcher sobe de novo no próximo start
        minutes = get_idle_unload_minutes()
        if minutes <= 0:
            continue
        if _keep_alive():
            touch_llama_usage()  # a contagem recomeça quando a gravação parar
            continue
        with _USAGE_LOCK:
            idle = time.time() - _LAST_USE
            busy = _BUSY
        if busy == 0 and idle >= minutes * 60:
            stop_llama_server()
            if _ON_UNLOAD:
                try:
                    _ON_UNLOAD(f"IA local descarregada após {minutes} min sem uso (memória liberada). Ela sobe sozinha na próxima análise.")
                except Exception:
                    pass
            return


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
