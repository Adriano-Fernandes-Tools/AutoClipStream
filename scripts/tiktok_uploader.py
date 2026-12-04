"""Envio de clipes para o TikTok (Content Posting API v2) — PRONTO, MAS DESLIGADO.

A rede só aparece na aba Publicar quando publisher.REDES_ATIVAS["tiktok"] = True.

Para habilitar:
  1. Crie um app em developers.tiktok.com com os produtos "Login Kit" (Desktop) e
     "Content Posting API" (Direct Post) e os escopos user.info.basic e video.publish.
  2. Cadastre o redirect: http://127.0.0.1:8795/oauth/tiktok (porta padrão do app).
  3. Coloque {"client_key": "...", "client_secret": "..."} em <raiz>/tiktok_client.json
     (vai no build) ou importe pela aba Publicar.
  4. Até o app passar pela auditoria do TikTok, os posts só podem ser privados ("só eu")
     e poucas contas conseguem conectar: o envio cai sozinho para "só eu" e avisa.
  5. Confira esta implementação na documentação atual antes de liberar (os campos da
     API podem ter mudado desde que foi escrita).

Login: OAuth 2.0 com PKCE (no TikTok para computador o desafio é o SHA-256 em hexadecimal).
O token de acesso dura 24 h; o de renovação (365 dias) fica criptografado com a DPAPI.
Envio: init (FILE_UPLOAD) -> PUT em pedaços -> consulta o status até publicar.
"""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from redes_comum import (
    FORM_HEADERS, AccountStore, Cancelado, PendingAuth, RedeError, as_json, form,
    http_request, load_client, new_pkce, protect, remove_client, save_client,
    unprotect, wait_or_cancel,
)

__all__ = ["Cancelado", "RedeError"]

REDE = "tiktok"
NOME = "TikTok"

AUTH_URL = "https://www.tiktok.com/v2/auth/authorize/"
TOKEN_URL = "https://open.tiktokapis.com/v2/oauth/token/"
REVOKE_URL = "https://open.tiktokapis.com/v2/oauth/revoke/"
API_BASE = "https://open.tiktokapis.com/v2"

SCOPES = ("user.info.basic", "video.publish")
CALLBACK_PATH = "/oauth/tiktok"
CHUNK_SIZE = 10 * 1024 * 1024       # entre 5 e 64 MB, como a API exige
SINGLE_CHUNK_MAX = 64 * 1024 * 1024  # até isso vai num pedaço só
PRIVACIDADES = ("public", "followers", "friends", "private")
_PRIV_API = {
    "public": "PUBLIC_TO_EVERYONE",
    "followers": "FOLLOWER_OF_CREATOR",
    "friends": "MUTUAL_FOLLOW_FRIENDS",
    "private": "SELF_ONLY",
}

STORE = AccountStore(REDE, PRIVACIDADES, "public")
_PENDING = PendingAuth()
_TOKENS: dict[str, tuple[str, float]] = {}
_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# App do TikTok
# ---------------------------------------------------------------------------

def _parse_client(data: Any) -> dict[str, str] | None:
    if not isinstance(data, dict):
        return None
    key = str(data.get("client_key") or "").strip()
    sec = str(data.get("client_secret") or "").strip()
    return {"client_key": key, "client_secret": sec} if key and sec else None


def get_client() -> tuple[dict[str, str] | None, str]:
    return load_client(REDE, _parse_client)


def import_client(raw_json: str) -> dict[str, str]:
    try:
        data = json.loads(raw_json)
    except Exception:
        raise RedeError("Dados do app do TikTok inválidos.")
    c = _parse_client(data)
    if not c:
        raise RedeError("Informe o Client key e o Client secret do app no TikTok for Developers.")
    save_client(REDE, c)
    return c


def remove_imported_client() -> None:
    remove_client(REDE)


# ---------------------------------------------------------------------------
# Erros
# ---------------------------------------------------------------------------

