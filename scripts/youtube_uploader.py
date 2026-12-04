"""Envio de clipes para o YouTube (Shorts) com a conta de quem usa o programa.

Login: OAuth 2.0 do Google para apps de computador (PKCE + redirecionamento para o
próprio servidor local do app, http://127.0.0.1:<porta>/oauth/youtube). O programa só
pede permissão para ENVIAR vídeos (youtube.upload) e ler o nome/foto do canal
(youtube.readonly). O token de acesso fica só na memória; o token de renovação é
guardado criptografado com a DPAPI do Windows.

Credenciais do app no Google Cloud (ID do cliente "App para computador"), nesta ordem:
  1. importadas pelo usuário na aba Publicar  -> <dados>/contas/youtube_client.json
  2. embutidas no build                       -> <bundle>/youtube_client.json

O envio usa o upload retomável da YouTube Data API v3 em pedaços de 8 MB: se a
internet cair, continua de onde parou.

Interface comum dos módulos de rede (usada pelo stream_app): REDE, NOME, CALLBACK_PATH,
PRIVACIDADES, get_client, import_client, remove_imported_client, STORE, start_auth,
finish_auth, remove_account, upload_video, RedeError, Cancelado.
"""

from __future__ import annotations

import json
import re
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from redes_comum import (
    FORM_HEADERS, AccountStore, Cancelado, Concluido, PendingAuth, RedeError,
    as_json, form, http_request, load_client, new_pkce, protect, remove_client,
    save_client, unprotect, wait_or_cancel,
)

__all__ = ["Cancelado", "RedeError", "YouTubeError"]

REDE = "youtube"
NOME = "YouTube Shorts"

# Endereços do Google (os testes trocam por um servidor simulado).
AUTH_URL = "https://accounts.google.com/o/oauth2/v2/auth"
TOKEN_URL = "https://oauth2.googleapis.com/token"
REVOKE_URL = "https://oauth2.googleapis.com/revoke"
API_BASE = "https://www.googleapis.com/youtube/v3"
UPLOAD_BASE = "https://www.googleapis.com/upload/youtube/v3"

SCOPES = (
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.readonly",
)
CALLBACK_PATH = "/oauth/youtube"
CHUNK_SIZE = 8 * 1024 * 1024  # múltiplo de 256 KB, como a API exige
CATEGORIA_JOGOS = "20"
PRIVACIDADES = ("public", "unlisted", "private")

STORE = AccountStore(REDE, PRIVACIDADES, "public")
_PENDING = PendingAuth()
_TOKENS: dict[str, tuple[str, float]] = {}  # conta -> (access_token, expira_em)
_LOCK = threading.RLock()

YouTubeError = RedeError  # nome antigo


# ---------------------------------------------------------------------------
# App do Google
# ---------------------------------------------------------------------------

def _parse_client(data: Any) -> dict[str, str] | None:
    if not isinstance(data, dict):
        return None
    inst = data.get("installed")
    if not isinstance(inst, dict):
        return None
    cid = str(inst.get("client_id") or "").strip()
    if not cid.endswith(".apps.googleusercontent.com"):
        return None
    return {"client_id": cid, "client_secret": str(inst.get("client_secret") or "").strip()}


def get_client() -> tuple[dict[str, str] | None, str]:
    return load_client(REDE, _parse_client)


def import_client(raw_json: str) -> dict[str, str]:
    """Valida e guarda o JSON baixado do Google Cloud (ID do cliente OAuth 'App para computador')."""
    try:
        data = json.loads(raw_json)
    except Exception:
        raise RedeError("O arquivo não é um JSON válido. Use o arquivo baixado em 'Credenciais' no Google Cloud.")
    if isinstance(data, dict) and "web" in data and "installed" not in data:
        raise RedeError("Esse ID do cliente é do tipo 'Aplicativo da Web'. Crie um do tipo 'App para computador' e baixe o JSON dele.")
    c = _parse_client(data)
    if not c:
        raise RedeError("Não achei o ID do cliente OAuth nesse arquivo (esperado: client_secret_....json de um 'App para computador').")
    save_client(REDE, data)
    return c


def remove_imported_client() -> None:
    remove_client(REDE)


# Atalhos usados pelo app e pelos testes
def list_accounts() -> list[dict[str, Any]]:
    return STORE.list()


def has_account(account_id: str) -> bool:
    return STORE.has(account_id)


def account_name(account_id: str) -> str:
    return STORE.name(account_id)


def get_channel_prefs(channel: str) -> dict[str, Any]:
    return STORE.prefs(channel)


