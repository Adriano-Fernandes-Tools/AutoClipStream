"""Configurações centralizadas e utilitários compartilhados do projeto Stream-clipping.

Reúne caminhos do projeto, configurações de gravação, transcrição (faster-whisper),
extração de grades de frames, tipos/cores de marcadores para o Premiere Pro e
configurações de detecção automática de momentos interessantes (modo automático).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import unicodedata
import urllib.request
from pathlib import Path
from typing import Any, Callable

# ==============================================================================
# CAMINHOS DO PROJETO (SUPORTA MODO DEV E MODO INSTALADO / CONGELADO)
# ==============================================================================

IS_FROZEN: bool = bool(getattr(sys, "frozen", False))


def _is_dir_writable(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        probe = path / ".write_probe.tmp"
        probe.write_text("ok", encoding="utf-8")
        probe.unlink(missing_ok=True)
        return True
    except Exception:
        return False


if IS_FROZEN:
    PROJECT_ROOT = Path(sys.executable).resolve().parent
    BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", PROJECT_ROOT)).resolve()
    SCRIPTS_DIR = BUNDLE_DIR / "scripts" if (BUNDLE_DIR / "scripts").is_dir() else BUNDLE_DIR
    MARKETING_DIR = (
        BUNDLE_DIR / "marketing"
        if (BUNDLE_DIR / "marketing").is_dir()
        else PROJECT_ROOT / "marketing"
    )
    CANAIS_EXAMPLE_FILE = (
        BUNDLE_DIR / "canais.example.json"
        if (BUNDLE_DIR / "canais.example.json").exists()
        else PROJECT_ROOT / "canais.example.json"
    )
else:
    PROJECT_ROOT = Path(__file__).resolve().parent.parent
    BUNDLE_DIR = PROJECT_ROOT
    SCRIPTS_DIR = PROJECT_ROOT / "scripts"
    MARKETING_DIR = PROJECT_ROOT / "marketing"
    CANAIS_EXAMPLE_FILE = PROJECT_ROOT / "canais.example.json"


def _resolve_data_root() -> Path:
    env_override = os.environ.get("AUTOCLIPSTREAM_DATA_DIR", "").strip()
    if env_override:
        p = Path(env_override).expanduser()
        p.mkdir(parents=True, exist_ok=True)
        return p

    if not IS_FROZEN and _is_dir_writable(PROJECT_ROOT):
        return PROJECT_ROOT

    if IS_FROZEN and (PROJECT_ROOT / "portable.marker").exists() and _is_dir_writable(PROJECT_ROOT):
        return PROJECT_ROOT

    local_app_data = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    data_dir = local_app_data / "AutoClipStream"
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


DATA_ROOT: Path = _resolve_data_root()
BIN_DIR: Path = DATA_ROOT / "bin"
MODELS_DIR: Path = DATA_ROOT / "models"
CANAIS_CONFIG_FILE: Path = DATA_ROOT / "canais.json"

# Modelos públicos (faster-whisper) não exigem HF_TOKEN: silencia o aviso
# "You are sending unauthenticated requests to the HF Hub" e a telemetria.
os.environ.setdefault("HF_HUB_VERBOSITY", "error")
os.environ.setdefault("HF_HUB_DISABLE_TELEMETRY", "1")

if IS_FROZEN:
    _hf_cache = MODELS_DIR / "huggingface"
    _hf_cache.mkdir(parents=True, exist_ok=True)
    # HF_HOME causes huggingface_hub to store blobs under HF_HOME/hub/,
    # so HF_HUB_CACHE must point to that same subdirectory so ctranslate2
    # resolves relative symlinks (../../blobs/...) correctly when loading.
    _hf_hub_cache = _hf_cache / "hub"
    _hf_hub_cache.mkdir(parents=True, exist_ok=True)
    os.environ.setdefault("HF_HOME", str(_hf_cache))
    os.environ.setdefault("HF_HUB_CACHE", str(_hf_hub_cache))
    os.environ.setdefault("HF_HUB_DISABLE_SYMLINKS_WARNING", "1")
    os.environ.setdefault("HF_HUB_DISABLE_XET", "1")
    if "SSL_CERT_FILE" not in os.environ:
        try:
            import certifi

            _ca_bundle = certifi.where()
            if Path(_ca_bundle).exists():
                os.environ["SSL_CERT_FILE"] = _ca_bundle
                os.environ["REQUESTS_CA_BUNDLE"] = _ca_bundle
        except Exception:
            pass


def get_canais_dir() -> Path:
    """Retorna o diretório base de canais configurado em canais.json ou o padrão em DATA_ROOT."""
    try:
        if CANAIS_CONFIG_FILE.exists():
            data = json.loads(CANAIS_CONFIG_FILE.read_text(encoding="utf-8-sig"))
            custom = str(data.get("padroes", {}).get("diretorio_canais", "")).strip()
            if custom:
                p = Path(custom)
                p.mkdir(parents=True, exist_ok=True)
                return p
    except Exception:
        pass
    return DATA_ROOT / "canais"


CANAIS_DIR = get_canais_dir()

# ==============================================================================
# BINÁRIOS EXTERNOS
# ==============================================================================


def _resolve_binary(binary_name: str) -> str:
    """Resolve executable path across app bin dirs, PATH, and standard Windows locations."""
    exe_name = f"{binary_name}.exe" if not binary_name.lower().endswith(".exe") else binary_name
    local_candidates = (
        BIN_DIR / "ffmpeg" / exe_name,
        BIN_DIR / exe_name,
        PROJECT_ROOT / "bin" / "ffmpeg" / exe_name,
        PROJECT_ROOT / "bin" / exe_name,
        BUNDLE_DIR / "bin" / "ffmpeg" / exe_name,
        BUNDLE_DIR / "bin" / exe_name,
    )
    for cand in local_candidates:
        if cand.exists() and cand.is_file():
            return str(cand)

    found = shutil.which(binary_name) or shutil.which(exe_name)
    if found:
        return found

    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        winget_root = Path(local_app_data) / "Microsoft" / "WinGet" / "Packages"
        if winget_root.is_dir():
            matches = list(winget_root.glob(f"**/{exe_name}"))
            if matches:
                return str(matches[0])

    user_home = Path.home()
    spotdl_path = user_home / ".spotdl" / exe_name
    if spotdl_path.exists():
        return str(spotdl_path)

    standard_path = Path(r"C:\ffmpeg\bin") / exe_name
    if standard_path.exists():
        return str(standard_path)

    return binary_name


FFMPEG_BIN = _resolve_binary("ffmpeg")
FFPROBE_BIN = _resolve_binary("ffprobe")
SUBPROCESS_FLAGS: int = getattr(subprocess, "CREATE_NO_WINDOW", 0)


def refresh_ffmpeg_paths() -> tuple[str, str]:
    """Re-resolves ffmpeg/ffprobe paths after runtime installation and adds to PATH."""
    global FFMPEG_BIN, FFPROBE_BIN
    FFMPEG_BIN = _resolve_binary("ffmpeg")
    FFPROBE_BIN = _resolve_binary("ffprobe")
    for bin_path in (FFMPEG_BIN, FFPROBE_BIN):
        p = Path(bin_path)
        if p.exists():
            bin_dir = str(p.parent)
            cur_path = os.environ.get("PATH", "")
            if bin_dir not in cur_path.split(os.pathsep):
                os.environ["PATH"] = f"{bin_dir}{os.pathsep}{cur_path}" if cur_path else bin_dir
    return FFMPEG_BIN, FFPROBE_BIN


refresh_ffmpeg_paths()


def get_ffmpeg_bin() -> str:
    """Returns currently resolved FFmpeg executable path."""
    return FFMPEG_BIN


def get_ffprobe_bin() -> str:
    """Returns currently resolved FFprobe executable path."""
    return FFPROBE_BIN

# ==============================================================================
# ESTRUTURA DE PASTAS POR CANAL
# ==============================================================================

CHANNEL_SUBDIRS: tuple[str, ...] = (
    "01_gravando",
    "02_para_processar",
    "03_em_processamento",
    "04_para_edicao",
    "05_cortes_extraidos",
    "06_arquivo_descartados",
    "_historico_lotes",
)

# ==============================================================================
# GRAVAÇÃO E ARQUIVOS
# ==============================================================================

DEFAULT_SEGMENT_MINUTES = 10
DEFAULT_QUALITY = "best"
DEFAULT_RECONNECT_SECONDS = 30
DEFAULT_TRANSCRIPTION_MODE = "manual"
PRE_TRANSCRICOES_DIRNAME = "_pre_transcricoes"
VIDEO_EXTENSIONS: tuple[str, ...] = (".mkv", ".mp4", ".ts", ".mov")

# ==============================================================================
# DETECÇÃO AUTOMÁTICA DE MOMENTOS INTERESSANTES
# ==============================================================================

# Modo de análise: "blocos" (manual, acumula blocos) ou "automatico" (processa assim que fecha)
DEFAULT_ANALYSIS_MODE = "blocos"
DEFAULT_MODO_CORTE = "automatico"
DEFAULT_MODO_LOTE = "manual"

# Backend de AI: "desabilitado", "llamacpp" (integrado), "local" (Ollama) ou "api" (OpenAI-compatible)
DEFAULT_AI_BACKEND = "desabilitado"
DEFAULT_CHAT_CAPTURE_ENABLED = True

# Score mínimo (0-100) para gerar um marcador automático
DEFAULT_AUTO_CLIP_SCORE = 65

# Deletar bloco original (.mkv) após gerar os cortes para economizar espaço em disco
DEFAULT_DELETE_BLOCK_AFTER_CLIP = False

# Palavras-chave de impacto que aumentam o score textual (regex case-insensitive)
IMPACT_KEYWORDS_RE = re.compile(
    r"\b("
    r"caral+ho|cara+l+h+o|krl|kkk+|hauha+|rsrs+|hue+|mano+|"
    r"q(ue|e)+|isso a[íi]|chapei|isnano|lend[áa]rio|imposs[íi]vel|"
    r"olh[ao] isso|n[ãa]o acredito|meu deus|nossa|perfeito|inacredit[áa]vel|"
    r"clip(a|ou|ei|isso)|clippa|salv(a|ou|ei)|grav(a|ou|ei) isso|"
    r"ganhei|matei|eliminei|first blood|clutch|ace|fl(ick|ick)|"
    r"rota[çc][ãa]o|rotina|arrumei|consertei|quebrei|top demais"
    r")\b",
    re.IGNORECASE | re.UNICODE,
)

# ==============================================================================
# TRANSCRIÇÃO (FASTER-WHISPER) — BASEADO EM transcricao_whisper_v4.py
# ==============================================================================

WHISPER_MODEL = "large-v3-turbo"
WHISPER_DEVICE = "auto"
WHISPER_COMPUTE_TYPE = "auto"
WHISPER_BEAM_SIZE = 5
WHISPER_LANGUAGE: str | None = "pt"
VAD_ENABLED = True
VAD_THRESHOLD = 0.55
VAD_MIN_SPEECH_MS = 120
VAD_MIN_SILENCE_MS = 280
VAD_SPEECH_PAD_MS = 50

FILTRAR_ALUCINACOES = True
ALUCINACOES_WHISPER: tuple[str, ...] = (
    r"legendas?\s+(por\s+|pela\s+)?adriana\s+zanotto",
    r"adriana\s+zanotto",
    r"legendas?\s+pela\s+comunidade\s+amara\.?\s*org",
    r"amara\.org",
)
ALUCINACOES_RE = re.compile("|".join(ALUCINACOES_WHISPER), re.IGNORECASE)

# ==============================================================================
# FRAMES VISUAIS E CONTEXTO ENTRE BLOCOS
# ==============================================================================

FRAME_INTERVAL_SECONDS = 15
GRID_COLS = 4
GRID_ROWS = 5
THUMB_WIDTH = 320
THUMB_HEIGHT = 180
OVERLAP_CONTEXT_SECONDS = 90

# ==============================================================================
# MARCADORES DO PREMIERE PRO (pproColor validados em modo_A_gerar_xml.py)
# ==============================================================================

MARKER_TYPES: dict[str, tuple[str, int | None]] = {
    "corte_forte": ("Corte forte", None),              # Verde padrão Premiere
    "climax": ("Clímax / Imperdível", 4281740498),     # Vermelho
    "possivel_corte": ("Possível corte", 4281049552),  # Amarelo
    "momento_visual": ("Destaque visual", 4294741314), # Azul
    "manual": ("Marcador manual", 4294741314),         # Azul (mesmo código do modo_A)
    "continuacao": ("Continua / Emenda", 4280578025),  # Laranja
}

# ==============================================================================
# TEMPLATE DO DOCUMENTO DE ESTADO DA LIVE
# ==============================================================================

ESTADO_LIVE_TEMPLATE = """# Estado da Live — {channel}

