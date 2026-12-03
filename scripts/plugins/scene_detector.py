"""Visual scene-change and intensity detector using FFmpeg showinfo telemetry.

Detects sharp visual transitions (cutscenes, victory/defeat screens, explosions,
fullscreen reactions, UI popups) without heavy computer-vision binaries and caches
key frames at the detected timestamps for downstream OCR/vision plugins.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
from pathlib import Path
from typing import Any

from .base import BaseDetectorPlugin, extract_timestamped_frames

_PTS_RE = re.compile(r"pts_time:([\d.]+)")

# A detecção decodifica o vídeo inteiro (~40 s num bloco 1080p60 de 10 min). Ela não depende
# da transcrição, então o app pode começá-la enquanto o Whisper trabalha (prefetch_scene_times);
# o resultado fica em _sistema/cache/cenas e a análise só lê o arquivo.
_INFLIGHT: dict[str, threading.Event] = {}
_INFLIGHT_LOCK = threading.Lock()
_BELOW_NORMAL_PRIORITY = 0x00004000  # Windows: não disputa CPU com a gravação/interface


def _cache_path(video_path: Path) -> Path | None:
    sistema = video_path.parent.parent / "_sistema"
    if not sistema.is_dir():
        return None
    try:
        st = video_path.stat()
    except OSError:
        return None
    return sistema / "cache" / "cenas" / f"{video_path.stem}_{st.st_mtime_ns}_{st.st_size}.json"


def _read_cache(cache: Path | None) -> list[float] | None:
    if cache is None or not cache.exists():
        return None
    try:
        data = json.loads(cache.read_text(encoding="utf-8"))
        return [float(t) for t in data.get("tempos", [])]
    except Exception:
        return None


def _run_scene_ffmpeg(video_path: Path) -> list[float] | None:
    """Tempos (s) das mudanças de cena, ou None se falhou/foi cancelado."""
    try:
        from config import SUBPROCESS_FLAGS, get_ffmpeg_bin, run_cancellable
    except Exception:
        return None
    # 1 quadro/s reduzido para 320x180; -an/-sn: não decodifica áudio nem legenda à toa
    cmd = [
        get_ffmpeg_bin(),
        "-hide_banner",
        "-nostats",
        "-an",
        "-sn",
        "-i",
        str(video_path),
        "-vf",
        "fps=1,scale=320:180:flags=fast_bilinear,select='gt(scene,0.28)',showinfo",
        "-f",
        "null",
        "-",
    ]
    # Tempo limite proporcional ao tamanho: num PC fraco, 10 min de 1080p60 podem passar de 2 min
    # (antes desistia em 120 s e o bloco ficava sem cenas, sem aviso).
    try:
        size_mb = video_path.stat().st_size / (1024 * 1024)
    except OSError:
        size_mb = 0.0
    timeout = max(240.0, 120.0 + size_mb * 1.2)
    flags = SUBPROCESS_FLAGS | (_BELOW_NORMAL_PRIORITY if os.name == "nt" else 0)
    try:
        res = run_cancellable(cmd, text=True, encoding="utf-8", errors="replace", timeout=timeout, creationflags=flags)
    except Exception:
        return None
    times: list[float] = []
    for line in (res.stderr or "").splitlines():
        if "pts_time:" not in line:
            continue
        m = _PTS_RE.search(line)
        if m:
            try:
                times.append(float(m.group(1)))
            except ValueError:
                pass
    return times


def get_scene_times(video_path: Path) -> list[float] | None:
    """Tempos das mudanças de cena: do cache, de um cálculo já em andamento ou calculando agora."""
    cache = _cache_path(video_path)
    cached = _read_cache(cache)
    if cached is not None:
        return cached
    key = str(video_path.resolve())
    with _INFLIGHT_LOCK:
        ev = _INFLIGHT.get(key)
        owner = ev is None
        if owner:
            ev = threading.Event()
            _INFLIGHT[key] = ev
    assert ev is not None
    if not owner:
        # Já está calculando em segundo plano (começou junto com o Whisper): espera o resultado
        while not ev.wait(0.5):
            try:
                from config import check_cancelled

                check_cancelled()
            except ImportError:
                pass
        cached = _read_cache(cache)
        if cached is not None:
            return cached
        return _run_scene_ffmpeg(video_path)  # o pré-cálculo falhou ou foi cancelado
    try:
        times = _run_scene_ffmpeg(video_path)
        if times is not None and cache is not None:
            try:
                cache.parent.mkdir(parents=True, exist_ok=True)
                tmp = cache.with_suffix(".tmp")
                tmp.write_text(json.dumps({"tempos": times}), encoding="utf-8")
                os.replace(tmp, cache)
                for old in cache.parent.glob(f"{video_path.stem}_*.json"):
                    if old != cache:
                        old.unlink(missing_ok=True)
            except OSError:
                pass
        return times
    finally:
        with _INFLIGHT_LOCK:
            _INFLIGHT.pop(key, None)
        ev.set()


def prefetch_scene_times(video_path: Path, cancel_ev: threading.Event | None = None) -> None:
    """Começa a detecção de cenas em segundo plano (sem bloquear). Não faz nada se já existe."""
    if not video_path.exists() or _read_cache(_cache_path(video_path)) is not None:
        return
    with _INFLIGHT_LOCK:
        if str(video_path.resolve()) in _INFLIGHT:
            return

    def _work() -> None:
        try:
            from config import set_thread_cancel_event

            set_thread_cancel_event(cancel_ev)
        except Exception:
            pass
        try:
            get_scene_times(video_path)
        except Exception:
            pass

    threading.Thread(target=_work, name=f"scenes-{video_path.stem}", daemon=True).start()


class SceneChangePlugin(BaseDetectorPlugin):
    """Detects visual scene transitions and intense visual activity clusters."""

    name = "scene_change"
    description = "Deteccao leve de mudancas de cena e bursts visuais via FFmpeg"
    enabled = True

    def analyze(
        self,
        canal: str,
        video_path: Path,
        frames: list[Path],
        transcript_text: str,
        config: dict[str, Any],
    ) -> list[dict[str, Any]]:
        if not video_path.exists():
            return []

        raw_times = [t for t in (get_scene_times(video_path) or []) if t >= 1.5]

        if not raw_times:
            return []

        # Cluster consecutive scene cuts within 12s to identify high-activity segments
        clusters: list[list[float]] = []
        for t in sorted(raw_times):
            if not clusters or t - clusters[-1][-1] > 12.0:
                clusters.append([t])
            else:
                clusters[-1].append(t)

        # Rank clusters by burst density (more visual cuts in a short window = higher action)
        moments: list[dict[str, Any]] = []
        top_timestamps: list[float] = []
        ranked = sorted(clusters, key=lambda c: len(c), reverse=True)
        for cluster in ranked[:5]:
            center = round(sum(cluster) / len(cluster), 2)
            count = len(cluster)
            score = round(min(88.0, 52.0 + (count - 1) * 11.0), 1)
            desc = (
                f"Sequencia visual intensa ({count} mudancas de cena)"
                if count >= 2
                else "Transicao visual brusca na tela"
            )
            moments.append(
                {
                    "segundo": center,
                    "score": score,
                    "tipo": "scene_change",
                    "descricao": desc,
                }
            )
            top_timestamps.append(center)

        # Populate shared cached keyframes for OCR and vision plugins
        if top_timestamps:
            extract_timestamped_frames(video_path, frames, timestamps=top_timestamps, max_frames=6)

        moments.sort(key=lambda m: m["segundo"])
        return moments