def set_channel_prefs(channel: str, conta: str, privacidade: str) -> None:
    STORE.set_prefs(channel, conta, privacidade)


# ---------------------------------------------------------------------------
# Erros da API
# ---------------------------------------------------------------------------

_MOTIVOS = {
    "quotaExceeded": "O limite diário de envios da API do YouTube acabou (cota do projeto no Google Cloud). Tente de novo amanhã.",
    "uploadLimitExceeded": "Essa conta atingiu o limite de envios do YouTube por hoje. Tente de novo amanhã.",
    "youtubeSignupRequired": "Essa conta Google ainda não tem canal no YouTube. Crie o canal no YouTube e conecte a conta de novo.",
    "forbidden": "O YouTube recusou o envio para essa conta.",
    "invalidTitle": "O YouTube recusou o título do vídeo.",
    "invalidDescription": "O YouTube recusou a descrição do vídeo.",
    "invalidTags": "O YouTube recusou as hashtags/tags do vídeo.",
}


def _api_error(status: int, data: bytes, contexto: str) -> RedeError:
    j = as_json(data)
    err = j.get("error")
    if isinstance(err, str):  # endpoint de token: {"error": "invalid_grant", ...}
        if err in ("invalid_grant", "unauthorized_client", "invalid_client"):
            return RedeError("A permissão dessa conta expirou ou foi removida. Conecte a conta do YouTube de novo.", reconectar=True)
        return RedeError(f"{contexto}: {j.get('error_description') or err}")
    reasons: list[str] = []
    msg = ""
    if isinstance(err, dict):
        msg = str(err.get("message") or "")
        reasons = [str(e.get("reason") or "") for e in err.get("errors") or [] if isinstance(e, dict)]
    for r in reasons:
        if r in _MOTIVOS:
            return RedeError(_MOTIVOS[r], temporario=r in ("quotaExceeded", "uploadLimitExceeded"))
    if status == 401:
        return RedeError("A permissão dessa conta expirou. Conecte a conta do YouTube de novo.", reconectar=True)
    if status >= 500:
        return RedeError(f"{contexto}: o YouTube está instável (HTTP {status}). Tente de novo daqui a pouco.", temporario=True)
    return RedeError(f"{contexto}: {msg or f'HTTP {status}'}")


# ---------------------------------------------------------------------------
# Login (OAuth)
# ---------------------------------------------------------------------------

