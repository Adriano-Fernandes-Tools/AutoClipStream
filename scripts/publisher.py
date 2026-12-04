"""Publicação de clipes nas redes sociais.

Cada clipe é preparado para postar — versão 9:16 (a que o usuário já fez no estúdio, ou
gerada com o preset vertical do canal) + título, descrição e hashtags — e fica em
canais/<canal>/para_postar/<data>/. Depois de pronto, o item pode ser enviado para as
redes escolhidas ("destinos"). Cada rede tem o seu módulo <rede>_uploader.py com a
mesma interface; REDES_ATIVAS liga/desliga cada uma (desligada = "em breve" na tela).

A fila de cada canal fica em canais/<canal>/_sistema/publicacao.json.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import threading
import time
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any

from config import SISTEMA_DIRNAME, ensure_channel_structure, sanitize_channel_name

PUBLICAR_DIRNAME = "para_postar"
QUEUE_FILENAME = "publicacao.json"

# Status de um item da fila
NA_FILA = "na_fila"
GERANDO_9X16 = "gerando_9x16"
PRONTO = "pronto"
ERRO = "erro"
EM_ANDAMENTO = (NA_FILA, GERANDO_9X16)

# Status do envio para cada rede (item["destinos"][rede])
AGUARDANDO = "aguardando"
ENVIANDO = "enviando"
ENVIADO = "enviado"
# Liga/desliga a aba Publicar inteira. Desligada: a aba mostra "em breve", o botão
# "Publicar" do player some, a fila não roda e as rotas /api/publish/* recusam.
# O código continua todo pronto: para voltar, é só trocar para True.
PUBLICAR_ATIVO = False

REDES = ("youtube", "tiktok", "instagram")

# Liga/desliga cada rede na aba Publicar. TikTok e Instagram já têm o código pronto
# (tiktok_uploader.py / instagram_uploader.py), mas dependem de app aprovado em cada
# plataforma: veja o topo de cada módulo antes de trocar para True.
REDES_ATIVAS = {
    "youtube": True,
    "tiktok": False,
    "instagram": False,
}


def redes_ativas() -> list[str]:
    return [r for r in REDES if REDES_ATIVAS.get(r)]


def rede_module(rede: str) -> Any:
    """Módulo de envio da rede (youtube_uploader, tiktok_uploader, instagram_uploader)."""
    if rede not in REDES:
        raise ValueError(f"Rede desconhecida: {rede}")
    import importlib

    return importlib.import_module(f"{rede}_uploader")

_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# Fila
# ---------------------------------------------------------------------------

def _queue_path(channel: str) -> Path:
    root = ensure_channel_structure(channel)["root"]
    return root / SISTEMA_DIRNAME / QUEUE_FILENAME


def export_dir(channel: str) -> Path:
    return ensure_channel_structure(channel)["root"] / PUBLICAR_DIRNAME


def load_queue(channel: str) -> list[dict[str, Any]]:
    path = _queue_path(channel)
    with _LOCK:
        if not path.exists():
            return []
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return []
    return [i for i in data.get("itens", []) if isinstance(i, dict)] if isinstance(data, dict) else []


def _save_queue(channel: str, items: list[dict[str, Any]]) -> None:
    path = _queue_path(channel)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps({"versao": 1, "itens": items}, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def add_items(channel: str, new_items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Adiciona itens {titulo, descricao, src_path, vertical_path, usar_pronto} na fila."""
    agora = datetime.now().isoformat(timespec="seconds")
    created: list[dict[str, Any]] = []
    for raw in new_items:
        src = str(raw.get("src_path") or "").strip()
        vert = str(raw.get("vertical_path") or "").strip()
        if not src and not vert:
            continue
        created.append({
            "id": uuid.uuid4().hex[:12],
            "criado_em": agora,
            "titulo": str(raw.get("titulo") or "").strip()[:150],
            "descricao": str(raw.get("descricao") or "").strip()[:4000],
            "src_path": src,
            "vertical_path": vert,
            "usar_pronto": bool(raw.get("usar_pronto", True)) and bool(vert),
            "status": NA_FILA,
            "erro": "",
            "arquivo": "",
            "destinos": _destinos_from_raw(raw),
        })
    with _LOCK:
        items = load_queue(channel)
        items = created + items
        _save_queue(channel, items[:300])
    return created


def _novo_destino(conta: str, privacidade: str) -> dict[str, Any]:
    return {"conta": conta, "privacidade": privacidade or "public", "status": AGUARDANDO,
            "progresso": 0.0, "video_id": "", "url": "", "erro": "", "sessao": "", "enviado_em": ""}