> Documento vivo atualizado a cada lote processado. Serve de contexto contínuo para a IA entender missões, piadas recorrentes e arcos em andamento entre blocos de 10 minutos.

## Estado Atual da Live

*(Nenhuma rodada analisada ainda.)*

## Arcos / Missões em Aberto

- *(Nenhum arco registrado ainda.)*

## Log Cronológico por Rodada

*(O histórico das rodadas aparecerá aqui.)*
"""


# ==============================================================================
# HELPERS
# ==============================================================================


def sanitize_channel_name(name: str) -> str:
    """Converte o nome do canal em um identificador seguro para pastas e arquivos."""
    normalized = unicodedata.normalize("NFKD", (name or "").strip())
    ascii_text = normalized.encode("ascii", "ignore").decode("ascii")
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", ascii_text).strip(" .")
    return cleaned or "canal"


def ensure_channel_structure(channel_name: str) -> dict[str, Path]:
    """Garante todas as subpastas e arquivos iniciais do canal em canais/<canal>/."""
    safe_name = sanitize_channel_name(channel_name)
    channel_root = get_canais_dir() / safe_name
    channel_root.mkdir(parents=True, exist_ok=True)

    paths: dict[str, Path] = {
        "name": Path(safe_name),
        "root": channel_root,
        "estado_live": channel_root / "estado_live.md",
        "ultimo_contexto": channel_root / "_ultimo_contexto.json",
        "registro_gravacoes": channel_root / "registro_gravacoes.jsonl",
        "marcadores_manuais": channel_root / "marcadores_manuais.json",
    }

    for subdir in CHANNEL_SUBDIRS:
        dir_path = channel_root / subdir
        dir_path.mkdir(parents=True, exist_ok=True)
        paths[subdir] = dir_path

    if not paths["estado_live"].exists():
        paths["estado_live"].write_text(
            ESTADO_LIVE_TEMPLATE.format(channel=safe_name),
            encoding="utf-8",
        )

    return paths


def load_channels_config(config_path: Path | None = None) -> dict[str, Any]:
    """Lê o arquivo canais.json e retorna o dicionário normalizado.
    Se canais.json não existir, inicializa copiando o canais.example.json.
    """
    path = config_path or CANAIS_CONFIG_FILE
    if not path.exists():
        if CANAIS_EXAMPLE_FILE.exists() and path == CANAIS_CONFIG_FILE:
            try:
                shutil.copy2(CANAIS_EXAMPLE_FILE, CANAIS_CONFIG_FILE)
            except Exception:
                pass
        if not path.exists():
            return {"padroes": {"modo_transcricao": DEFAULT_TRANSCRIPTION_MODE}, "canais": []}

    raw_text = path.read_text(encoding="utf-8-sig")
    data = json.loads(raw_text)
    if not isinstance(data, dict):
        raise ValueError(f"Configuração inválida em {path}: esperado objeto JSON.")
    data.setdefault("padroes", {})
    if isinstance(data["padroes"], dict):
        data["padroes"].setdefault("modo_transcricao", DEFAULT_TRANSCRIPTION_MODE)
    data.setdefault("canais", [])
    return data


def format_hms(seconds: float) -> str:
    """Formata segundos como HH:MM:SS (ou MM:SS se desejar leitura curta, aqui sempre HH:MM:SS)."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    return f"{hours:02d}:{minutes:02d}:{secs:02d}"