_MOTIVOS = {
    "access_token_invalid": ("A permissão dessa conta do TikTok expirou. Conecte a conta de novo.", "reconectar"),
    "scope_not_authorized": ("A conta não autorizou postar vídeos. Conecte de novo e aceite a permissão de publicar.", "reconectar"),
    "scope_permission_missed": ("A conta não autorizou postar vídeos. Conecte de novo e aceite a permissão de publicar.", "reconectar"),
    "rate_limit_exceeded": ("Muitos pedidos ao TikTok em pouco tempo. O app tenta de novo depois.", "temporario"),
    "spam_risk_too_many_posts": ("Essa conta atingiu o limite de posts do TikTok por hoje.", "temporario"),
    "spam_risk_too_many_pending_share": ("Há posts demais pendentes nessa conta do TikTok. Tente de novo mais tarde.", "temporario"),
    "reached_active_user_cap": ("O app atingiu o limite de usuários do TikTok por dia.", "temporario"),
    "spam_risk_user_banned_from_posting": ("O TikTok bloqueou essa conta de postar.", ""),
    "unaudited_client_can_only_post_to_private_accounts": ("App do TikTok ainda não auditado: só dá para postar em conta privada.", ""),
    "privacy_level_option_mismatch": ("A privacidade escolhida não está disponível para essa conta do TikTok.", ""),
}


def _api_error(status: int, data: bytes, contexto: str) -> RedeError:
    j = as_json(data)
    err = j.get("error")
    if isinstance(err, str):  # endpoint de token
        if err in ("invalid_grant", "invalid_client", "access_denied"):
            return RedeError("A permissão dessa conta do TikTok expirou ou foi removida. Conecte a conta de novo.", reconectar=True)
        return RedeError(f"{contexto}: {j.get('error_description') or err}")
    code = str((err or {}).get("code") or "") if isinstance(err, dict) else ""
    if code in _MOTIVOS:
        msg, tipo = _MOTIVOS[code]
        return RedeError(msg, reconectar=tipo == "reconectar", temporario=tipo == "temporario")
    if status == 401:
        return RedeError("A permissão dessa conta do TikTok expirou. Conecte a conta de novo.", reconectar=True)
    if status >= 500 or status == 0:
        return RedeError(f"{contexto}: o TikTok está instável (HTTP {status}).", temporario=True)
    msg = str((err or {}).get("message") or "") if isinstance(err, dict) else ""
    return RedeError(f"{contexto}: {msg or code or f'HTTP {status}'}")


def _ok(status: int, data: bytes) -> bool:
    if status != 200:
        return False
    err = as_json(data).get("error")
    return not isinstance(err, dict) or str(err.get("code") or "ok") == "ok"


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------

