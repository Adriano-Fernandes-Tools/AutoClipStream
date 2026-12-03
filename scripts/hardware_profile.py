"""Detecção automática de hardware e resolução de perfis de potência.

Classifica a máquina em perfis ('leve', 'medio', 'maximo') considerando:
  - GPU NVIDIA (nome, VRAM total/livre e Compute Capability via nvidia-smi)
  - CPU (núcleos lógicos) e RAM total (via psutil)

Fornece recomendações automáticas para Whisper (modelo, device, compute_type),
llama.cpp (CPU vs CUDA, camadas na GPU e modelo GGUF) e FFmpeg encoder.
"""

from __future__ import annotations

import os
import platform
import subprocess
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from config import BIN_DIR, SUBPROCESS_FLAGS

try:
    import psutil
except ImportError:
    psutil = None  # type: ignore[assignment]


WHISPER_MODEL_CHOICES: dict[str, str] = {
    "auto": "Automático (Recomendado pelo hardware)",
    "large-v3-turbo": "Turbo (large-v3-turbo — rápido e preciso)",
    "large-v3": "Máxima Precisão (large-v3 — mais pesado)",
    "medium": "Equilibrado (medium)",
    "small": "Leve / Muito Rápido (small)",
}

WHISPER_DEVICE_CHOICES: dict[str, str] = {
    "auto": "Automático (Detecta GPU/CPU ideal)",
    "cuda": "Forçar GPU (CUDA)",
    "cpu": "Forçar CPU (int8)",
}

# Modelos GGUF recomendados por perfil (HuggingFace repo + arquivo)
LLAMA_GGUF_PROFILES: dict[str, dict[str, Any]] = {
    "leve": {
        "id": "gemma-3-4b-it-q4",
        "label": "Gemma 3 4B (Q4_K_M ~2.5 GB)",
        "repo": "bartowski/google_gemma-3-4b-it-GGUF",
        "filename": "google_gemma-3-4b-it-Q4_K_M.gguf",
        "ctx_size": 4096,
    },
    "medio": {
        "id": "gemma-3-4b-it-q4",
        "label": "Gemma 3 4B (Q4_K_M ~2.5 GB)",
        "repo": "bartowski/google_gemma-3-4b-it-GGUF",
        "filename": "google_gemma-3-4b-it-Q4_K_M.gguf",
        "ctx_size": 8192,
    },
    "maximo": {
        "id": "qwen2.5-7b-instruct-q4",
        "label": "Qwen 2.5 7B Instruct (Q4_K_M ~4.7 GB)",
        "repo": "bartowski/Qwen2.5-7B-Instruct-GGUF",
        "filename": "Qwen2.5-7B-Instruct-Q4_K_M.gguf",
        "ctx_size": 8192,
    },
}


def _query_nvidia_gpu() -> dict[str, Any] | None:
    """Consulta nvidia-smi para obter nome, VRAM e Compute Capability da GPU principal."""
    cmd = [
        "nvidia-smi",
        "--query-gpu=name,memory.total,memory.free,compute_cap",
        "--format=csv,noheader,nounits",
    ]
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            creationflags=SUBPROCESS_FLAGS,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        first_line = res.stdout.strip().splitlines()[0]
        parts = [p.strip() for p in first_line.split(",")]
        if len(parts) < 4:
            return None
        name = parts[0]
        vram_total_mb = int(float(parts[1]))
        vram_free_mb = int(float(parts[2]))
        try:
            compute_cap = float(parts[3])
        except ValueError:
            compute_cap = 0.0
        return {
            "name": name,
            "vram_total_mb": vram_total_mb,
            "vram_free_mb": vram_free_mb,
            "compute_cap": compute_cap,
        }
    except Exception:
        return None


_ADDED_DLL_DIRS: set[str] = set()


def _ensure_cuda_dll_dirs() -> None:
    """Registers local CUDA runtime folders (e.g. bin/llama) for CTranslate2 on Windows."""
    llama_bin = BIN_DIR / "llama"
    if not llama_bin.is_dir():
        return
    path_str = str(llama_bin)
    if path_str in _ADDED_DLL_DIRS:
        return
    _ADDED_DLL_DIRS.add(path_str)
    current_path = os.environ.get("PATH", "")
    if path_str.lower() not in current_path.lower():
        os.environ["PATH"] = f"{path_str}{os.pathsep}{current_path}" if current_path else path_str
    add_dll_dir = getattr(os, "add_dll_directory", None)
    if callable(add_dll_dir):
        try:
            add_dll_dir(path_str)
        except OSError:
            pass