def format_mmss(seconds: float) -> str:
    """Formata segundos como MM:SS (ou H:MM:SS quando passa de 1 hora)."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def format_srt_time(seconds: float) -> str:
    """Converte segundos para o formato de timecode SRT (HH:MM:SS,mmm)."""
    ms_total = max(0, int(round(seconds * 1000)))
    hours, rem = divmod(ms_total, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, ms = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{ms:03d}"


def clamp_whisper_word_span(
    word_text: str,
    start: float,
    end: float,
    prev_end: float = 0.0,
) -> tuple[float, float]:
    """Limits an overly stretched Whisper word start so silence does not show future words."""
    s = max(prev_end, float(start))
    e = max(s + 0.05, float(end))
    bare = re.sub(r"[^A-Za-z0-9À-ÿ]", "", word_text or "")
    max_plausible = min(1.25, 0.35 + 0.08 * max(1, len(bare)))
    if (e - s) > max_plausible:
        # Whisper anchors the end of spoken words well after pauses, but pulls start backward into silence.
        s = max(prev_end, e - max_plausible)
    return round(s, 3), round(e, 3)


def split_whisper_segment_by_words(
    words: list[Any],
    fallback_start: float,
    fallback_end: float,
    fallback_text: str,
    max_gap_sec: float = 0.35,
    max_words: int = 8,
    max_chars: int = 44,
) -> list[dict[str, Any]]:
    """Splits a Whisper segment into natural subtitle phrases across silence gaps."""
    clean_fallback = (fallback_text or "").strip()
    if not words:
        if not clean_fallback:
            return []
        s, e = clamp_whisper_word_span(clean_fallback, fallback_start, fallback_end)
        # Do not keep long fallback spans for short lines
        word_cnt = max(1, len(clean_fallback.split()))
        max_line = min(4.5, 0.45 * word_cnt + 0.6)
        if (e - s) > max_line:
            s = max(float(fallback_start), e - max_line)
        return [{"start": round(s, 2), "end": round(e, 2), "text": clean_fallback}]

    phrases: list[dict[str, Any]] = []
    cur_tokens: list[str] = []
    cur_start: float | None = None
    cur_end: float = 0.0
    prev_end: float = 0.0

    for w in words:
        tok = (getattr(w, "word", None) or "").strip()
        if not tok:
            continue
        w_start, w_end = clamp_whisper_word_span(tok, float(w.start), float(w.end), prev_end=prev_end)

        if cur_tokens:
            gap = w_start - cur_end
            cur_len = sum(len(t) for t in cur_tokens) + len(cur_tokens) - 1
            should_split = (
                gap >= max_gap_sec
                or len(cur_tokens) >= max_words
                or (cur_len + 1 + len(tok) > max_chars and gap >= 0.08)
            )
            if should_split:
                phrase_txt = re.sub(r"\s+([,.!?;:])", r"\1", " ".join(cur_tokens)).strip()
                if phrase_txt:
                    phrases.append({
                        "start": round(cur_start if cur_start is not None else cur_end, 2),
                        "end": round(cur_end, 2),
                        "text": phrase_txt,
                    })
                cur_tokens = []
                cur_start = None

        if cur_start is None:
            cur_start = w_start
        cur_tokens.append(tok)
        cur_end = max(w_end, w_start + 0.05)
        prev_end = cur_end

    if cur_tokens:
        phrase_txt = re.sub(r"\s+([,.!?;:])", r"\1", " ".join(cur_tokens)).strip()
        if phrase_txt:
            phrases.append({
                "start": round(cur_start if cur_start is not None else cur_end, 2),
                "end": round(cur_end, 2),
                "text": phrase_txt,
            })

    return phrases


def gerar_srt_trecho(
    segments: list[dict[str, Any]],
    inicio_seg: float,
    duracao_seg: float,
    destino_srt: Path,
) -> bool:
    """Gera um arquivo .srt com timestamps relativos ao clipe (iniciando em 00:00:00)."""
    fim_seg = inicio_seg + duracao_seg
    linhas: list[str] = []
    idx = 1
    for seg in segments:
        s_start = float(seg.get("start", 0.0))
        s_end = float(seg.get("end", 0.0))
        text = str(seg.get("text", "")).strip()
        if not text:
            continue
        if s_end > inicio_seg and s_start < fim_seg:
            rel_start = max(0.0, s_start - inicio_seg)
            rel_end = min(duracao_seg, s_end - inicio_seg)
            if rel_end > rel_start:
                linhas.append(str(idx))
                linhas.append(f"{format_srt_time(rel_start)} --> {format_srt_time(rel_end)}")
                linhas.append(text)
                linhas.append("")
                idx += 1
    if linhas:
        destino_srt.write_text("\n".join(linhas), encoding="utf-8")
        return True
    return False


def list_channel_names() -> list[str]:
    """Lista os nomes de canais existentes na pasta canais/."""
    base = get_canais_dir()
    if not base.exists():
        return []
    return sorted(
        p.name
        for p in base.iterdir()
        if p.is_dir() and not p.name.startswith(".")
    )


def get_python_console_exe() -> str:
    """Retorna python.exe mesmo quando o servidor foi iniciado via pyw/pythonw.exe."""
    exe = Path(sys.executable)
    if exe.name.lower() == "pythonw.exe":
        console_exe = exe.with_name("python.exe")
        if console_exe.exists():
            return str(console_exe)
    return str(exe)


def build_script_command(script_name: str, *args: str) -> list[str]:
    """Returns subprocess command for an internal script (source or frozen .exe)."""
    stem = script_name[:-3] if script_name.endswith(".py") else script_name
    if IS_FROZEN:
        return [sys.executable, "--worker", stem, *args]
    return [get_python_console_exe(), "-u", str(SCRIPTS_DIR / f"{stem}.py"), *args]


def build_module_command(module_name: str, *args: str) -> list[str]:
    """Returns subprocess command to run a Python module in source or frozen mode."""
    if IS_FROZEN:
        return [sys.executable, "--module", module_name, *args]
    return [get_python_console_exe(), "-m", module_name, *args]


def load_manual_markers(channel_name: str) -> list[dict[str, Any]]:
    """Lê a lista de marcadores manuais ao vivo do canal (retorna [] se não existir)."""
    safe_name = sanitize_channel_name(channel_name)
    path = get_canais_dir() / safe_name / "marcadores_manuais.json"
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return [m for m in data if isinstance(m, dict)] if isinstance(data, list) else []
    except Exception:
        return []


def save_manual_markers(channel_name: str, markers: list[dict[str, Any]]) -> None:
    """Salva atomicamente a lista de marcadores manuais em marcadores_manuais.json."""
    paths = ensure_channel_structure(channel_name)
    target = paths["marcadores_manuais"]
    tmp = target.with_suffix(".json.tmp")
    tmp.write_text(
        json.dumps(markers, indent=2, ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    os.replace(str(tmp), str(target))


# ==============================================================================
# DETECÇÃO AUTOMÁTICA DE CATEGORIA/JOGO DA LIVE
# ==============================================================================

STREAM_CATEGORY_CACHE: dict[str, dict[str, Any]] = {}
_PENDING_CATEGORY_CHECKS: set[str] = set()
_CATEGORY_LOCK = threading.Lock()


def _query_streamlink_category(clean_url: str) -> None:
    raw_cat = ""
    tag = "geral"
    title = ""
    live: bool | None = None  # None = não foi possível verificar (rede/timeout)
    cmd = build_module_command("streamlink", "--json", clean_url)
    try:
        res = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=12,
            creationflags=SUBPROCESS_FLAGS,
        )
        data: dict[str, Any] = {}
        if res.stdout:
            try:
                parsed = json.loads(res.stdout)
                data = parsed if isinstance(parsed, dict) else {}
            except ValueError:
                data = {}
        if res.returncode == 0 and data.get("streams"):
            live = True
            meta = data.get("metadata") or {}
            raw_cat = str(meta.get("category") or "").strip()
            title = str(meta.get("title") or "").strip()
        elif "error" in data:
            err = str(data.get("error") or "").lower()
            # "No playable streams found" = canal offline; outros erros = status desconhecido
            live = False if ("no playable streams" in err or "offline" in err or "not live" in err) else None
    except Exception:
        live = None

    if raw_cat:
        lower = raw_cat.lower()
        if "grand theft auto" in lower or "gta" in lower:
            tag = "gta"
        elif "fortnite" in lower:
            tag = "fortnite"
        elif any(k in lower for k in ("valorant", "counter-strike", "cs2", "call of duty", "apex", "overwatch")):
            tag = "fps"
        elif "league of legends" in lower or "teamfight" in lower:
            tag = "lol"
        else:
            slug = re.sub(r"[^\w]+", "-", lower).strip("-")
            if MARKETING_DIR.exists() and (MARKETING_DIR / slug).is_dir():
                tag = slug
            else:
                tag = "geral"

    with _CATEGORY_LOCK:
        prev = STREAM_CATEGORY_CACHE.get(clean_url) or {}
        STREAM_CATEGORY_CACHE[clean_url] = {
            "raw": raw_cat or (str(prev.get("raw", "")) if live is None else ""),
            "tag": tag if (raw_cat or live is not None) else str(prev.get("tag", "geral")),
            "title": title,
            # Falha temporária (rede) mantém o último status conhecido em vez de virar "offline".
            "live": live if live is not None else prev.get("live"),
            "timestamp": time.time(),
        }
        _PENDING_CATEGORY_CHECKS.discard(clean_url)


def get_live_status(url: str) -> dict[str, Any]:
    """Último status conhecido da live (da mesma consulta usada para o jogo).

    Retorna {'live': True/False/None, 'title': str, 'checked_at': float}. None = ainda não verificado.
    """
    clean_url = (url or "").strip()
    with _CATEGORY_LOCK:
        cached = STREAM_CATEGORY_CACHE.get(clean_url) or {}
    return {
        "live": cached.get("live"),
        "title": str(cached.get("title") or ""),
        "checked_at": float(cached.get("timestamp") or 0),
    }


def detect_stream_category(url: str, cache_ttl: float = 300.0, block: bool = False) -> dict[str, str]:
    """Detecta categoria/jogo ao vivo via streamlink com cache em memória.

    Por padrão (block=False), não trava a requisição HTTP: retorna o cache atual imediatamente
    e faz a busca em segundo plano para que a tela abra instantaneamente.
    Retorna {'raw': 'Grand Theft Auto VI', 'tag': 'gta'}.
    """
    clean_url = (url or "").strip()
    if not clean_url or "exemplo" in clean_url.lower():
        return {"raw": "", "tag": "geral"}

    now = time.time()
    with _CATEGORY_LOCK:
        cached = STREAM_CATEGORY_CACHE.get(clean_url)
        is_fresh = cached and (now - float(cached.get("timestamp", 0)) < cache_ttl)
        if is_fresh:
            return {"raw": str(cached.get("raw", "")), "tag": str(cached.get("tag", "geral"))}

        if clean_url in _PENDING_CATEGORY_CHECKS:
            if cached:
                return {"raw": str(cached.get("raw", "")), "tag": str(cached.get("tag", "geral"))}
            return {"raw": "", "tag": "geral"}

        _PENDING_CATEGORY_CHECKS.add(clean_url)

    if block:
        _query_streamlink_category(clean_url)
        with _CATEGORY_LOCK:
            res = STREAM_CATEGORY_CACHE.get(clean_url, {"raw": "", "tag": "geral"})
            return {"raw": str(res.get("raw", "")), "tag": str(res.get("tag", "geral"))}
    else:
        t = threading.Thread(
            target=_query_streamlink_category,
            args=(clean_url,),
            daemon=True,
            name=f"cat-detector-{clean_url[-12:]}",
        )
        t.start()
        if cached:
            return {"raw": str(cached.get("raw", "")), "tag": str(cached.get("tag", "geral"))}
        return {"raw": "", "tag": "geral"}


def download_file_atomic(
    url: str,
    dest_path: Path,
    label: str,
    *,
    on_progress: Callable[[str], None] | None = None,
    on_percent: Callable[[int, str], None] | None = None,
    timeout: int = 60,
) -> Path:
    """Downloads a remote file atomically (.part -> target) while reporting progress."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(dest_path.suffix + ".part")
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "AutoClipStream/1.0"},
    )
    last_log_pct = -10
    last_ui_pct = -1
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        total = int(resp.headers.get("Content-Length") or 0)
        downloaded = 0
        with tmp_path.open("wb") as fp:
            while True:
                chunk = resp.read(1024 * 512)
                if not chunk:
                    break
                fp.write(chunk)
                downloaded += len(chunk)
                if total > 0:
                    pct = int((downloaded * 100) / total)
                    mb_done = downloaded / (1024 * 1024)
                    mb_tot = total / (1024 * 1024)
                    msg = f"Baixando {label}: {pct}% ({mb_done:.1f}/{mb_tot:.1f} MB)"
                    if on_percent and pct >= last_ui_pct + 1:
                        last_ui_pct = pct
                        on_percent(pct, msg)
                    if on_progress and pct >= last_log_pct + 10:
                        last_log_pct = pct
                        on_progress(msg)
    os.replace(str(tmp_path), str(dest_path))
    return dest_path


