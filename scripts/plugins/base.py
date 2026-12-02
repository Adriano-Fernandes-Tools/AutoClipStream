"""Sistema de plugins do AutoClipStream (inspirado no ColinGPT9/clips-studio).

Permite criar detectores modulares para analisar blocos de live:
- Detectores de visão multimodal (ex: Gemma 3 Vision)
- Detectores de OCR de tela (ex: Windows Media OCR)
- Detectores de eventos específicos por jogo (ex: GTA, Valorant, Fortnite)
"""

from __future__ import annotations

import importlib
import re
import subprocess
import sys
from abc import ABC, abstractmethod
from pathlib import Path
from typing import Any


_FRAME_TS_RE = re.compile(r"(?:frame_|_)(\d+(?:\.\d+)?)s\.(?:jpg|jpeg|png)$", re.IGNORECASE)


def parse_frame_timestamp(frame_path: Path, default: float = 0.0) -> float:
    """Extracts the timestamp in seconds encoded in a cached frame filename."""
    m = _FRAME_TS_RE.search(frame_path.name)
    if m:
        try:
            return float(m.group(1))
        except ValueError:
            pass
    return default


def get_cached_frames_dir(video_path: Path) -> Path:
    """Returns the shared per-block frame cache directory (canal/_sistema/cache/<bloco>)."""
    try:
        from config import channel_root_of, channel_subdir

        root = channel_root_of(video_path)
        if root is not None:
            return channel_subdir(root, "cache") / video_path.stem
    except Exception:
        pass
    return video_path.parent / "_cache_frames" / video_path.stem


def extract_timestamped_frames(
    video_path: Path,
    existing_frames: list[Path] | None = None,
    *,
    timestamps: list[float] | None = None,
    max_frames: int = 6,
) -> list[tuple[float, Path]]:
    """Returns cached (timestamp_sec, jpg_path) pairs, extracting via FFmpeg if needed."""
    cache_dir = get_cached_frames_dir(video_path)
    results: dict[int, Path] = {}

    # 1. Reuse individual timestamped frames already passed or cached
    for candidate_list in (existing_frames or [], sorted(cache_dir.glob("frame_*s.jpg")) if cache_dir.exists() else []):
        for fp in candidate_list:
            if not fp.is_file() or "_grid_" in fp.name.lower():
                continue
            ts = parse_frame_timestamp(fp, default=-1.0)
            if ts >= 0.0:
                results[int(round(ts))] = fp

    if len(results) >= max_frames and not timestamps:
        return [(float(k), results[k]) for k in sorted(results)[:max_frames]]

    try:
        from config import SUBPROCESS_FLAGS, get_ffmpeg_bin
        from premiere_xml import probe_video
    except Exception:
        return [(float(k), results[k]) for k in sorted(results)[:max_frames]]

    try:
        duration = float(probe_video(video_path).get("duration") or 0.0)
    except Exception:
        duration = 600.0
    if duration <= 1.0:
        return [(float(k), results[k]) for k in sorted(results)]

    target_secs: list[float] = []
    if timestamps:
        for t in timestamps:
            sec = max(1.0, min(duration - 1.0, float(t)))
            if all(abs(sec - prev) >= 8.0 for prev in target_secs):
                target_secs.append(sec)

    # Top up with evenly distributed frames across the block
    if len(target_secs) < max_frames:
        slots = max_frames
        step = duration / (slots + 1)
        for idx in range(1, slots + 1):
            if len(target_secs) >= max_frames:
                break
            cand = round(step * idx, 1)
            if all(abs(cand - prev) >= 10.0 for prev in target_secs):
                target_secs.append(cand)

    cache_dir.mkdir(parents=True, exist_ok=True)
    ffmpeg_bin = get_ffmpeg_bin()
    for sec in target_secs[:max_frames]:
        sec_key = int(round(sec))
        if sec_key in results and results[sec_key].exists():
            continue
        out_jpg = cache_dir / f"frame_{sec_key}s.jpg"
        if not out_jpg.exists():
            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{sec:.2f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-vf",
                "scale=960:-2",
                "-q:v",
                "5",
                str(out_jpg),
            ]
            try:
                subprocess.run(cmd, check=False, capture_output=True, timeout=15, creationflags=SUBPROCESS_FLAGS)
            except Exception:
                continue
        if out_jpg.exists() and out_jpg.stat().st_size > 0:
            results[sec_key] = out_jpg

    return [(float(k), results[k]) for k in sorted(results)[:max_frames]]