def _ctranslate2_supports_cuda_fp16() -> bool:
    """Verifica se o pacote ctranslate2 instalado possui suporte real a FP16/INT8 em CUDA."""
    _ensure_cuda_dll_dirs()
    try:
        import ctranslate2

        supported = ctranslate2.get_supported_compute_types("cuda")
        return any(t in supported for t in ("float16", "int8_float16", "int8"))
    except Exception:
        return False


@lru_cache(maxsize=1)
def detect_hardware_profile() -> dict[str, Any]:
    """Detecta CPU, RAM e GPU e retorna o perfil consolidado da máquina."""
    cpu_threads = os.cpu_count() or 4
    cpu_cores = cpu_threads
    ram_total_gb = 8.0

    if psutil is not None:
        try:
            cpu_cores = psutil.cpu_count(logical=False) or cpu_threads
            cpu_threads = psutil.cpu_count(logical=True) or cpu_threads
            ram_total_gb = round(psutil.virtual_memory().total / (1024**3), 1)
        except Exception:
            pass

    gpu = _query_nvidia_gpu()
    cuda_ct2_ok = _ctranslate2_supports_cuda_fp16() if gpu else False

    # Maxwell (GTX 9xx = CC 5.x) não tem FP16 rápido nem Tensor Cores.
    # Exigimos CC >= 6.0 (Pascal+) e >= 5.5 GB VRAM para perfil médio, >= 11 GB para máximo.
    if gpu and gpu["compute_cap"] >= 7.0 and gpu["vram_total_mb"] >= 11000:
        tier = "maximo"
        tier_label = "Máximo (GPU High-End)"
    elif gpu and gpu["compute_cap"] >= 6.0 and gpu["vram_total_mb"] >= 5500:
        tier = "medio"
        tier_label = "Médio (GPU Dedicada)"
    else:
        tier = "leve"
        tier_label = "Leve (CPU Prioritária)"

    # Whisper recomendado: em VRAM compartilhada com llama-server, int8_float16 cabe em ~1.2 GB
    if tier in ("maximo", "medio") and cuda_ct2_ok and gpu and gpu["vram_free_mb"] >= 1200:
        whisper_device = "cuda"
        whisper_compute = "float16" if gpu["vram_free_mb"] >= 2200 else "int8_float16"
        whisper_model = "large-v3-turbo"
    else:
        whisper_device = "cpu"
        whisper_compute = "int8"
        # Em CPU de 8+ threads e 12+ GB RAM, large-v3-turbo é rápido e muito preciso
        whisper_model = "large-v3-turbo" if (cpu_threads >= 8 and ram_total_gb >= 12.0) else "medium"

    # llama.cpp recomendado
    llama_use_cuda = bool(gpu and gpu["compute_cap"] >= 6.0 and gpu["vram_total_mb"] >= 5500)
    llama_ngl = 99 if llama_use_cuda else 0
    llama_model_info = LLAMA_GGUF_PROFILES[tier]

    return {
        "tier": tier,
        "tier_label": tier_label,
        "cpu": {
            "cores": cpu_cores,
            "threads": cpu_threads,
            "arch": platform.machine(),
        },
        "ram_total_gb": ram_total_gb,
        "gpu": gpu,
        "cuda_ct2_ok": cuda_ct2_ok,
        "recommended": {
            "whisper_model": whisper_model,
            "whisper_device": whisper_device,
            "whisper_compute_type": whisper_compute,
            "llama_backend": "cuda" if llama_use_cuda else "cpu",
            "llama_ngl": llama_ngl,
            "llama_model": llama_model_info,
            "ffmpeg_encoder": "h264_nvenc" if (gpu and gpu["compute_cap"] >= 6.0) else "libx264",
        },
    }


def resolve_whisper_settings(padroes: dict[str, Any] | None = None) -> tuple[str, str, str]:
    """Resolve (model_name, device, compute_type) combinando config do usuário e perfil de hardware."""
    cfg = padroes or {}
    profile = detect_hardware_profile()
    rec = profile["recommended"]

    raw_model = str(cfg.get("whisper_model") or "auto").strip()
    raw_device = str(cfg.get("whisper_device") or "auto").strip().lower()

    model_name = rec["whisper_model"] if raw_model in ("", "auto") else raw_model

    if raw_device in ("", "auto"):
        device = rec["whisper_device"]
        compute_type = rec["whisper_compute_type"]
    elif raw_device == "cuda":
        device = "cuda"
        compute_type = "float16"
    else:
        device = "cpu"
        compute_type = "int8"

    return model_name, device, compute_type