def _enum_windows_by_class(class_name: str, title_substr: str = "") -> list[int]:
    """Lists visible top-level Win32 window handles matching class name and optional title substring."""
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    matches: list[int] = []
    title_needle = title_substr.lower()

    @ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    def _callback(hwnd: int, _lparam: int) -> bool:
        if not user32.IsWindowVisible(hwnd):
            return True
        cls_buf = ctypes.create_unicode_buffer(128)
        user32.GetClassNameW(hwnd, cls_buf, 128)
        if cls_buf.value != class_name:
            return True
        if title_needle:
            length = user32.GetWindowTextLengthW(hwnd)
            if length <= 0:
                return True
            title_buf = ctypes.create_unicode_buffer(length + 1)
            user32.GetWindowTextW(hwnd, title_buf, length + 1)
            if title_needle not in title_buf.value.lower():
                return True
        matches.append(int(hwnd))
        return True

    try:
        user32.EnumWindows(_callback, 0)
    except Exception:
        pass
    return matches


def bring_window_to_foreground(hwnd: int) -> bool:
    """Restores and brings a Win32 window handle to the foreground, bypassing background lock."""
    if sys.platform != "win32" or not hwnd:
        return False
    import ctypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    sw_restore = 9
    sw_show = 5
    try:
        user32.AllowSetForegroundWindow(-1)
        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, sw_restore)
        else:
            user32.ShowWindow(hwnd, sw_show)

        fg_hwnd = user32.GetForegroundWindow()
        cur_tid = kernel32.GetCurrentThreadId()
        fg_tid = user32.GetWindowThreadProcessId(fg_hwnd, None) if fg_hwnd else 0
        attached = False
        if fg_tid and fg_tid != cur_tid:
            attached = bool(user32.AttachThreadInput(cur_tid, fg_tid, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
        finally:
            if attached:
                user32.AttachThreadInput(cur_tid, fg_tid, False)
        return True
    except Exception:
        return False


_BROWSER_EXES = frozenset({"msedge.exe", "chrome.exe", "brave.exe"})


def _get_window_process_name(hwnd: int) -> str:
    """Returns lowercase executable filename (e.g. 'msedge.exe') owning a Win32 window."""
    if sys.platform != "win32" or not hwnd:
        return ""
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    pid = wintypes.DWORD(0)
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    if not pid.value:
        return ""
    process_query_limited = 0x1000
    handle = kernel32.OpenProcess(process_query_limited, False, pid.value)
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(512)
        buf = ctypes.create_unicode_buffer(512)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return Path(buf.value).name.lower()
    finally:
        kernel32.CloseHandle(handle)
    return ""


def _find_app_browser_windows(title: str = "AutoClipStream") -> list[int]:
    """Finds visible Edge/Chrome --app windows whose exact title matches the app name."""
    if sys.platform != "win32":
        return []
    import ctypes

    user32 = ctypes.windll.user32
    needle = title.strip().lower()
    found: list[int] = []
    for hwnd in _enum_windows_by_class("Chrome_WidgetWin_1", title):
        length = user32.GetWindowTextLengthW(hwnd)
        if length <= 0:
            continue
        buf = ctypes.create_unicode_buffer(length + 1)
        user32.GetWindowTextW(hwnd, buf, length + 1)
        win_title = buf.value.strip().lower()
        if win_title != needle:
            continue
        if _get_window_process_name(hwnd) in _BROWSER_EXES:
            found.append(hwnd)
    return found


def focus_existing_app_window(title_substr: str = "AutoClipStream") -> bool:
    """Brings an existing Edge/Chrome --app window for AutoClipStream to the foreground."""
    for hwnd in _find_app_browser_windows(title_substr):
        if bring_window_to_foreground(hwnd):
            return True
    return False


def close_existing_app_windows(title_substr: str = "AutoClipStream") -> None:
    """Posts WM_CLOSE to any open Edge/Chrome --app window belonging to AutoClipStream."""
    if sys.platform != "win32":
        return
    import ctypes

    user32 = ctypes.windll.user32
    wm_close = 0x0010
    for hwnd in _find_app_browser_windows(title_substr):
        try:
            user32.PostMessageW(hwnd, wm_close, 0, 0)
        except Exception:
            pass


def open_folder_foreground(target_path: Path) -> None:
    """Opens a folder in Windows Explorer and brings its window to the foreground."""
    target_path.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        return
    import ctypes

    before = set(_enum_windows_by_class("CabinetWClass"))
    try:
        ctypes.windll.user32.AllowSetForegroundWindow(-1)
    except Exception:
        pass
    os.startfile(str(target_path))

    folder_name = target_path.name.lower()

    def _focus_explorer() -> None:
        deadline = time.time() + 1.5
        while time.time() < deadline:
            current = _enum_windows_by_class("CabinetWClass")
            new_hwnds = [h for h in current if h not in before]
            if new_hwnds:
                bring_window_to_foreground(new_hwnds[0])
                return
            if folder_name:
                named = _enum_windows_by_class("CabinetWClass", folder_name)
                if named:
                    bring_window_to_foreground(named[0])
                    return
            time.sleep(0.08)

    threading.Thread(target=_focus_explorer, daemon=True, name="explorer-focus").start()


