"""Plugin de detecção de texto na tela via OCR nativo do Windows (estilo Text-Grab).

Utiliza o Windows.Media.Ocr / OCR nativo para identificar textos de impacto
direto na tela do jogo (ex: 'VICTORY', 'VITORIA', 'GAME OVER', 'ELIMINADO', 'WASTED', etc.).
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from .base import BaseDetectorPlugin, extract_timestamped_frames

_COMMON_OCR_RE = re.compile(
    r"\b(victory|vitoria|vitória|derrota|defeat|game\s*over|winner|champion|campeao|campeão|"
    r"first\s*place|recorde|record|boss|level\s*up|new\s*high\s*score|knockout)\b",
    re.IGNORECASE,
)

_GAME_OCR_PATTERNS: dict[str, re.Pattern[str]] = {
    "gta": re.compile(
        r"\b(wasted|busted|preso|se\s*fodeu|mission\s*passed|missão\s*cumprida|heist|golpe|wanted)\b",
        re.IGNORECASE,
    ),
    "fortnite": re.compile(
        r"(?:\b(victory\s*royale|vitória\s*royale|eliminated|eliminou|crown|coroa|clutch)\b|#1\b)",
        re.IGNORECASE,
    ),
    "fps": re.compile(
        r"\b(ace|clutch|flawless|impecável|quadra|penta|headshot|match\s*point|round\s*won|mvp|"
        r"bomb\s*has\s*been\s*planted|defused|team\s*kill)\b",
        re.IGNORECASE,
    ),
    "lol": re.compile(
        r"\b(pentakill|quadrakill|triple\s*kill|legendary|lendário|ace|baron|barão|elder|nexus)\b",
        re.IGNORECASE,
    ),
}


class WindowsOcrPlugin(BaseDetectorPlugin):
    name = "windows_ocr"
    description = "Leitura de textos de destaque na tela via OCR nativo do Windows"
    enabled = True

    def analyze(
        self,
        canal: str,
        video_path: Path,
        frames: list[Path],
        transcript_text: str,
        config: dict[str, Any],
    ) -> list[dict[str, Any]]:
        pairs = extract_timestamped_frames(video_path, frames, max_frames=5)
        if not pairs:
            return []

        jogo = str(config.get("jogo") or "geral").strip().lower()
        game_re = _GAME_OCR_PATTERNS.get(jogo)
        if not game_re and jogo in ("valorant", "cs2", "csgo", "cod", "apex"):
            game_re = _GAME_OCR_PATTERNS["fps"]

        moments: list[dict[str, Any]] = []
        for ts, frame_file in pairs:
            text = self._ocr_frame(frame_file)
            if not text:
                continue

            matches = _COMMON_OCR_RE.findall(text)
            if game_re:
                matches.extend(game_re.findall(text))
            elif jogo in ("auto", "geral"):
                for pat in _GAME_OCR_PATTERNS.values():
                    matches.extend(pat.findall(text))

            clean_hits = sorted(set(str(m).strip().lower() for m in matches if str(m).strip()))
            if clean_hits:
                kw_str = ", ".join(clean_hits[:4])
                moments.append({
                    "segundo": round(ts, 2),
                    "score": 82.0 if game_re else 78.0,
                    "tipo": "ocr_screen",
                    "descricao": f"Texto na tela (OCR): {kw_str}",
                })

        return moments

    def _ocr_frame(self, image_path: Path) -> str:
        """Extrai texto da imagem usando o Windows.Media.Ocr nativo via PowerShell."""
        ps_script = f"""
[Windows.Globalization.Language, Windows.Foundation.UniversalApiContract, ContentType = WindowsRuntime] | Out-Null
[Windows.Media.Ocr.OcrEngine, Windows.Foundation.UniversalApiContract, ContentType = WindowsRuntime] | Out-Null
[Windows.Graphics.Imaging.BitmapDecoder, Windows.Foundation.UniversalApiContract, ContentType = WindowsRuntime] | Out-Null

try {{
    $file = [System.IO.File]::OpenRead('{str(image_path).replace("'", "''")}')
    $stream = $file.AsRandomAccessStream()
    $decoderTask = [Windows.Graphics.Imaging.BitmapDecoder]::CreateAsync($stream)
    $decoder = $decoderTask.GetAwaiter().GetResult()
    $bitmapTask = $decoder.GetSoftwareBitmapAsync()
    $bitmap = $bitmapTask.GetAwaiter().GetResult()

    $engine = [Windows.Media.Ocr.OcrEngine]::TryCreateFromUserProfileLanguages()
    if ($engine -ne $null) {{
        $ocrResult = $engine.RecognizeAsync($bitmap).GetAwaiter().GetResult()
        Write-Output $ocrResult.Text
    }}
}} catch {{}}
"""
        try:
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=10,
                creationflags=creation_flags,
            )
            return res.stdout.strip()
        except Exception:
            return ""
