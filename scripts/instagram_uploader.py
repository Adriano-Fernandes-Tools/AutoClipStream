"""Envio de clipes para o Instagram Reels (Instagram API com login do Instagram) — PRONTO, MAS DESLIGADO.

A rede só aparece na aba Publicar quando publisher.REDES_ATIVAS["instagram"] = True.

Para habilitar:
  1. Crie um app em developers.facebook.com com o produto "Instagram" > "API com login
     do Instagram" e as permissões instagram_business_basic e
     instagram_business_content_publish (precisa da revisão do app pela Meta para
     contas que não são da equipe do app).
  2. Só contas PROFISSIONAIS (Criador ou Empresa) conseguem postar pela API.
  3. A Meta exige redirect HTTPS cadastrado. Duas opções:
     - se aceitar o endereço local, cadastre http://127.0.0.1:8795/oauth/instagram; ou
     - publique uma página HTTPS sua (ex.: GitHub Pages) que repasse a query para
       http://127.0.0.1:8795/oauth/instagram (location.replace com o mesmo ?code=&state=)
       e informe essa URL em "redirect_uri" no arquivo do app.
  4. Coloque {"app_id": "...", "app_secret": "...", "redirect_uri": "(opcional)"} em
     <raiz>/instagram_client.json (vai no build) ou importe pela aba Publicar.
  5. Confira esta implementação na documentação atual antes de liberar (a versão da
     Graph API e os campos podem ter mudado desde que foi escrita).

Login: código -> token curto -> token longo (60 dias, renovado sozinho quando faltar
menos de 10 dias). O token fica criptografado com a DPAPI.
Envio: cria o contêiner REELS com upload retomável -> envia o arquivo para o
rupload -> espera o processamento -> media_publish -> busca o link do post.
"""

from __future__ import annotations

import http.client
import json
import threading
import time
import urllib.parse
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from redes_comum import (
    FORM_HEADERS, AccountStore, Cancelado, PendingAuth, RedeError, as_json, form,
    http_request, load_client, protect, remove_client, save_client, unprotect,
    wait_or_cancel,
)

__all__ = ["Cancelado", "RedeError"]

REDE = "instagram"
NOME = "Instagram Reels"

GRAPH_VERSION = "v23.0"
AUTH_URL = "https://www.instagram.com/oauth/authorize"
TOKEN_URL = "https://api.instagram.com/oauth/access_token"
GRAPH_BASE = "https://graph.instagram.com"

SCOPES = ("instagram_business_basic", "instagram_business_content_publish")
CALLBACK_PATH = "/oauth/instagram"
PRIVACIDADES = ("public",)  # o Instagram não tem privacidade por post
RENOVAR_SE_FALTAR_S = 10 * 86400
SEND_BLOCK = 1024 * 1024

STORE = AccountStore(REDE, PRIVACIDADES, "public")
_PENDING = PendingAuth()
_LOCK = threading.RLock()


# ---------------------------------------------------------------------------
# App da Meta
# ---------------------------------------------------------------------------

def _parse_client(data: Any) -> dict[str, str] | None:
    if not isinstance(data, dict):
        return None
    app_id = str(data.get("app_id") or "").strip()
    sec = str(data.get("app_secret") or "").strip()
    if not app_id or not sec:
        return None
    return {"app_id": app_id, "app_secret": sec, "redirect_uri": str(data.get("redirect_uri") or "").strip()}


def get_client() -> tuple[dict[str, str] | None, str]:
    return load_client(REDE, _parse_client)


def import_client(raw_json: str) -> dict[str, str]:
    try:
        data = json.loads(raw_json)
    except Exception:
        raise RedeError("Dados do app do Instagram inválidos.")
    c = _parse_client(data)
    if not c:
        raise RedeError("Informe o ID e a chave secreta do app do Instagram (Meta for Developers).")
    save_client(REDE, c)
    return c


def remove_imported_client() -> None:
    remove_client(REDE)


# ---------------------------------------------------------------------------
# Erros
# ---------------------------------------------------------------------------

def _api_error(status: int, data: bytes, contexto: str) -> RedeError:
    j = as_json(data)
    err = j.get("error")
    if isinstance(err, dict):
        code = int(err.get("code") or 0)
        sub = int(err.get("error_subcode") or 0)
        msg = str(err.get("error_user_msg") or err.get("message") or "")
        if code == 190:
            return RedeError("A permissão dessa conta do Instagram expirou ou foi removida. Conecte a conta de novo.", reconectar=True)
        if code in (4, 17, 32, 613) or sub == 2207042:
            return RedeError("Essa conta atingiu o limite de posts/pedidos do Instagram. O app tenta de novo depois.", temporario=True)
        if code == 10 or code == 200:
            return RedeError("A conta não autorizou publicar. Conecte de novo com uma conta profissional e aceite as permissões.", reconectar=True)
        return RedeError(f"{contexto}: {msg or f'erro {code}'}")
    if isinstance(j.get("error_message"), str):  # endpoint de token
        return RedeError(f"{contexto}: {j['error_message']}")
    if status >= 500 or status == 0:
        return RedeError(f"{contexto}: o Instagram está instável (HTTP {status}).", temporario=True)
    return RedeError(f"{contexto}: HTTP {status}")


