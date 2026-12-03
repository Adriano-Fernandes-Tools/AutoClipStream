"""Engine de detecção automática de momentos interessantes em blocos de live.

Calcula um score de 0 a 100 por segmento combinando:
  - audio_score: picos de volume RMS via ffmpeg loudnorm
  - text_score:  densidade de palavras-chave de impacto na transcrição
  - ai_score:    (opcional) análise por LLM via API ou Ollama local

Uso direto (linha de comando):
    py scripts/auto_clip.py --canal NomeCanal --bloco caminho/arquivo.mkv
    py scripts/auto_clip.py --canal NomeCanal --todos
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from config import (
    IMPACT_KEYWORDS_RE,
    MARKETING_DIR,
    SUBPROCESS_FLAGS,
    VIDEO_EXTENSIONS,
    block_analysis_path,
    check_cancelled,
    ensure_channel_structure,
    format_mmss,
    get_ffmpeg_bin,
    load_channels_config,
    run_cancellable,
    sanitize_channel_name,
)


# ==============================================================================
# PONTUAÇÃO DE ÁUDIO
# ==============================================================================

def _run_audio_pass(video_path: Path, filters: str, timeout: int) -> str:
    """Roda o ffmpeg só no áudio (-vn: sem decodificar o vídeo, que era ~90% do custo)
    e devolve o stderr, onde loudnorm/ametadata imprimem os resultados."""
    cmd = [
        get_ffmpeg_bin(),
        "-hide_banner",
        "-nostats",
        "-vn", "-sn", "-dn",
        "-i", str(video_path),
        "-map", "0:a:0?",
        "-af", filters,
        "-f", "null",
        "-",
    ]
    result = run_cancellable(
        cmd,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=SUBPROCESS_FLAGS,
    )
    return result.stderr or ""


def _loudness_filter() -> str:
    # ebur128 mede o mesmo integrated loudness do loudnorm, ~3x mais rápido (não reamostra a 192 kHz)
    return "ebur128"


def _peaks_filter(segment_seconds: int) -> str:
    return f"astats=metadata=1:reset={segment_seconds},ametadata=print:key=lavfi.astats.Overall.RMS_level"


def _parse_loudness(stderr: str) -> float:
    """Integrated loudness (LUFS) -> 0-100. Live calma ≈ -24 LUFS, momento épico ≈ -12 LUFS."""
    try:
        # Resumo final do ebur128 ("I: -17.6 LUFS"); a última ocorrência é o valor do bloco inteiro
        found = re.findall(r"\bI:\s+(-?[\d.]+)\s+LUFS", stderr)
        if not found:
            return 30.0
        lufs = float(found[-1])
        if lufs < -70.0:  # silêncio total
            lufs = -70.0
        # Map: -30 LUFS → 0 pts, -6 LUFS → 100 pts (linear clamp)
        return round(max(0.0, min(100.0, (lufs + 30) / 24 * 100)), 1)
    except Exception:
        return 30.0


def _parse_peaks(stderr: str, min_score: float) -> list[dict[str, Any]]:
    peaks: list[dict[str, Any]] = []
    current_ts: float | None = None
    for line in stderr.splitlines():
        m_ts = re.search(r"pts_time:([\d.]+)", line)
        if m_ts:
            current_ts = float(m_ts.group(1))
        m_rms = re.search(r"RMS_level=([-\w.]+)", line)
        if m_rms and current_ts is not None:
            try:
                rms = float(m_rms.group(1))
            except ValueError:
                rms = -60.0
            if rms != rms or rms < -60.0:
                rms = -60.0
            # Mapeia -50 dB -> 0, -6 dB -> 100
            score = max(0.0, min(100.0, (rms + 50) / 44 * 100))
            if score >= min_score:
                peaks.append({"segundo": round(current_ts, 2), "score": round(score, 1)})
    return peaks


def analyze_audio(
    video_path: Path,
    segment_seconds: int = 10,
    min_score: float = 0.0,
) -> tuple[float, list[dict[str, Any]]]:
    """Volume geral (score 0-100) e níveis RMS ao longo do bloco numa única leitura do áudio."""
    try:
        stderr = _run_audio_pass(video_path, f"{_peaks_filter(segment_seconds)},{_loudness_filter()}", timeout=300)
    except Exception:
        return 30.0, []
    return _parse_loudness(stderr), _parse_peaks(stderr, min_score)


def score_audio(video_path: Path) -> float:
    """Retorna score de 0-100 baseado no volume integrado do bloco (ffmpeg loudnorm)."""
    try:
        return _parse_loudness(_run_audio_pass(video_path, _loudness_filter(), timeout=120))
    except Exception:
        return 30.0


def score_audio_peaks(
    video_path: Path,
    segment_seconds: int = 10,
    min_score: float = 50.0,
) -> list[dict[str, Any]]:
    """Detecta níveis de volume RMS ao longo do bloco."""
    try:
        return _parse_peaks(_run_audio_pass(video_path, _peaks_filter(segment_seconds), timeout=300), min_score)
    except Exception:
        return []


def _build_timeline_series(
    audio_samples: list[dict[str, Any]],
    text_peaks: list[dict[str, Any]],
    chat_peaks: list[dict[str, Any]],
    visual_moments: list[dict[str, Any]],
    duration_sec: float,
    bin_seconds: int = 15,
) -> list[dict[str, Any]]:
    """Aggregates multimodal emotion signals into uniform time buckets for UI plotting."""
    max_t = max(
        duration_sec,
        max((float(p.get("segundo", 0)) for p in audio_samples), default=0.0),
        max((float(p.get("segundo", 0)) for p in text_peaks), default=0.0),
        max((float(p.get("segundo", 0)) for p in chat_peaks), default=0.0),
        max((float(p.get("segundo", 0)) for p in visual_moments), default=0.0),
    )
    total_bins = max(1, min(120, int(max_t // bin_seconds) + 1))
    series: list[dict[str, Any]] = [
        {"t": i * bin_seconds, "audio": 0.0, "text": 0.0, "chat": 0.0, "visual": 0.0}
        for i in range(total_bins)
    ]

    def _fill(items: list[dict[str, Any]], field: str) -> None:
        for item in items:
            sec = max(0.0, float(item.get("segundo", 0.0)))
            idx = min(total_bins - 1, int(sec // bin_seconds))
            val = round(float(item.get("score", 0.0)), 1)
            if val > series[idx][field]:
                series[idx][field] = val

    _fill(audio_samples, "audio")
    _fill(text_peaks, "text")
    _fill(chat_peaks, "chat")
    _fill(visual_moments, "visual")
    return series


# ==============================================================================
# PONTUAÇÃO DE TEXTO (TRANSCRIÇÃO)
# ==============================================================================

def score_transcript(transcript_segments: list[dict[str, Any]]) -> float:
    """Retorna score de 0-100 baseado na densidade de palavras-chave de impacto.

    Recebe lista de segmentos Whisper com chave 'text'.
    """
    if not transcript_segments:
        return 0.0

    all_text = " ".join(str(s.get("text", "")) for s in transcript_segments)
    total_words = max(1, len(all_text.split()))
    hits = len(IMPACT_KEYWORDS_RE.findall(all_text))
    # 1 hit em 50 palavras ≈ 20 pts, 5 hits em 50 palavras ≈ 100 pts
    density = hits / total_words * 100
    score = min(100.0, density * 20)
    return round(score, 1)


def score_transcript_peaks(
    transcript_segments: list[dict[str, Any]],
    window_seconds: float = 15.0,
) -> list[dict[str, Any]]:
    """Detecta janelas de N segundos com maior densidade de palavras de impacto.

    Retorna lista de {'segundo': float, 'score': float, 'texto': str} para usar
    como marcadores de posição dentro do bloco.
    """
    if not transcript_segments:
        return []

    peaks: list[dict[str, Any]] = []
    segs = [s for s in transcript_segments if "start" in s and "text" in s]
    if not segs:
        return []

    total_duration = max(s.get("end", s["start"] + 5) for s in segs)
    step = window_seconds / 2
    t = 0.0

    while t < total_duration:
        window_segs = [
            s for s in segs
            if s["start"] >= t and s["start"] < t + window_seconds
        ]
        if window_segs:
            text = " ".join(str(s["text"]) for s in window_segs)
            hits = len(IMPACT_KEYWORDS_RE.findall(text))
            words = max(1, len(text.split()))
            density = hits / words * 100
            # Calibrado para não saturar em 100 com uma única palavra comum,
            # permitindo que momentos avaliados semanticamente pela IA tenham prioridade.
            window_score = min(78.0, hits * 18.0 + density * 6.0)
            if window_score >= 30:
                peaks.append({
                    "segundo": round(t, 2),
                    "score": round(window_score, 1),
                    "texto": text[:200],
                })
        t += step

    return peaks


# ==============================================================================
# PONTUAÇÃO POR AI (OPCIONAL)
# ==============================================================================

def _load_marketing_guidelines(jogo: str | None = None) -> str:
    """Carrega diretrizes editoriais resumidas de marketing/<jogo>/ ou marketing/geral/."""
    try:
        tag = (jogo or "geral").strip().lower()
        if not MARKETING_DIR.exists():
            return ""

        # Mapeia sinônimos comuns para as pastas reais em marketing/
        pasta_alvo = "geral"
        if "gta" in tag:
            pasta_alvo = "gta"
        elif "fortnite" in tag:
            pasta_alvo = "fortnite"

        target_dir = MARKETING_DIR / pasta_alvo
        if not target_dir.exists():
            target_dir = MARKETING_DIR / "geral"

        if not target_dir.exists():
            return ""

        lines: list[str] = []
        # Lê arquivos principais de gatilhos ou checklist
        for doc_name in ("gatilhos-e-hooks-gta.md", "retencao-edicao-e-checklist-gta.md", "README.md", "edicao-e-publicacao.md"):
            doc_path = target_dir / doc_name
            if doc_path.exists():
                text = doc_path.read_text(encoding="utf-8", errors="replace")
                # Extrai tópicos curtos (linhas com bullet points relevantes)
                for line in text.splitlines():
                    clean = line.strip()
                    if (clean.startswith("- ") or clean.startswith("* ") or clean.startswith("1.") or clean.startswith("2.")) and len(clean) > 8:
                        if not any(stop in clean.lower() for stop in ("http", "licença", "tabela", "código s0")):
                            lines.append(clean[:120])
                    if len(lines) >= 8:
                        break
            if len(lines) >= 8:
                break

        if lines:
            return "Diretrizes de retenção e ganchos virais (" + pasta_alvo.upper() + "):\n" + "\n".join(lines[:8])
    except Exception:
        pass
    return ""


def format_transcript_with_timestamps(segments: list[dict[str, Any]], max_chars: int = 12000) -> str:
    """Formata transcrição com marcações de tempo [MM:SS] cobrindo todo o vídeo."""
    lines: list[str] = []
    for s in segments:
        start_sec = float(s.get("start", 0))
        m = int(start_sec // 60)
        sec = int(start_sec % 60)
        text = str(s.get("text", "")).strip()
        if text:
            lines.append(f"[{m:02d}:{sec:02d}] {text}")
    full = "\n".join(lines)
    if len(full) > max_chars:
        return full[:max_chars] + "\n... [transcrição truncada no limite]"
    return full


def _build_ai_prompt(
    canal: str,
    transcript_text: str,
    context: str = "",
    jogo: str | None = None,
    chat_summary: str = "",
) -> str:
    guidelines = _load_marketing_guidelines(jogo)
    guide_section = f"\n{guidelines}\n" if guidelines else ""
    chat_section = f"\nReações do Chat ao vivo ({chat_summary})\n" if chat_summary else ""
    return (
        f"Você é um editor de vídeo especialista em cortes virais de lives de games no TikTok, Reels e Shorts.\n"
        f"Canal: {canal}\n"
        + (f"Jogo/Categoria: {jogo}\n" if jogo else "")
        + (f"Contexto contínuo da transmissão:\n{context}\n" if context else "")
        + guide_section
        + chat_section
        + f"\nTranscrição com minutagem do bloco de vídeo (início ao fim):\n{transcript_text}\n\n"
        "INSTRUÇÕES DE ANÁLISE:\n"
        "1. Avalie este bloco com base minuciosa no diálogo, reações e falas da transcrição.\n"
        "2. Identifique momentos virais: piadas, falas de choque/surpresa, sustos, jogadas épicas, discussões cômicas ou desabafos marcantes.\n"
        "3. Avalie o bloco com um score de 0 a 100 indicando o potencial viral.\n"
        "4. Selecione de 3 a 6 dos momentos mais interessantes e virais distribuídos ao longo do bloco (início, meio e fim), sem focar apenas no começo.\n"
        "5. Para cada momento, indique o segundo exato do clímax (em segundos desde o início do bloco, ex: 1m30s = 90), score (0-100) e uma breve descrição citando o gancho da fala.\n"
        "6. Escreva um resumo objetivo de 1 a 2 frases do que aconteceu neste bloco e o estado atual da live para dar continuidade aos blocos seguintes.\n\n"
        "Responda APENAS em JSON no formato exato:\n"
        '{"score": 75, "resumo_bloco": "Streamer disputou clutch final e comemorou vitória gritando", "estado_atual": "Jogando modo ranqueado", "momentos": [{"segundo": 95, "score": 85, "descricao": "reação ao clutch: não acredito que ganhei"}, {"segundo": 340, "score": 78, "descricao": "piada sobre o erro do companheiro"}]}'
    )


def score_ai_api(
    canal: str,
    transcript_text: str,
    api_url: str,
    api_key: str,
    modelo: str,
    context: str = "",
    jogo: str | None = None,
    chat_summary: str = "",
    timeout: int = 45,
) -> dict[str, Any]:
    """Chama endpoint OpenAI-compatible e retorna {'score': int, 'momentos': [...], 'success': bool}."""
    prompt = _build_ai_prompt(canal, transcript_text, context, jogo=jogo, chat_summary=chat_summary)
    payload = json.dumps({
        "model": modelo or "gpt-4o-mini",
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
        "max_tokens": 1000,
    }).encode("utf-8")

    headers = {
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
    }
    req = urllib.request.Request(
        f"{api_url.rstrip('/')}/chat/completions",
        data=payload,
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data["choices"][0]["message"]["content"]
        parsed = _parse_ai_response(content)
        parsed["success"] = bool(parsed.get("score", 0) > 0 or parsed.get("momentos"))
        return parsed
    except Exception as exc:
        return {"score": 0, "momentos": [], "error": str(exc), "success": False}


def score_ai_ollama(
    canal: str,
    transcript_text: str,
    modelo: str = "gemma3:4b",
    ollama_url: str = "http://localhost:11434",
    context: str = "",
    jogo: str | None = None,
    timeout: int = 180,
) -> dict[str, Any]:
    """Chama Ollama local via /api/chat e retorna {'score': int, 'momentos': [...], 'success': bool}."""
    target_model = modelo.strip() if modelo and modelo.strip() else "gemma3:4b"
    prompt = _build_ai_prompt(canal, transcript_text, context, jogo=jogo)
    payload = json.dumps({
        "model": target_model,
        "messages": [{"role": "user", "content": prompt}],
        "options": {"num_gpu": 0},
        "stream": False,
    }).encode("utf-8")

    req = urllib.request.Request(
        f"{ollama_url.rstrip('/')}/api/chat",
        data=payload,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
        content = data.get("message", {}).get("content", "")
        parsed = _parse_ai_response(content)
        parsed["success"] = bool(parsed.get("score", 0) > 0 or parsed.get("momentos"))
        return parsed
    except Exception as exc:
        return {"score": None, "momentos": [], "error": str(exc), "success": False}


def _parse_ai_response(text: str) -> dict[str, Any]:
    """Extrai JSON da resposta do LLM, tolerando texto antes/depois."""
    match = re.search(r"\{.*\}", text, re.DOTALL)
    if not match:
        return {"score": 0, "momentos": [], "resumo_bloco": "", "estado_atual": "", "raw": text[:300]}
    try:
        data = json.loads(match.group())
        return {
            "score": int(data.get("score", 0)),
            "momentos": data.get("momentos", []),
            "resumo_bloco": str(data.get("resumo_bloco") or "").strip(),
            "estado_atual": str(data.get("estado_atual") or "").strip(),
        }
    except Exception:
        return {"score": 0, "momentos": [], "resumo_bloco": "", "estado_atual": "", "raw": text[:300]}


def atualizar_estado_live_incremental(
    canal: str,
    bloco_nome: str,
    resumo_bloco: str,
    estado_atual: str = "",
) -> None:
    """Atualiza o documento vivo estado_live.md de forma incremental ao processar um bloco."""
    if not resumo_bloco:
        return
    try:
        from config import ensure_channel_structure
        paths = ensure_channel_structure(canal)
        estado_path = paths["estado_live"]
        texto_atual = estado_path.read_text(encoding="utf-8") if estado_path.exists() else ""

        marker_log = "## Log Cronológico por Rodada"
        log_anterior = ""
        if marker_log in texto_atual:
            _, resto = texto_atual.split(marker_log, 1)
            resto = resto.strip()
            if resto and "*(O histórico das rodadas aparecerá aqui.)*" not in resto:
                log_anterior = resto

        data_hora = datetime.now().strftime("%Y-%m-%d %H:%M")
        nova_entrada = f"### Bloco `{bloco_nome}` ({data_hora})\n- **Resumo:** {resumo_bloco}"
        bloco_log = f"{log_anterior}\n\n{nova_entrada}".strip() if log_anterior else nova_entrada

        estado_texto = estado_atual.strip() or "Transmissão em andamento."

        arcos_md = "- *(Nenhum arco em aberto registrado.)*"
        if "## Arcos / Missões em Aberto" in texto_atual:
            partes = texto_atual.split("## Arcos / Missões em Aberto", 1)[1]
            if marker_log in partes:
                arcos_bloco = partes.split(marker_log, 1)[0].strip()
                if arcos_bloco:
                    arcos_md = arcos_bloco

        conteudo = (
            f"# Estado da Live — {canal}\n\n"
            "> Documento vivo atualizado a cada lote ou bloco processado. Serve de contexto contínuo para a IA entender missões, piadas recorrentes e arcos em andamento entre blocos de 10 minutos.\n\n"
            "## Estado Atual da Live\n\n"
            f"{estado_texto}\n\n"
            "## Arcos / Missões em Aberto\n\n"
            f"{arcos_md}\n\n"
            f"{marker_log}\n\n"
            f"{bloco_log}\n"
        )
        estado_path.write_text(conteudo, encoding="utf-8")
    except Exception as exc:
        print(f"[AUTO-CLIP] [AVISO] Falha ao atualizar estado_live.md: {exc}", file=sys.stderr)


# ==============================================================================
# ENGINE PRINCIPAL
# ==============================================================================

def _extract_transcript_snippet(
    transcript_segs: list[dict[str, Any]],
    center_sec: float,
    before_sec: float = 6.0,
    after_sec: float = 8.0,
    max_len: int = 80,
) -> str:
    """Extrai trecho falado próximo a um pico de áudio para nomear o clipe com contexto.

    Primeiro tenta dentro da janela [center - before_sec, center + after_sec].
    Se o gap de silêncio for maior que a janela (sem texto encontrado), usa o
    segmento mais próximo do centro como fallback, independente da distância.
    """
    if not transcript_segs:
        return ""

    texts: list[str] = []
    for s in transcript_segs:
        start = float(s.get("start", 0))
        end = float(s.get("end", start))
        if end >= (center_sec - before_sec) and start <= (center_sec + after_sec):
            t = str(s.get("text", "")).strip()
            if t:
                texts.append(t)

    if texts:
        return " ".join(texts).strip()[:max_len]

    # Fallback: gap de silêncio maior que a janela — pega o segmento com o midpoint
    # mais próximo do center, desde que perto (senão o nome do clipe não tem a ver com ele).
    def _dist(s: dict[str, Any]) -> float:
        return abs((float(s.get("start", 0)) + float(s.get("end", s.get("start", 0)))) / 2.0 - center_sec)

    best_seg = min(transcript_segs, key=_dist)
    if _dist(best_seg) > 20.0:
        return ""
    return str(best_seg.get("text", "")).strip()[:max_len]


_QUOTE_RE = re.compile(r"[\"'“”‘’«»]([^\"'“”‘’«»]{8,})[\"'“”‘’«»]")


def _norm_words(text: str) -> list[str]:
    import unicodedata

    t = unicodedata.normalize("NFKD", text.lower())
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.findall(r"[a-z0-9]+", t)


def _snap_ai_moment_to_quote(
    descricao: str,
    segundo: float,
    transcript_segs: list[dict[str, Any]],
) -> float:
    """A IA às vezes erra o segundo do momento, mas cita a fala certa.

    Se a descrição tem uma citação entre aspas, procura o trecho da transcrição que
    mais combina com ela e usa o início desse trecho. Sem citação/combinação, mantém.
    """
    m = _QUOTE_RE.search(descricao or "")
    if not m or not transcript_segs:
        return segundo
    quote = _norm_words(m.group(1))
    if len(quote) < 3:
        return segundo
    qset = set(quote)
    best_t, best_key = segundo, (0.0, 0)
    # Janela de 1-3 segmentos consecutivos (a citação pode cruzar segmentos);
    # no empate, a janela menor é a mais precisa.
    for i in range(len(transcript_segs)):
        words: list[str] = []
        for j in range(i, min(i + 3, len(transcript_segs))):
            words += _norm_words(str(transcript_segs[j].get("text", "")))
            key = (len(qset & set(words)) / len(qset), -(j - i))
            if key > best_key:
                best_key = key
                best_t = float(transcript_segs[i].get("start", segundo))
    best_ratio = best_key[0]
    return best_t if best_ratio >= 0.7 else segundo


def analyze_block(
    canal: str,
    video_path: Path,
    transcript_path: Path | None = None,
    config: dict[str, Any] | None = None,
    jogo: str | None = None,
) -> dict[str, Any]:
    """Analisa um bloco e retorna score final + lista de momentos detectados.

    Args:
        canal:            Nome do canal.
        video_path:       Caminho do .mkv a analisar.
        transcript_path:  JSON de transcrição (gerado por preparar_lote.py). Opcional.
        config:           Dicionário de padroes do canais.json. Se None, lê do arquivo.

    Returns:
        {
          "score": float,          # 0-100, score final ponderado
          "audio_score": float,
          "text_score": float,
          "ai_score": int | None,
          "momentos": [...],       # lista de {segundo, score, descricao, tipo}
          "video": str,            # nome do arquivo
          "canal": str,
        }
    """
    if config is None:
        cfg = load_channels_config()
        config = cfg.get("padroes", {})

    ai_backend = str(config.get("ai_backend", "desabilitado")).lower()
    min_score = float(config.get("auto_clip_min_score", 65))

    # Detecção de cenas (~40 s, só vídeo) roda em paralelo com áudio + IA; o plugin pega o
    # resultado mais adiante (ou já encontra pronto, se começou junto com o Whisper).
    try:
        from config import _CANCEL_LOCAL
        from plugins.scene_detector import prefetch_scene_times

        prefetch_scene_times(video_path, getattr(_CANCEL_LOCAL, "event", None))
    except Exception:
        pass

    # --- Audio ---
    audio_score, audio_timeline = analyze_audio(video_path, min_score=0.0)
    audio_peaks = [p for p in audio_timeline if p["score"] >= 50.0]

    # --- Transcript ---
    text_score = 0.0
    text_peaks: list[dict[str, Any]] = []
    transcript_segs: list[dict[str, Any]] = []
    transcript_lang = "pt"

    if transcript_path and transcript_path.exists():
        try:
            raw = json.loads(transcript_path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                transcript_segs = raw.get("segments", [])
                transcript_lang = str(raw.get("language") or raw.get("idioma") or "pt")
            else:
                transcript_segs = raw
            text_score = score_transcript(transcript_segs)
            text_peaks = score_transcript_peaks(transcript_segs)
        except Exception:
            pass

    # --- Chat ao vivo (.chat.jsonl) ---
    chat_score = 0.0
    chat_peaks: list[dict[str, Any]] = []
    chat_lang = transcript_lang
    chat_summary = ""
    chat_path = video_path.with_suffix(".chat.jsonl")
    if chat_path.exists():
        try:
            from chat_capture import analyze_chat_log

            chat_res = analyze_chat_log(
                chat_path,
                fallback_lang=transcript_lang,
                force_lang=transcript_lang if transcript_segs else None,
            )
            chat_score = float(chat_res.get("chat_score", 0.0))
            chat_peaks = chat_res.get("peaks", [])
            chat_lang = str(chat_res.get("lang") or transcript_lang)
            if chat_peaks:
                top_chat = sorted(chat_peaks, key=lambda p: p["score"], reverse=True)[:5]
                chat_lines = [
                    f"{format_mmss(p['segundo'])} ({p['msg_count']} msgs): {p['descricao']}"
                    for p in top_chat
                ]
                chat_summary = f"idioma={chat_lang} | picos: " + " ; ".join(chat_lines)
        except Exception:
            pass

    # --- AI (opcional) ---
    check_cancelled()
    ai_score: int | None = None
    ai_momentos: list[dict[str, Any]] = []
    resumo_bloco_ai = ""
    estado_atual_ai = ""

    if ai_backend in ("llamacpp", "api", "local", "local_custom") and transcript_segs:
        transcript_formatted = format_transcript_with_timestamps(transcript_segs)
        context = ""
        try:
            from config import ensure_channel_structure
            p_ch = ensure_channel_structure(canal)
            if p_ch["estado_live"].exists():
                context = p_ch["estado_live"].read_text(encoding="utf-8").strip()
        except Exception:
            pass

        if ai_backend == "llamacpp":
            try:
                from llama_manager import ensure_llama_server_running, llama_busy

                # llama_busy: a IA não é descarregada por ociosidade no meio da resposta
                with llama_busy():
                    llama_api_url = ensure_llama_server_running()
                    result = score_ai_api(
                        canal=canal,
                        transcript_text=transcript_formatted,
                        api_url=llama_api_url,
                        api_key="llamacpp",
                        modelo="local-gguf",
                        context=context,
                        jogo=jogo,
                        chat_summary=chat_summary,
                        timeout=180,
                    )
            except Exception as exc:
                result = {"score": None, "momentos": [], "error": str(exc), "success": False}
        elif ai_backend == "api":
            result = score_ai_api(
                canal=canal,
                transcript_text=transcript_formatted,
                api_url=str(config.get("ai_api_url", "")),
                api_key=str(config.get("ai_api_key", "")),
                modelo=str(config.get("ai_modelo", "")),
                context=context,
                jogo=jogo,
                chat_summary=chat_summary,
            )
        else:  # local (Ollama)
            result = score_ai_ollama(
                canal=canal,
                transcript_text=transcript_formatted,
                modelo=str(config.get("ai_modelo", "gemma3:4b")),
                ollama_url=str(config.get("ai_local_url", "http://localhost:11434")),
                context=context,
                jogo=jogo,
            )
        if result.get("success") and result.get("score") is not None:
            ai_score = int(result["score"])
            ai_momentos = result.get("momentos", [])
            resumo_bloco_ai = str(result.get("resumo_bloco") or "")
            estado_atual_ai = str(result.get("estado_atual") or "")
            if resumo_bloco_ai:
                atualizar_estado_live_incremental(canal, video_path.stem, resumo_bloco_ai, estado_atual_ai)
        else:
            err = result.get("error", "resposta vazia")
            print(f"[AUTO-CLIP] [AVISO] IA ({ai_backend}) não respondeu ({err}). Usando pontuação áudio/texto.", file=sys.stderr)

    # --- Score final ponderado ---
    if ai_score is not None:
        if chat_score > 0:
            final_score = audio_score * 0.25 + text_score * 0.25 + chat_score * 0.15 + ai_score * 0.35
        else:
            final_score = audio_score * 0.3 + text_score * 0.3 + ai_score * 0.4
    elif text_score > 0:
        if chat_score > 0:
            final_score = audio_score * 0.4 + text_score * 0.4 + chat_score * 0.2
        else:
            # Transcricao disponivel: peso igual entre audio e texto
            final_score = audio_score * 0.5 + text_score * 0.5
    else:
        # Sem transcricao: score baseado no audio; se ha picos bons individualmente,
        # eleva o score global para refletir que o video tem momentos clipaveis.
        peak_scores = [p["score"] for p in audio_peaks] if audio_peaks else []
        if peak_scores:
            best_peak = max(peak_scores)
            final_score = max(audio_score, best_peak * 0.75)
        else:
            final_score = audio_score
        if chat_score > 0:
            final_score = final_score * 0.75 + chat_score * 0.25
    final_score = round(min(100.0, final_score), 1)

    # --- Consolidar momentos ---
    # Coleta todos os picos de audio com score >= 50 como candidatos.
    # O score global (final_score) decide se o video e clipavel; nao filtramos
    # candidatos por min_score aqui para nao perder momentos quando so ha audio.
    momentos: list[dict[str, Any]] = []

    for peak in audio_peaks:
        if peak["score"] >= 50:
            seg = int(peak["segundo"])
            m_label = f"{seg // 60}m{seg % 60:02d}s"
            snippet = _extract_transcript_snippet(transcript_segs, float(peak["segundo"]))
            momentos.append({
                "segundo": peak["segundo"],
                "score": peak["score"],
                "tipo": "audio_peak",
                "descricao": snippet if snippet else f"momento_{m_label}",
            })

    for peak in text_peaks:
        # text_peaks já vem filtrado com window_score >= 30 em score_transcript_peaks
        if peak["score"] >= 50:
            momentos.append({
                "segundo": peak["segundo"],
                "score": peak["score"],
                "tipo": "text_peak",
                "descricao": peak.get("texto", "")[:100],
            })

    for m in ai_momentos:
        momentos.append({
            "segundo": _snap_ai_moment_to_quote(
                str(m.get("descricao", "")), float(m.get("segundo", 0)), transcript_segs
            ),
            "score": float(m.get("score", ai_score or 50)),
            "tipo": "ai",
            "descricao": str(m.get("descricao", "")),
        })

    for cp in chat_peaks:
        if cp["score"] >= 50:
            snippet = _extract_transcript_snippet(transcript_segs, float(cp["segundo"]))
            desc = snippet if snippet else str(cp.get("descricao") or "pico_chat")
            momentos.append({
                "segundo": cp["segundo"],
                "score": cp["score"],
                "tipo": "chat_peak",
                "descricao": desc[:100],
            })

    # --- Plugins (Scene Change, OCR na tela, Gemma Vision, etc) ---
    check_cancelled()
    plugin_moments: list[dict[str, Any]] = []
    visual_score = 0.0
    try:
        from plugins import PluginManager
        pm = PluginManager()
        frames_list: list[Path] = []
        stem = video_path.stem
        for p_dir in (video_path.parent, video_path.parent.parent):
            f_dir = p_dir / "frames"
            if f_dir.exists():
                frames_list = sorted(f_dir.glob(f"*{stem}*.jpg"))
                if frames_list:
                    break
        plugin_cfg = dict(config or {})
        if jogo:
            plugin_cfg["jogo"] = jogo
        full_transcript_txt = " ".join(str(s.get("text", "")) for s in transcript_segs)
        p_moments = pm.run_all(
            canal=canal,
            video_path=video_path,
            frames=frames_list,
            transcript_text=full_transcript_txt,
            config=plugin_cfg,
        )
        for pm_item in p_moments:
            plugin_moments.append(pm_item)
            momentos.append(pm_item)
            if pm_item.get("score", 0) > final_score:
                final_score = round(max(final_score, pm_item["score"] * 0.9), 1)
        if plugin_moments:
            visual_score = round(max(float(m.get("score", 0.0)) for m in plugin_moments), 1)
    except Exception:
        pass

    duration_sec = 0.0
    if transcript_segs:
        duration_sec = max(float(s.get("end", 0.0)) for s in transcript_segs)
    if audio_timeline:
        duration_sec = max(duration_sec, max(float(p.get("segundo", 0.0)) for p in audio_timeline))
    timeline_series = _build_timeline_series(
        audio_timeline,
        text_peaks,
        chat_peaks,
        plugin_moments,
        duration_sec,
    )

    # Remove duplicatas próximas (< 10s de distância), mantém maior score
    momentos.sort(key=lambda x: x["segundo"])
    deduped: list[dict[str, Any]] = []
    for m in momentos:
        if deduped and abs(m["segundo"] - deduped[-1]["segundo"]) < 10:
            if m["score"] > deduped[-1]["score"]:
                deduped[-1] = m
        else:
            deduped.append(m)

    return {
        "score": final_score,
        "audio_score": audio_score,
        "text_score": text_score,
        "has_transcript": bool(transcript_segs),
        # A transcrição foi feita (mesmo que o Whisper não tenha achado fala): evita reanálises em loop.
        "transcricao_usada": bool(transcript_path and transcript_path.exists()),
        "chat_score": chat_score,
        "visual_score": visual_score,
        "chat_lang": chat_lang,
        "ai_score": ai_score,
        "duration_sec": round(duration_sec, 1),
        "resumo_bloco": resumo_bloco_ai,
        "estado_atual": estado_atual_ai,
        "momentos": deduped,
        "timeline_series": timeline_series,
        "video": video_path.name,
        "canal": canal,
    }


def save_auto_markers(canal: str, block_stem: str, analysis: dict[str, Any]) -> Path:
    """Salva a análise em 05_cortes_extraidos/<bloco>/analise.json (junto dos clipes do bloco).

    Assim, apagar a pasta de cortes do bloco também apaga a análise do Clipes & Analytics.
    """
    safe = sanitize_channel_name(canal)
    out = block_analysis_path(safe, block_stem)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(analysis, indent=2, ensure_ascii=False), encoding="utf-8")
    # Remove a cópia antiga (marcadores_automaticos/) para não ficar análise órfã.
    legacy = ensure_channel_structure(safe)["root"] / "marcadores_automaticos" / f"{Path(block_stem).stem}.json"
    legacy.unlink(missing_ok=True)
    return out


# ==============================================================================
# CLI
# ==============================================================================

def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Detecta momentos interessantes em blocos de live.")
    p.add_argument("--canal", required=True, help="Nome do canal.")
    p.add_argument("--bloco", help="Caminho completo do arquivo .mkv a analisar.")
    p.add_argument("--todos", action="store_true", help="Analisa todos os blocos em 02_para_processar/.")
    return p.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    cfg = load_channels_config()
    padroes = cfg.get("padroes", {})

    canal = sanitize_channel_name(args.canal)
    paths = ensure_channel_structure(canal)
    fila = paths["02_para_processar"]
    pre_dir = paths["transcricoes"]

    targets: list[Path] = []
    if args.bloco:
        targets = [Path(args.bloco)]
    elif args.todos:
        targets = [p for p in sorted(fila.iterdir()) if p.suffix.lower() in VIDEO_EXTENSIONS]
    else:
        print("Informe --bloco ou --todos.")
        return 1

    for video_path in targets:
        transcript_path = pre_dir / f"{video_path.stem}.json" if pre_dir.exists() else None
        print(f"Analisando: {video_path.name}")
        result = analyze_block(canal, video_path, transcript_path, padroes)
        out = save_auto_markers(canal, video_path.stem, result)
        score_str = f"{result['score']:.0f}/100"
        momentos_count = len(result["momentos"])
        print(f"  Score: {score_str} | Momentos detectados: {momentos_count} → {out.name}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