def start_auth(redirect_uri: str) -> str:
    client, _ = get_client()
    if not client:
        raise RedeError("Configure o app do TikTok (Client key e secret) antes de conectar uma conta.")
    verifier, challenge = new_pkce(hex_challenge=True)
    state = _PENDING.start(verifier=verifier, redirect_uri=redirect_uri)
    params = {
        "client_key": client["client_key"],
        "scope": ",".join(SCOPES),
        "response_type": "code",
        "redirect_uri": redirect_uri,
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


def finish_auth(state: str, code: str) -> dict[str, Any]:
    pend = _PENDING.pop(state)
    if not pend:
        raise RedeError("Esse login expirou ou já foi usado. Clique em 'Conectar conta' de novo.")
    client, _ = get_client()
    if not client:
        raise RedeError("O app do TikTok foi removido no meio do login.")
    status, _h, data = http_request("POST", TOKEN_URL, FORM_HEADERS, form({
        "client_key": client["client_key"],
        "client_secret": client["client_secret"],
        "code": code,
        "grant_type": "authorization_code",
        "redirect_uri": pend["redirect_uri"],
        "code_verifier": pend["verifier"],
    }))
    tok = as_json(data)
    if status != 200 or not tok.get("access_token"):
        raise _api_error(status, data, "Falha no login do TikTok")
    if "video.publish" not in str(tok.get("scope") or "video.publish"):
        raise RedeError("Sem a permissão de publicar vídeos não dá para postar. Conecte de novo e aceite todas as permissões.")
    access = str(tok["access_token"])
    info = _user_info(access)
    open_id = str(tok.get("open_id") or info.get("open_id") or "")
    conta = {
        "id": open_id,
        "nome": info.get("display_name") or "Conta do TikTok",
        "handle": "",
        "avatar": info.get("avatar_url") or "",
        "conectado_em": datetime.now().isoformat(timespec="seconds"),
        "refresh_token": protect(str(tok.get("refresh_token") or "")),
    }
    STORE.upsert(conta)
    with _LOCK:
        _TOKENS[open_id] = (access, time.time() + float(tok.get("expires_in") or 86400) - 120)
    return {k: v for k, v in conta.items() if k != "refresh_token"}


def _user_info(access: str) -> dict[str, str]:
    status, _h, data = http_request("GET", f"{API_BASE}/user/info/?fields=open_id,avatar_url,display_name",
                                    {"Authorization": f"Bearer {access}"})
    if not _ok(status, data):
        raise _api_error(status, data, "Não deu para ler a conta do TikTok")
    user = (as_json(data).get("data") or {}).get("user") or {}
    return {k: str(user.get(k) or "") for k in ("open_id", "avatar_url", "display_name")}


def remove_account(account_id: str) -> bool:
    if not STORE.has(account_id):
        return False
    try:  # o TikTok revoga pelo token de acesso: pega um válido antes de apagar a conta
        token = access_token(account_id)
    except Exception:
        token = ""
    STORE.remove(account_id)
    with _LOCK:
        _TOKENS.pop(account_id, None)
    client, _ = get_client()
    try:
        if client and token:
            http_request("POST", REVOKE_URL, FORM_HEADERS, form({
                "client_key": client["client_key"], "client_secret": client["client_secret"], "token": token,
            }), timeout=15)
    except Exception:
        pass
    return True


def access_token(account_id: str, force: bool = False) -> str:
    with _LOCK:
        cached = _TOKENS.get(account_id)
        if cached and not force and cached[1] > time.time():
            return cached[0]
    conta = STORE.get_raw(account_id)
    if not conta:
        raise RedeError("Essa conta do TikTok não está mais conectada.", reconectar=True)
    client, _ = get_client()
    if not client:
        raise RedeError("O app do TikTok não está configurado.")
    try:
        refresh = unprotect(conta.get("refresh_token") or "")
    except Exception:
        raise RedeError("Não deu para abrir a permissão salva. Conecte a conta do TikTok de novo.", reconectar=True)
    try:
        status, _h, data = http_request("POST", TOKEN_URL, FORM_HEADERS, form({
            "client_key": client["client_key"],
            "client_secret": client["client_secret"],
            "grant_type": "refresh_token",
            "refresh_token": refresh,
        }), timeout=30)
    except OSError as exc:
        raise RedeError(f"Sem conexão com o TikTok: {exc}", temporario=True)
    tok = as_json(data)
    if status != 200 or not tok.get("access_token"):
        raise _api_error(status, data, "Falha ao renovar o acesso da conta do TikTok")
    if tok.get("refresh_token") and tok["refresh_token"] != refresh:
        STORE.update(account_id, refresh_token=protect(str(tok["refresh_token"])))
    access = str(tok["access_token"])
    with _LOCK:
        _TOKENS[account_id] = (access, time.time() + float(tok.get("expires_in") or 86400) - 120)
    return access


# ---------------------------------------------------------------------------
# Envio
# ---------------------------------------------------------------------------

def _post_json(path: str, token: str, payload: dict[str, Any], timeout: float = 60) -> tuple[int, bytes]:
    status, _h, data = http_request("POST", f"{API_BASE}{path}", {
        "Authorization": f"Bearer {token}", "Content-Type": "application/json; charset=UTF-8",
    }, json.dumps(payload, ensure_ascii=False).encode("utf-8"), timeout=timeout)
    return status, data


def caption(titulo: str, descricao: str) -> str:
    txt = f"{(titulo or '').strip()}\n\n{(descricao or '').strip()}".strip()
    return txt[:2150]


def chunk_plan(size: int) -> tuple[int, int]:
    """(chunk_size, total_chunk_count): o último pedaço leva o resto."""
    if size <= SINGLE_CHUNK_MAX:
        return size, 1
    return CHUNK_SIZE, size // CHUNK_SIZE


def upload_video(account_id: str, video: Path, titulo: str, descricao: str, privacidade: str = "public",
                 on_progress: Callable[[float], None] | None = None, cancel: threading.Event | None = None,
                 session_url: str = "", on_session: Callable[[str], None] | None = None) -> dict[str, str]:
    """Posta o vídeo direto no perfil e devolve {id, url, aviso}. (O TikTok não retoma envios.)"""
    size = video.stat().st_size
    if size <= 0:
        raise RedeError("O arquivo do vídeo está vazio.")
    token = access_token(account_id)

    status, data = _post_json("/post/publish/creator_info/query/", token, {})
    if status == 401:
        token = access_token(account_id, force=True)
        status, data = _post_json("/post/publish/creator_info/query/", token, {})
    if not _ok(status, data):
        raise _api_error(status, data, "Não deu para consultar a conta do TikTok")
    info = as_json(data).get("data") or {}
    opcoes = [str(o) for o in info.get("privacy_level_options") or []]
    desejada = _PRIV_API.get(STORE.clean_privacy(privacidade), "PUBLIC_TO_EVERYONE")
    aviso = ""
    if opcoes and desejada not in opcoes:
        if "SELF_ONLY" not in opcoes:
            raise RedeError("A privacidade escolhida não está disponível para essa conta do TikTok.")
        desejada = "SELF_ONLY"
        aviso = "Postado como 'só eu': o app do TikTok ainda não foi auditado (ou a conta não permite essa privacidade)."
    max_dur = int(info.get("max_video_post_duration_sec") or 0)
    username = str(info.get("creator_username") or "")

    chunk_size, total = chunk_plan(size)
    status, data = _post_json("/post/publish/video/init/", token, {
        "post_info": {
            "title": caption(titulo, descricao),
            "privacy_level": desejada,
            "disable_duet": bool(info.get("duet_disabled")),
            "disable_comment": bool(info.get("comment_disabled")),
            "disable_stitch": bool(info.get("stitch_disabled")),
            "video_cover_timestamp_ms": 1000,
        },
        "source_info": {"source": "FILE_UPLOAD", "video_size": size, "chunk_size": chunk_size, "total_chunk_count": total},
    })
    if not _ok(status, data):
        err = _api_error(status, data, "O TikTok recusou o início do envio")
        if max_dur and "duration" in str(err).lower():
            err = RedeError(f"O vídeo passa do limite de {max_dur} s dessa conta do TikTok.")
        raise err
    d = as_json(data).get("data") or {}
    publish_id, upload_url = str(d.get("publish_id") or ""), str(d.get("upload_url") or "")
    if not publish_id or not upload_url:
        raise RedeError("O TikTok não devolveu o endereço de envio.")

    with video.open("rb") as fh:
        for i in range(total):
            if cancel is not None and cancel.is_set():
                raise Cancelado()
            start = i * chunk_size
            end = size - 1 if i == total - 1 else start + chunk_size - 1
            fh.seek(start)
            chunk = fh.read(end - start + 1)
            for tentativa in range(4):
                try:
                    st, _h, body = http_request("PUT", upload_url, {
                        "Content-Type": "video/mp4", "Content-Length": str(len(chunk)),
                        "Content-Range": f"bytes {start}-{end}/{size}",
                    }, chunk, timeout=180)
                except OSError:
                    st, body = 0, b""
                if st in (200, 201, 206):
                    break
                if st and st < 500:
                    raise _api_error(st, body, "O TikTok recusou o vídeo")
                if tentativa == 3:
                    raise RedeError("A conexão com o TikTok caiu várias vezes. Tente de novo.", temporario=True)
                wait_or_cancel(2 ** (tentativa + 1), cancel)
            if on_progress:
                on_progress((end + 1) / size * 0.95)

    # O TikTok processa e publica sozinho; acompanha até terminar (até ~10 min).
    for _ in range(120):
        wait_or_cancel(5, cancel)
        st, body = _post_json("/post/publish/status/fetch/", token, {"publish_id": publish_id})
        if st == 401:
            token = access_token(account_id, force=True)
            continue
        if not _ok(st, body):
            raise _api_error(st, body, "Não deu para acompanhar a publicação no TikTok")
        sd = as_json(body).get("data") or {}
        estado = str(sd.get("status") or "")
        if estado == "PUBLISH_COMPLETE":
            ids = sd.get("publicaly_available_post_id") or sd.get("publicly_available_post_id") or []
            post_id = str(ids[0]) if ids else ""
            if post_id and username:
                url = f"https://www.tiktok.com/@{username}/video/{post_id}"
            else:
                url = f"https://www.tiktok.com/@{username}" if username else "https://www.tiktok.com/"
            if on_progress:
                on_progress(1.0)
            return {"id": post_id or publish_id, "url": url, "aviso": aviso}
        if estado == "FAILED":
            raise RedeError(f"O TikTok não publicou o vídeo ({sd.get('fail_reason') or 'motivo não informado'}).")
    raise RedeError("O TikTok recebeu o vídeo mas ainda não terminou de publicar. Confira no app do TikTok.")