def _graph(method: str, path: str, params: dict[str, Any], timeout: float = 60) -> dict[str, Any]:
    url = f"{GRAPH_BASE}/{GRAPH_VERSION}{path}"
    try:
        if method == "GET":
            status, _h, data = http_request("GET", f"{url}?{urllib.parse.urlencode(params)}", timeout=timeout)
        else:
            status, _h, data = http_request("POST", url, FORM_HEADERS, form(params), timeout=timeout)
    except OSError as exc:
        raise RedeError(f"Sem conexão com o Instagram: {exc}", temporario=True)
    if status != 200:
        raise _api_error(status, data, "O Instagram recusou o pedido")
    return as_json(data)


# ---------------------------------------------------------------------------
# Login
# ---------------------------------------------------------------------------

def _redirect(client: dict[str, str], local_redirect: str) -> str:
    return client.get("redirect_uri") or local_redirect


def start_auth(redirect_uri: str) -> str:
    client, _ = get_client()
    if not client:
        raise RedeError("Configure o app do Instagram antes de conectar uma conta.")
    redirect = _redirect(client, redirect_uri)
    state = _PENDING.start(redirect_uri=redirect)
    params = {
        "client_id": client["app_id"],
        "redirect_uri": redirect,
        "response_type": "code",
        "scope": ",".join(SCOPES),
        "state": state,
        "force_reauth": "true",
    }
    return f"{AUTH_URL}?{urllib.parse.urlencode(params)}"


def finish_auth(state: str, code: str) -> dict[str, Any]:
    pend = _PENDING.pop(state)
    if not pend:
        raise RedeError("Esse login expirou ou já foi usado. Clique em 'Conectar conta' de novo.")
    client, _ = get_client()
    if not client:
        raise RedeError("O app do Instagram foi removido no meio do login.")
    code = code.split("#", 1)[0]  # o Instagram às vezes devolve "...#_" no fim
    status, _h, data = http_request("POST", TOKEN_URL, FORM_HEADERS, form({
        "client_id": client["app_id"],
        "client_secret": client["app_secret"],
        "grant_type": "authorization_code",
        "redirect_uri": pend["redirect_uri"],
        "code": code,
    }))
    tok = as_json(data)
    if isinstance(tok.get("data"), list) and tok["data"]:
        tok = tok["data"][0]
    if status != 200 or not tok.get("access_token"):
        raise _api_error(status, data, "Falha no login do Instagram")
    perms = tok.get("permissions")
    if isinstance(perms, str):
        perms = perms.split(",")
    if perms and "instagram_business_content_publish" not in perms:
        raise RedeError("Sem a permissão de publicar não dá para postar. Conecte de novo e aceite todas as permissões.")

    # Troca o token curto (1 h) pelo longo (60 dias).
    status, _h, data = http_request("GET", f"{GRAPH_BASE}/access_token?" + urllib.parse.urlencode({
        "grant_type": "ig_exchange_token", "client_secret": client["app_secret"], "access_token": tok["access_token"],
    }))
    longo = as_json(data)
    if status != 200 or not longo.get("access_token"):
        raise _api_error(status, data, "Falha ao obter o acesso longo do Instagram")
    access = str(longo["access_token"])
    expira = time.time() + float(longo.get("expires_in") or 60 * 86400)

    me = _graph("GET", "/me", {"fields": "user_id,username,name,profile_picture_url,account_type", "access_token": access})
    if str(me.get("account_type") or "").upper() == "PERSONAL":
        raise RedeError("Essa é uma conta pessoal do Instagram. Mude para conta profissional (Criador ou Empresa) para postar pela API.")
    user_id = str(me.get("user_id") or me.get("id") or tok.get("user_id") or "")
    conta = {
        "id": user_id,
        "nome": f"@{me.get('username')}" if me.get("username") else (me.get("name") or "Conta do Instagram"),
        "handle": str(me.get("name") or ""),
        "avatar": str(me.get("profile_picture_url") or ""),
        "conectado_em": datetime.now().isoformat(timespec="seconds"),
        "access_token": protect(access),
        "expira_em": expira,
        "renovado_em": time.time(),
    }
    STORE.upsert(conta)
    return {k: v for k, v in conta.items() if k != "access_token"}


def remove_account(account_id: str) -> bool:
    # A Graph API do Instagram não tem revogação por token: a conta sai do app e o
    # usuário pode remover o acesso em Configurações > Apps e sites do Instagram.
    return STORE.remove(account_id) is not None