def start_auth(redirect_uri: str) -> str:
    """Monta a URL de login do Google. A resposta volta em finish_auth(state, code)."""
    client, _ = get_client()
    if not client:
        raise RedeError("Configure o app do Google (ID do cliente OAuth) antes de conectar uma conta.")
    verifier, challenge = new_pkce()
    state = _PENDING.start(verifier=verifier, redirect_uri=redirect_uri)
    params = {
        "client_id": client["client_id"],
        "redirect_uri": redirect_uri,
        "response_type": "code",
        "scope": " ".join(SCOPES),
        "access_type": "offline",
        "prompt": "consent select_account",
        "include_granted_scopes": "true",
        "code_challenge": challenge,
        "code_challenge_method": "S256",
        "state": state,
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


def finish_auth(state: str, code: str) -> dict[str, Any]:
    """Troca o código pelo token, descobre o canal do YouTube e guarda a conta."""
    pend = _PENDING.pop(state)
    if not pend:
        raise RedeError("Esse login expirou ou já foi usado. Clique em 'Conectar conta' de novo.")
    client, _ = get_client()
    if not client:
        raise RedeError("O app do Google foi removido no meio do login.")
    status, _h, data = http_request("POST", TOKEN_URL, FORM_HEADERS, form({
        "code": code,
        "client_id": client["client_id"],
        "client_secret": client["client_secret"],
        "redirect_uri": pend["redirect_uri"],
        "grant_type": "authorization_code",
        "code_verifier": pend["verifier"],
    }))
    if status != 200:
        raise _api_error(status, data, "Falha no login do Google")
    tok = as_json(data)
    access = str(tok.get("access_token") or "")
    refresh = str(tok.get("refresh_token") or "")
    if not access or not refresh:
        raise RedeError("O Google não devolveu a permissão de acesso contínuo. Tente conectar de novo.")
    granted = set(str(tok.get("scope") or "").split())
    if granted and SCOPES[0] not in granted:
        raise RedeError("Sem a permissão de enviar vídeos não dá para postar. Conecte de novo e marque a opção do YouTube.")

    info = _channel_info(access)
    conta = {
        "id": info["id"],
        "nome": info["nome"],
        "handle": info.get("handle") or "",
        "avatar": info.get("avatar") or "",
        "conectado_em": datetime.now().isoformat(timespec="seconds"),
        "refresh_token": protect(refresh),
    }
    STORE.upsert(conta)
    with _LOCK:
        _TOKENS[conta["id"]] = (access, time.time() + float(tok.get("expires_in") or 3600) - 60)
    return {k: v for k, v in conta.items() if k != "refresh_token"}


def _channel_info(access: str) -> dict[str, str]:
    status, _h, data = http_request("GET", f"{API_BASE}/channels?part=snippet&mine=true", {"Authorization": f"Bearer {access}"})
    if status != 200:
        raise _api_error(status, data, "Não deu para ler o canal do YouTube")
    items = as_json(data).get("items") or []
    if not items:
        raise RedeError(_MOTIVOS["youtubeSignupRequired"])
    it = items[0]
    sn = it.get("snippet") or {}
    thumbs = sn.get("thumbnails") or {}
    avatar = ((thumbs.get("default") or thumbs.get("medium") or {}).get("url")) or ""
    return {"id": str(it.get("id")), "nome": str(sn.get("title") or it.get("id")), "handle": str(sn.get("customUrl") or ""), "avatar": str(avatar)}


def remove_account(account_id: str) -> bool:
    conta = STORE.remove(account_id)
    if not conta:
        return False
    with _LOCK:
        _TOKENS.pop(account_id, None)
    # Revoga a permissão no Google (melhor esforço: a conta sai do app de qualquer jeito).
    try:
        token = unprotect(conta.get("refresh_token") or "")
        if token:
            http_request("POST", REVOKE_URL, FORM_HEADERS, form({"token": token}), timeout=15)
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
        raise RedeError("Essa conta do YouTube não está mais conectada.", reconectar=True)
    client, _ = get_client()
    if not client:
        raise RedeError("O app do Google (ID do cliente OAuth) não está configurado.")
    try:
        refresh = unprotect(conta.get("refresh_token") or "")
    except Exception:
        raise RedeError("Não deu para abrir a permissão salva (ela só funciona no usuário do Windows que conectou). Conecte a conta de novo.", reconectar=True)
    try:
        status, _h, data = http_request("POST", TOKEN_URL, FORM_HEADERS, form({
            "client_id": client["client_id"],
            "client_secret": client["client_secret"],
            "refresh_token": refresh,
            "grant_type": "refresh_token",
        }), timeout=30)
    except OSError as exc:
        raise RedeError(f"Sem conexão com o Google: {exc}", temporario=True)
    if status != 200:
        raise _api_error(status, data, "Falha ao renovar o acesso da conta")
    tok = as_json(data)
    access = str(tok.get("access_token") or "")
    with _LOCK:
        _TOKENS[account_id] = (access, time.time() + float(tok.get("expires_in") or 3600) - 60)
    return access


# ---------------------------------------------------------------------------
# Envio
# ---------------------------------------------------------------------------

def _clean_text(s: str, limit: int) -> str:
    # A API recusa '<' e '>' no título e na descrição.
    s = (s or "").replace("<", "‹").replace(">", "›").strip()
    return s[:limit]


def build_metadata(titulo: str, descricao: str, privacidade: str) -> dict[str, Any]:
    titulo = _clean_text(titulo, 100) or "Corte da live"
    if "#shorts" not in (titulo + " " + descricao).lower():
        if len(titulo) + 8 <= 100:
            titulo = f"{titulo} #Shorts"
        else:
            descricao = f"{descricao}\n#Shorts".strip()
    descricao = _clean_text(descricao, 4900)
    tags: list[str] = []
    total = 0
    for t in dict.fromkeys(re.findall(r"#(\w+)", descricao, flags=re.UNICODE)):
        if t.lower() == "shorts":
            continue
        if total + len(t) + 1 > 450:
            break
        tags.append(t)
        total += len(t) + 1
    return {
        "snippet": {"title": titulo, "description": descricao, "tags": tags, "categoryId": CATEGORIA_JOGOS},
        "status": {"privacyStatus": STORE.clean_privacy(privacidade), "selfDeclaredMadeForKids": False},
    }


def upload_video(account_id: str, video: Path, titulo: str, descricao: str, privacidade: str = "public",
                 on_progress: Callable[[float], None] | None = None, cancel: threading.Event | None = None,
                 session_url: str = "", on_session: Callable[[str], None] | None = None) -> dict[str, str]:
    """Envia o vídeo e devolve {id, url}. session_url: retoma um envio interrompido."""
    try:
        return _upload(account_id, video, titulo, descricao, privacidade, on_progress, cancel, session_url, on_session)
    except Concluido as fin:
        if on_progress:
            on_progress(1.0)
        return {"id": fin.vid, "url": f"https://youtube.com/shorts/{fin.vid}"}


def _upload(account_id: str, video: Path, titulo: str, descricao: str, privacidade: str,
            on_progress: Callable[[float], None] | None, cancel: threading.Event | None,
            session_url: str, on_session: Callable[[str], None] | None) -> dict[str, str]:
    size = video.stat().st_size
    if size <= 0:
        raise RedeError("O arquivo do vídeo está vazio.")
    token = access_token(account_id)

    def _auth() -> dict[str, str]:
        return {"Authorization": f"Bearer {token}"}

    offset = 0
    if session_url:
        offset = _query_offset(session_url, size, _auth())
        if offset < 0:  # sessão expirou (dura ~1 semana) ou já terminou com erro
            session_url, offset = "", 0
    if not session_url:
        meta = json.dumps(build_metadata(titulo, descricao, privacidade), ensure_ascii=False).encode("utf-8")
        for tentativa in range(2):
            status, h, data = http_request(
                "POST", f"{UPLOAD_BASE}/videos?uploadType=resumable&part=snippet,status",
                {**_auth(), "Content-Type": "application/json; charset=UTF-8",
                 "X-Upload-Content-Type": "video/mp4", "X-Upload-Content-Length": str(size)},
                meta, timeout=60)
            if status == 401 and tentativa == 0:
                token = access_token(account_id, force=True)
                continue
            break
        if status != 200 or not h.get("location"):
            raise _api_error(status, data, "O YouTube recusou o início do envio")
        session_url = h["location"]
        if on_session:
            on_session(session_url)

    falhas = 0
    with video.open("rb") as fh:
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelado()
            if on_progress:
                on_progress(offset / size)
            fh.seek(offset)
            chunk = fh.read(CHUNK_SIZE)
            end = offset + len(chunk) - 1
            try:
                status, h, data = http_request(
                    "PUT", session_url,
                    {**_auth(), "Content-Type": "video/mp4", "Content-Length": str(len(chunk)),
                     "Content-Range": f"bytes {offset}-{end}/{size}"},
                    chunk, timeout=120)
            except OSError:
                status, h, data = 0, {}, b""
            if status in (200, 201):
                vid = str(as_json(data).get("id") or "")
                if not vid:
                    raise RedeError("O YouTube terminou o envio mas não devolveu o vídeo.")
                if on_progress:
                    on_progress(1.0)
                return {"id": vid, "url": f"https://youtube.com/shorts/{vid}"}
            if status == 308:
                offset = _range_end(h.get("range")) + 1
                falhas = 0
                continue
            if status == 401:
                token = access_token(account_id, force=True)
                offset = max(_query_offset(session_url, size, _auth()), 0)
                continue
            if status == 0 or status >= 500:
                falhas += 1
                if falhas > 6:
                    raise RedeError("A conexão com o YouTube caiu várias vezes. O envio continua de onde parou ao tentar de novo.", temporario=True)
                wait_or_cancel(min(2 ** falhas, 60), cancel)
                q = _query_offset(session_url, size, _auth())
                if q < 0:
                    raise RedeError("O YouTube cancelou esse envio. Tente de novo.")
                offset = q
                continue
            raise _api_error(status, data, "O YouTube recusou o vídeo")


def _range_end(header: str | None) -> int:
    # "bytes=0-524287" -> 524287 ; sem cabeçalho = nada recebido ainda
    if not header or "-" not in header:
        return -1
    try:
        return int(header.rsplit("-", 1)[1])
    except ValueError:
        return -1


def _query_offset(session_url: str, size: int, auth: dict[str, str]) -> int:
    """Quanto do arquivo o YouTube já recebeu nesta sessão (-1 se a sessão não vale mais)."""
    try:
        status, h, d = http_request("PUT", session_url, {**auth, "Content-Length": "0", "Content-Range": f"bytes */{size}"}, b"", timeout=30)
    except OSError:
        return 0
    if status == 308:
        return _range_end(h.get("range")) + 1
    if status in (200, 201):  # o último pedaço chegou, só a resposta se perdeu
        vid = str(as_json(d).get("id") or "")
        if vid:
            raise Concluido(vid)
    return -1