def _destinos_from_raw(raw: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {}
    fonte = raw.get("destinos") if isinstance(raw.get("destinos"), dict) else raw
    for rede in redes_ativas():
        d = fonte.get(rede)
        if isinstance(d, dict) and str(d.get("conta") or "").strip():
            out[rede] = _novo_destino(str(d["conta"]).strip(), str(d.get("privacidade") or "public"))
    return out


def update_item(channel: str, item_id: str, **fields: Any) -> dict[str, Any] | None:
    with _LOCK:
        items = load_queue(channel)
        for it in items:
            if it.get("id") == item_id:
                it.update(fields)
                _save_queue(channel, items)
                return it
    return None


def update_destino(channel: str, item_id: str, rede: str, **fields: Any) -> dict[str, Any] | None:
    with _LOCK:
        items = load_queue(channel)
        for it in items:
            if it.get("id") == item_id:
                d = (it.setdefault("destinos", {}) or {}).get(rede)
                if not isinstance(d, dict):
                    return None
                d.update(fields)
                _save_queue(channel, items)
                return it
    return None


def set_destino(channel: str, item_id: str, rede: str, conta: str, privacidade: str) -> dict[str, Any] | None:
    """Marca um item (já pronto ou não) para ser enviado a uma rede."""
    with _LOCK:
        items = load_queue(channel)
        for it in items:
            if it.get("id") == item_id:
                atual = (it.get("destinos") or {}).get(rede)
                if isinstance(atual, dict) and atual.get("status") in (ENVIANDO, ENVIADO):
                    return None
                it.setdefault("destinos", {})[rede] = _novo_destino(conta, privacidade)
                _save_queue(channel, items)
                return it
    return None


def _ocupado(it: dict[str, Any]) -> bool:
    return it.get("status") == GERANDO_9X16 or any(
        isinstance(d, dict) and d.get("status") == ENVIANDO for d in (it.get("destinos") or {}).values())


def remove_item(channel: str, item_id: str) -> bool:
    with _LOCK:
        items = load_queue(channel)
        keep = [i for i in items if i.get("id") != item_id or _ocupado(i)]
        if len(keep) == len(items):
            return False
        _save_queue(channel, keep)
        return True


def retry_item(channel: str, item_id: str) -> dict[str, Any] | None:
    """Tenta de novo o que falhou: a preparação e/ou o envio para as redes."""
    with _LOCK:
        items = load_queue(channel)
        for it in items:
            if it.get("id") != item_id:
                continue
            if it.get("status") == ERRO:
                it["status"], it["erro"] = NA_FILA, ""
            for d in (it.get("destinos") or {}).values():
                if isinstance(d, dict) and d.get("status") == ERRO:
                    d["status"], d["erro"] = AGUARDANDO, ""
            _save_queue(channel, items)
            return it
    return None


def reset_interrupted(channel: str) -> None:
    """Na abertura do app: itens que estavam gerando quando o app fechou voltam para a fila."""
    with _LOCK:
        items = load_queue(channel)
        changed = False
        for it in items:
            if it.get("status") == GERANDO_9X16:
                it["status"] = NA_FILA
                changed = True
            for d in (it.get("destinos") or {}).values():
                if isinstance(d, dict) and d.get("status") == ENVIANDO:
                    d["status"] = AGUARDANDO  # a sessão salva deixa o envio continuar de onde parou
                    changed = True
        if changed:
            _save_queue(channel, items)


def pending_items(channel: str) -> list[dict[str, Any]]:
    return [i for i in load_queue(channel) if i.get("status") == NA_FILA]


def pending_uploads(channel: str, rede: str) -> list[dict[str, Any]]:
    """Itens prontos esperando envio para a rede (mais antigos primeiro)."""
    out = [i for i in load_queue(channel)
           if i.get("status") == PRONTO and ((i.get("destinos") or {}).get(rede) or {}).get("status") == AGUARDANDO]
    return list(reversed(out))


# ---------------------------------------------------------------------------
# Texto (título, descrição, hashtags)
# ---------------------------------------------------------------------------

_SRT_TIME = re.compile(r"^\d{2}:\d{2}:\d{2}[,.]\d{3}\s*-->")


def clip_speech(clip_path: Path) -> str:
    """Fala do clipe a partir do .srt ao lado do vídeo (ou das palavras do .meta.json do 9:16)."""
    srt = clip_path.with_suffix(".srt")
    if srt.exists():
        linhas = []
        for ln in srt.read_text(encoding="utf-8-sig", errors="replace").splitlines():
            ln = ln.strip()
            if not ln or ln.isdigit() or _SRT_TIME.match(ln):
                continue
            linhas.append(ln)
        return " ".join(linhas)
    meta = clip_path.with_suffix(".meta.json")
    if meta.exists():
        try:
            words = json.loads(meta.read_text(encoding="utf-8-sig")).get("palavras") or []
            return " ".join(str(w.get("word") or w.get("palavra") or "").strip() for w in words).strip()
        except Exception:
            pass
    return ""


def pretty_clip_title(name: str) -> str:
    """'03_reacao_ao_escudo_deixa_144s_9x16.mp4' -> 'Reacao ao escudo deixa'."""
    stem = Path(name).stem
    stem = re.sub(r"_9x16$", "", stem, flags=re.IGNORECASE)
    stem = re.sub(r"^\d+_", "", stem)
    stem = re.sub(r"_\d+s$", "", stem)
    txt = stem.replace("_", " ").strip()
    return (txt[:1].upper() + txt[1:]) if txt else "Momento da live"


def _hashtag(s: str) -> str:
    import unicodedata

    norm = unicodedata.normalize("NFKD", s or "").encode("ascii", "ignore").decode("ascii")
    return re.sub(r"[^a-z0-9]", "", norm.lower())


def _fallback_text(channel: str, clip_path: Path, speech: str, jogo: str) -> dict[str, Any]:
    titulo = pretty_clip_title(clip_path.name)
    tags = [t for t in dict.fromkeys([_hashtag(channel), _hashtag(jogo), "clips", "shorts"]) if t]
    trecho = speech.strip()
    if len(trecho) > 140:
        trecho = trecho[:137].rsplit(" ", 1)[0] + "..."
    desc_lines = [f"\"{trecho}\"" if trecho else titulo, f"Ao vivo em twitch.tv/{channel.lower()}"]
    return {"titulo": titulo[:90], "descricao": "\n".join(desc_lines), "hashtags": tags[:6], "origem": "auto"}


def _ai_prompt(channel: str, jogo: str, titulo_base: str, speech: str) -> str:
    return (
        "Você escreve textos para Shorts/Reels/TikTok de cortes de live em português do Brasil.\n"
        f"Canal: {channel}\nJogo/categoria: {jogo or 'não informado'}\n"
        f"Resumo do corte: {titulo_base}\n"
        f"Fala do trecho (transcrição): {speech[:1500] or '(sem fala)'}\n\n"
        "Escreva:\n"
        "- titulo: chamativo, até 70 caracteres, sem hashtags, sem aspas, pode usar no máximo 1 emoji;\n"
        "- descricao: 1 ou 2 frases curtas sobre o momento;\n"
        "- hashtags: 4 a 6 hashtags relevantes, sem o '#', minúsculas e sem acento.\n"
        "Não invente fatos que não estão na fala.\n"
        'Responda APENAS com JSON: {"titulo": "...", "descricao": "...", "hashtags": ["...", "..."]}'
    )


def _parse_ai_json(content: str) -> dict[str, Any] | None:
    m = re.search(r"\{.*\}", content or "", re.DOTALL)
    if not m:
        return None
    try:
        data = json.loads(m.group(0))
    except Exception:
        return None
    titulo = str(data.get("titulo") or "").strip().strip('"')
    if not titulo:
        return None
    tags_raw = data.get("hashtags") or []
    if isinstance(tags_raw, str):
        tags_raw = re.split(r"[\s,]+", tags_raw)
    tags = [t for t in dict.fromkeys(_hashtag(str(t)) for t in tags_raw) if t]
    return {"titulo": titulo[:100], "descricao": str(data.get("descricao") or "").strip()[:600], "hashtags": tags[:8]}


def _ask_ai(cfg: dict[str, Any], prompt: str) -> dict[str, Any] | None:
    backend = str(cfg.get("ai_backend") or "").strip().lower()
    if backend == "llamacpp":
        from llama_manager import ensure_llama_server_running, llama_busy

        with llama_busy():
            url = ensure_llama_server_running()
            return _chat_completion(url, "llamacpp", "local-gguf", prompt)
    if backend == "api" and cfg.get("ai_api_url"):
        return _chat_completion(str(cfg.get("ai_api_url")), str(cfg.get("ai_api_key") or ""), str(cfg.get("ai_modelo") or "gpt-4o-mini"), prompt)
    return None


def _chat_completion(api_url: str, api_key: str, model: str, prompt: str) -> dict[str, Any] | None:
    payload = json.dumps({
        "model": model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.7,
        "max_tokens": 300,
    }).encode("utf-8")
    req = urllib.request.Request(
        f"{api_url.rstrip('/')}/chat/completions",
        data=payload,
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {api_key}"},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=90) as resp:
        data = json.loads(resp.read().decode("utf-8"))
    return _parse_ai_json(data["choices"][0]["message"]["content"])


def suggest_text(channel: str, clip_path: Path, cfg: dict[str, Any], jogo: str = "") -> dict[str, Any]:
    """Título, descrição e hashtags para o clipe. Usa a IA do canal; sem IA, monta pelo nome e pela fala."""
    speech = clip_speech(clip_path)
    if not speech:
        alt = clip_path.with_name(re.sub(r"_9x16$", "", clip_path.stem, flags=re.IGNORECASE) + clip_path.suffix)
        if alt != clip_path:
            speech = clip_speech(alt)
    base = _fallback_text(channel, clip_path, speech, jogo)
    try:
        ai = _ask_ai(cfg, _ai_prompt(channel, jogo, base["titulo"], speech))
    except Exception:
        ai = None
    if not ai:
        return base
    tags = ai["hashtags"] or base["hashtags"]
    canal_tag = _hashtag(channel)
    if canal_tag and canal_tag not in tags:
        tags = [canal_tag, *tags]
    desc = ai["descricao"] or base["descricao"]
    if f"twitch.tv/{channel.lower()}" not in desc:
        desc = f"{desc}\nAo vivo em twitch.tv/{channel.lower()}"
    return {"titulo": ai["titulo"], "descricao": desc, "hashtags": tags[:8], "origem": "ia"}


# ---------------------------------------------------------------------------
# Preparação (9:16 + exportação)
# ---------------------------------------------------------------------------

def _headline_lines(titulo: str, max_chars: int = 16, max_lines: int = 3) -> list[str]:
    txt = re.sub(r"[^\w\s!?.,'-]", "", titulo, flags=re.UNICODE).upper().strip() or "MOMENTO EPICO"
    lines: list[str] = []
    cur = ""
    for word in txt.split():
        if cur and len(cur) + 1 + len(word) > max_chars:
            lines.append(cur)
            cur = word
            if len(lines) == max_lines:
                break
        else:
            cur = f"{cur} {word}".strip()
    if cur and len(lines) < max_lines:
        lines.append(cur)
    return lines[:max_lines]


def vertical_output_path(src_path: Path) -> Path:
    base_stem = re.sub(r"_9x16$", "", src_path.stem, flags=re.IGNORECASE)
    return src_path.parent / f"{base_stem}_9x16.mp4"


def build_vertical_clip_entry(channel: str, entry: dict[str, Any] | None, item: dict[str, Any], duration: float) -> dict[str, Any]:
    """Especificação do editar_vertical.py para o item, com o preset 9:16 salvo no canal."""
    safe = sanitize_channel_name(channel)
    vp = (entry or {}).get("vertical_preset") if isinstance((entry or {}).get("vertical_preset"), dict) else {}
    src = Path(item["src_path"])
    out = vertical_output_path(src)
    layout = str(vp.get("layout_mode") or "split")
    clip: dict[str, Any] = {
        "id": out.stem,
        "src": str(src),
        "canal": safe,
        "in_seg": 0.0,
        "out_seg": duration,
        "output_path": str(out),
        "headline": _headline_lines(item.get("titulo") or pretty_clip_title(src.name)),
        "headline_estilo": str(vp.get("headline_style") or "solta"),
        "legenda_cor": str(vp.get("legenda_cor") or "amarelo"),
        "legenda_ativada": True,
        "watermark": str(vp.get("watermark") or f"@{safe}"),
        "titulo_post": item.get("titulo") or "",
        "segmentos_visuais": [{"inicio": 0.0, "fim": duration, "modo": layout}],
    }
    for k in ("cam_crop", "game_crop"):
        v = vp.get(k)
        if isinstance(v, list) and len(v) == 4:
            clip[k] = [int(x) for x in v]
    return clip


def post_text(item: dict[str, Any]) -> str:
    return f"{item.get('titulo', '').strip()}\n\n{item.get('descricao', '').strip()}\n"


def export_item(channel: str, item: dict[str, Any], vertical: Path) -> Path:
    """Coloca o 9:16 e o texto do post em para_postar/<data>/ e devolve o caminho do vídeo."""
    from cortar_marcadores import _slugify

    day_dir = export_dir(channel) / datetime.now().strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    slug = _slugify(item.get("titulo") or pretty_clip_title(vertical.name), max_len=50)
    dest = day_dir / f"{slug}.mp4"
    n = 2
    while dest.exists():
        dest = day_dir / f"{slug}_{n}.mp4"
        n += 1
    try:
        os.link(vertical, dest)  # mesmo disco: não ocupa espaço de novo
    except OSError:
        shutil.copy2(vertical, dest)
    dest.with_suffix(".txt").write_text(post_text(item), encoding="utf-8")
    return dest


def wait_for_file(path: Path, timeout: float = 5.0) -> bool:
    t0 = time.time()
    while time.time() - t0 < timeout:
        if path.exists() and path.stat().st_size > 0:
            return True
        time.sleep(0.25)
    return path.exists()