def _ensure_pyav_open_compat() -> None:
    """Strips PyAV <19 kwargs (metadata_errors/metadata_encoding) on PyAV 19+."""
    try:
        import av
    except ImportError:
        return

    orig_open = getattr(av, "open", None)
    if orig_open is None or getattr(orig_open, "_acs_pyav_compat", False):
        return

    try:
        major = int(str(getattr(av, "__version__", "0")).split(".", 1)[0])
    except ValueError:
        major = 0

    if major < 19 and "metadata_errors" in (getattr(orig_open, "__doc__", "") or ""):
        return

    def _compat_open(*args: Any, **kwargs: Any):
        try:
            return orig_open(*args, **kwargs)
        except TypeError as exc:
            msg = str(exc)
            if "metadata_errors" in msg or "metadata_encoding" in msg:
                kwargs.pop("metadata_errors", None)
                kwargs.pop("metadata_encoding", None)
                return orig_open(*args, **kwargs)
            raise

    _compat_open._acs_pyav_compat = True  # type: ignore[attr-defined]
    av.open = _compat_open


def load_whisper_model_resilient(
    model_name: str = "auto",
    device_override: str | None = None,
):
    """Loads faster-whisper with hardware profiling, CUDA->CPU fallback, and lock retry.

    Retries brief Windows Defender / filesystem locks that can occur right after
    downloading large CTranslate2 model.bin blobs.
    """
    _ensure_pyav_open_compat()
    _ensure_cuda_dll_dirs()
    from config import load_channels_config
    from faster_whisper import WhisperModel

    padroes = load_channels_config().get("padroes", {})
    rec_model, rec_device, rec_compute = resolve_whisper_settings(padroes)
    resolved_model = rec_model if (not model_name or model_name == "auto") else model_name
    resolved_device = (device_override or rec_device or "cpu").lower()

    def _open_local_first(target_device: str, ctype: str):
        # Modelo já em cache: carrega sem tocar a rede (evita consulta ao HF Hub,
        # o aviso de "unauthenticated requests" e travas quando offline/rate-limited).
        try:
            return WhisperModel(
                resolved_model, device=target_device, compute_type=ctype, local_files_only=True
            )
        except FileNotFoundError:
            # Não está em cache (LocalEntryNotFoundError etc.): baixa do Hub.
            print(f"Baixando modelo Whisper '{resolved_model}' do Hugging Face (primeira vez)...")
            return WhisperModel(resolved_model, device=target_device, compute_type=ctype)

    def _open_with_retry(target_device: str, ctype: str):
        last_err: Exception | None = None
        for attempt in range(3):
            try:
                return _open_local_first(target_device, ctype)
            except RuntimeError as exc:
                last_err = exc
                msg = str(exc).lower()
                if "unable to open file" in msg or "model.bin" in msg:
                    # Wait for Windows AV scan or symlink flush on freshly downloaded 1.6GB blob
                    time.sleep(2.0 * (attempt + 1))
                    continue
                raise
        if last_err is not None:
            raise last_err
        raise RuntimeError(f"Falha ao carregar modelo Whisper '{resolved_model}'.")

    if resolved_device == "cuda":
        tried: set[str] = set()
        # Pula direto os tipos que a GPU não suporta (ex.: float16 em placas antigas),
        # em vez de tentar e mostrar avisos a cada transcrição.
        try:
            import ctranslate2

            supported = set(ctranslate2.get_supported_compute_types("cuda"))
        except Exception:
            supported = set()
        for ctype in (rec_compute if rec_compute != "auto" else "float16", "float16", "int8_float16", "int8"):
            if not ctype or ctype in tried:
                continue
            if supported and ctype not in supported:
                tried.add(ctype)
                continue
            tried.add(ctype)
            try:
                print(f"Carregando faster-whisper '{resolved_model}' em CUDA ({ctype})...")
                return _open_with_retry("cuda", ctype)
            except Exception as err:
                print(f"[AVISO] Tentativa CUDA ({ctype}) falhou: {err}")
    elif not device_override and str(padroes.get("whisper_device") or "auto").strip().lower() == "auto":
        profile = detect_hardware_profile()
        gpu = profile.get("gpu")
        if gpu:
            if not profile.get("cuda_ct2_ok"):
                print("[INFO] Whisper em CPU: ctranslate2 sem suporte CUDA neste ambiente.")
            elif int(gpu.get("vram_free_mb") or 0) < 1200:
                print(
                    f"[INFO] Whisper em CPU: VRAM livre insuficiente para CUDA "
                    f"({gpu.get('vram_free_mb')} MB livre; mínimo 1200 MB)."
                )

    print(f"Carregando faster-whisper '{resolved_model}' em CPU (int8)...")
    return _open_with_retry("cpu", "int8")