class BaseDetectorPlugin(ABC):
    """Classe base para plugins de detecção de momentos em blocos."""

    name: str = "base_detector"
    description: str = "Detector base"
    enabled: bool = True

    @abstractmethod
    def analyze(
        self,
        canal: str,
        video_path: Path,
        frames: list[Path],
        transcript_text: str,
        config: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Analisa o bloco e retorna lista de momentos encontrados.

        Cada momento é um dicionário:
        {
            "segundo": float,
            "score": float,
            "tipo": str,
            "descricao": str,
        }
        """
        raise NotImplementedError


class PluginManager:
    """Carrega e executa plugins disponíveis na pasta plugins/."""

    def __init__(self, plugins_dir: Path | None = None) -> None:
        self.plugins_dir = self._resolve_plugins_dir(plugins_dir)
        self.plugins: list[BaseDetectorPlugin] = []
        self._load_plugins()

    @staticmethod
    def _resolve_plugins_dir(explicit: Path | None) -> Path:
        if explicit is not None:
            return explicit
        default_dir = Path(__file__).resolve().parent
        if default_dir.is_dir() and any(default_dir.glob("*.py")):
            return default_dir
        try:
            from config import BUNDLE_DIR, SCRIPTS_DIR

            for cand in (SCRIPTS_DIR / "plugins", BUNDLE_DIR / "scripts" / "plugins"):
                if cand.is_dir():
                    return cand
        except Exception:
            pass
        return default_dir

    def _load_plugins(self) -> None:
        self.plugins.clear()
        if not self.plugins_dir.exists():
            return

        for py_file in self.plugins_dir.glob("*.py"):
            if py_file.name.startswith(("_", "base", "manager")):
                continue
            module_name = f"plugins.{py_file.stem}"
            try:
                if str(self.plugins_dir.parent) not in sys.path:
                    sys.path.insert(0, str(self.plugins_dir.parent))
                mod = importlib.import_module(module_name)
                for attr_name in dir(mod):
                    attr = getattr(mod, attr_name)
                    if (
                        isinstance(attr, type)
                        and issubclass(attr, BaseDetectorPlugin)
                        and attr is not BaseDetectorPlugin
                    ):
                        plugin_instance = attr()
                        if plugin_instance.enabled:
                            self.plugins.append(plugin_instance)
            except Exception as exc:
                print(f"[PLUGINS] [AVISO] Falha ao carregar plugin {py_file.name}: {exc}", file=sys.stderr)

        # Ensure scene_change runs before OCR/vision so extracted key frames are shared
        priority = {"scene_change": 0, "windows_ocr": 1, "gemma_vision": 2}
        self.plugins.sort(key=lambda p: (priority.get(p.name, 50), p.name))

    def run_all(
        self,
        canal: str,
        video_path: Path,
        frames: list[Path],
        transcript_text: str,
        config: dict[str, Any],
    ) -> list[dict[str, Any]]:
        """Executa todos os plugins ativos e agrega os momentos detectados."""
        all_moments: list[dict[str, Any]] = []
        for plugin in self.plugins:
            try:
                found = plugin.analyze(
                    canal=canal,
                    video_path=video_path,
                    frames=frames,
                    transcript_text=transcript_text,
                    config=config,
                )
                if found:
                    all_moments.extend(found)
            except Exception as exc:
                print(f"[PLUGINS] [AVISO] Erro no plugin {plugin.name}: {exc}", file=sys.stderr)
        return all_moments
