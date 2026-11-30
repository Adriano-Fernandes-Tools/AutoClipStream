"""Plugin de visão multimodal usando Ollama Gemma 3 Vision (local).

Envia frames representativos da gameplay para o modelo local inspecionar visualmente
e detectar reações, acontecimentos épicos, mortes ou vitórias na tela.
"""

from __future__ import annotations

import base64
import json
import re
import urllib.request
from pathlib import Path
from typing import Any

from .base import BaseDetectorPlugin, extract_timestamped_frames


class GemmaVisionPlugin(BaseDetectorPlugin):
    name = "gemma_vision"
    description = "Detecção visual inteligente via Gemma Vision local (Ollama ou llama.cpp)"
    enabled = True

    def analyze(
        self,
        canal: str,
        video_path: Path,
        frames: list[Path],
        transcript_text: str,
        config: dict[str, Any],
    ) -> list[dict[str, Any]]:
        backend = str(config.get("ai_backend", "")).lower()
        if backend not in ("local", "local_custom", "llamacpp"):
            return []

        pairs = extract_timestamped_frames(video_path, frames, max_frames=3)
        if not pairs:
            return []

        # Limit to 2 representative frames to keep local vision inference responsive
        selected = pairs[:2] if len(pairs) <= 2 else [pairs[0], pairs[len(pairs) // 2]]
        moments: list[dict[str, Any]] = []
        prompt = (
            "Analise esta cena de gameplay/live. Há algum momento emocionante, vitória, morte, "
            "expressão de susto/risada ou algo visualmente marcante? "
            'Responda apenas JSON: {"relevante": true/false, "score": 0-100, "descricao": "..."}'
        )

        if backend == "llamacpp":
            try:
                from llama_manager import ensure_llama_server_running, is_llama_server_healthy

                if not is_llama_server_healthy(timeout=1.0):
                    return []
                api_base = ensure_llama_server_running()
            except Exception:
                return []

            for ts, frame_file in selected:
                try:
                    b64 = base64.b64encode(frame_file.read_bytes()).decode("ascii")
                    payload = json.dumps({
                        "model": "local-gguf",
                        "messages": [
                            {
                                "role": "user",
                                "content": [
                                    {"type": "text", "text": prompt},
                                    {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
                                ],
                            }
                        ],
                        "temperature": 0.2,
                        "max_tokens": 160,
                    }).encode("utf-8")
                    req = urllib.request.Request(
                        f"{api_base}/chat/completions",
                        data=payload,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(req, timeout=25) as resp:
                        data = json.loads(resp.read().decode("utf-8"))
                    content = str(data.get("choices", [{}])[0].get("message", {}).get("content", ""))
                    m = re.search(r"\{[^{}]+\}", content)
                    if m:
                        res = json.loads(m.group())
                        if res.get("relevante") or int(res.get("score", 0)) >= 60:
                            moments.append({
                                "segundo": round(ts, 2),
                                "score": float(res.get("score", 72)),
                                "tipo": "vision_ai",
                                "descricao": str(res.get("descricao", "Destaque visual identificado pela IA")),
                            })
                except Exception:
                    # Active GGUF may be text-only; abort remaining frames immediately
                    break
            return moments

        ollama_url = str(config.get("ai_local_url", "http://localhost:11434")).rstrip("/")
        for ts, frame_file in selected:
            try:
                b64 = base64.b64encode(frame_file.read_bytes()).decode("ascii")
                payload = json.dumps({
                    "model": "gemma3:4b",
                    "messages": [{"role": "user", "content": prompt, "images": [b64]}],
                    "options": {"num_gpu": 0},
                    "stream": False,
                }).encode("utf-8")

                req = urllib.request.Request(
                    f"{ollama_url}/api/chat",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=45) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                content = data.get("message", {}).get("content", "")

                m = re.search(r"\{[^{}]+\}", content)
                if m:
                    res = json.loads(m.group())
                    if res.get("relevante") or int(res.get("score", 0)) >= 60:
                        moments.append({
                            "segundo": round(ts, 2),
                            "score": float(res.get("score", 70)),
                            "tipo": "vision_ai",
                            "descricao": str(res.get("descricao", "Destaque visual identificado pelo Gemma Vision")),
                        })
            except Exception:
                pass

        return moments