def access_token(account_id: str) -> str:
    conta = STORE.get_raw(account_id)
    if not conta:
        raise RedeError("Essa conta do Instagram não está mais conectada.", reconectar=True)
    try:
        token = unprotect(conta.get("access_token") or "")
    except Exception:
        raise RedeError("Não deu para abrir a permissão salva. Conecte a conta do Instagram de novo.", reconectar=True)
    agora = time.time()
    expira = float(conta.get("expira_em") or 0)
    if expira and expira <= agora:
        raise RedeError("A permissão dessa conta do Instagram venceu (60 dias sem uso). Conecte a conta de novo.", reconectar=True)
    # Renova quando faltar pouco (a Meta só deixa renovar tokens com mais de 24 h).
    if expira - agora < RENOVAR_SE_FALTAR_S and agora - float(conta.get("renovado_em") or 0) > 86400:
        with _LOCK:
            try:
                status, _h, data = http_request("GET", f"{GRAPH_BASE}/refresh_access_token?" + urllib.parse.urlencode({
                    "grant_type": "ig_refresh_token", "access_token": token,
                }), timeout=30)
                novo = as_json(data)
                if status == 200 and novo.get("access_token"):
                    token = str(novo["access_token"])
                    STORE.update(account_id, access_token=protect(token), renovado_em=agora,
                                 expira_em=agora + float(novo.get("expires_in") or 60 * 86400))
            except OSError:
                pass
    return token


# ---------------------------------------------------------------------------
# Envio
# ---------------------------------------------------------------------------

def caption(titulo: str, descricao: str) -> str:
    return f"{(titulo or '').strip()}\n\n{(descricao or '').strip()}".strip()[:2150]


def _send_file(uri: str, token: str, video: Path, size: int, on_progress: Callable[[float], None] | None,
               cancel: threading.Event | None) -> None:
    """Manda o arquivo para o rupload em blocos, informando o progresso."""
    u = urllib.parse.urlsplit(uri)
    conn_cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(u.netloc, timeout=180)
    try:
        conn.putrequest("POST", u.path + (f"?{u.query}" if u.query else ""))
        for k, v in {"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(size),
                     "Content-Length": str(size), "Content-Type": "application/octet-stream"}.items():
            conn.putheader(k, v)
        conn.endheaders()
        enviado = 0
        with video.open("rb") as fh:
            while True:
                if cancel is not None and cancel.is_set():
                    raise Cancelado()
                block = fh.read(SEND_BLOCK)
                if not block:
                    break
                conn.send(block)
                enviado += len(block)
                if on_progress:
                    on_progress(enviado / size * 0.8)
        resp = conn.getresponse()
        data = resp.read()
        if resp.status != 200 or not as_json(data).get("success", True):
            raise _api_error(resp.status, data, "O Instagram recusou o arquivo")
    finally:
        conn.close()


def upload_video(account_id: str, video: Path, titulo: str, descricao: str, privacidade: str = "public",
                 on_progress: Callable[[float], None] | None = None, cancel: threading.Event | None = None,
                 session_url: str = "", on_session: Callable[[str], None] | None = None) -> dict[str, str]:
    """Publica o vídeo como Reels e devolve {id, url}."""
    size = video.stat().st_size
    if size <= 0:
        raise RedeError("O arquivo do vídeo está vazio.")
    token = access_token(account_id)

    cont = _graph("POST", f"/{account_id}/media", {
        "media_type": "REELS", "upload_type": "resumable", "caption": caption(titulo, descricao),
        "share_to_feed": "true", "access_token": token,
    })
    container_id, uri = str(cont.get("id") or ""), str(cont.get("uri") or "")
    if not container_id or not uri:
        raise RedeError("O Instagram não devolveu o endereço de envio.")

    for tentativa in range(3):
        try:
            _send_file(uri, token, video, size, on_progress, cancel)
            break
        except (OSError, http.client.HTTPException):
            if tentativa == 2:
                raise RedeError("A conexão com o Instagram caiu várias vezes. Tente de novo.", temporario=True)
            wait_or_cancel(2 ** (tentativa + 1), cancel)

    # O Instagram processa o vídeo antes de deixar publicar (até ~10 min).
    for _ in range(120):
        wait_or_cancel(5, cancel)
        st = _graph("GET", f"/{container_id}", {"fields": "status_code,status", "access_token": token})
        code = str(st.get("status_code") or "")
        if code in ("FINISHED", "PUBLISHED"):
            break
        if code in ("ERROR", "EXPIRED"):
            raise RedeError(f"O Instagram não aceitou o vídeo ({st.get('status') or code}).")
    else:
        raise RedeError("O Instagram demorou demais para processar o vídeo. Tente de novo.", temporario=True)
    if on_progress:
        on_progress(0.95)

    pub = _graph("POST", f"/{account_id}/media_publish", {"creation_id": container_id, "access_token": token})
    media_id = str(pub.get("id") or "")
    if not media_id:
        raise RedeError("O Instagram não confirmou a publicação.")
    url = "https://www.instagram.com/"
    try:
        url = str(_graph("GET", f"/{media_id}", {"fields": "permalink", "access_token": token}).get("permalink") or url)
    except RedeError:
        pass
    if on_progress:
        on_progress(1.0)
    return {"id": media_id, "url": url}
