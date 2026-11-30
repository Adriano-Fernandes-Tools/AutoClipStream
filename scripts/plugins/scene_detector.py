"""Visual scene-change and intensity detector using FFmpeg showinfo telemetry.

Detects sharp visual transitions (cutscenes, victory/defeat screens, explosions,
fullscreen reactions, UI popups) without heavy computer-vision binaries and caches
key frames at the detected timestamps for downstream OCR/vision plugins.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from typing import Any

from .base import BaseDetectorPlugin, extract_timestamped_frames

_PTS_RE = re.compile(r"pts_time:([\d.]+)")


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

        try:
            from config import SUBPROCESS_FLAGS, get_ffmpeg_bin
        except Exception:
            return []

        # Sample 1 fps scaled down for fast scene transition analysis
        cmd = [
            get_ffmpeg_bin(),
            "-hide_banner",
            "-i",
            str(video_path),
            "-vf",
            "fps=1,scale=320:180:flags=fast_bilinear,select='gt(scene,0.28)',showinfo",
            "-f",
            "null",
            "-",
        ]
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=120,
                creationflags=SUBPROCESS_FLAGS,
            )
        except Exception:
            return []

        raw_times: list[float] = []
        for line in (res.stderr or "").splitlines():
            if "pts_time:" not in line:
                continue
            m = _PTS_RE.search(line)
            if m:
                try:
                    t = float(m.group(1))
                    if t >= 1.5:
                        raw_times.append(t)
                except ValueError:
                    pass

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
