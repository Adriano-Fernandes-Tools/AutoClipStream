"""Base comum dos módulos de envio para as redes (YouTube, TikTok, Instagram).

- erros com mensagem pronta para o usuário (RedeError) e cancelamento (Cancelado);
- HTTP simples (http.client: sem redirecionamento automático, que atrapalha uploads);
- proteção dos tokens com a DPAPI do Windows (só o usuário que conectou consegue abrir);
- contas conectadas e preferências por canal: <dados>/contas/<rede>_contas.json;
- credenciais do app de cada rede: <dados>/contas/<rede>_client.json (importado pelo
  usuário) ou <bundle>/<rede>_client.json (embutido no build). Tudo fora do git.
"""

from __future__ import annotations

import base64
import hashlib
import http.client
import json
import os
import secrets
import threading
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable

from config import BUNDLE_DIR, DATA_ROOT

CONTAS_DIRNAME = "contas"
SECRET_KEYS = ("refresh_token", "access_token")


class RedeError(Exception):
    """Erro com mensagem pronta para mostrar ao usuário.

    reconectar: a permissão da conta não vale mais (precisa conectar de novo).
    temporario: limite do dia / instabilidade: o item espera e tenta de novo depois.
    """

    def __init__(self, msg: str, *, reconectar: bool = False, temporario: bool = False) -> None:
        super().__init__(msg)
        self.reconectar = reconectar
        self.temporario = temporario


class Cancelado(Exception):
    pass


class Concluido(Exception):
    """O envio já terminou (ex.: a resposta do último pedaço se perdeu, mas o vídeo chegou)."""

    def __init__(self, vid: str) -> None:
        super().__init__(vid)
        self.vid = vid


# ---------------------------------------------------------------------------
# Arquivos
# ---------------------------------------------------------------------------

def contas_dir() -> Path:
    d = DATA_ROOT / CONTAS_DIRNAME
    d.mkdir(parents=True, exist_ok=True)
    return d


def write_json(path: Path, data: Any) -> None:
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(path)


def load_client(rede: str, parse: Callable[[Any], dict[str, str] | None]) -> tuple[dict[str, str] | None, str]:
    """(credenciais, origem) — origem: 'importado', 'embutido' ou ''."""
    nome = f"{rede}_client.json"
    for path, origem in ((contas_dir() / nome, "importado"), (BUNDLE_DIR / nome, "embutido")):
        try:
            if path.is_file():
                c = parse(json.loads(path.read_text(encoding="utf-8-sig")))
                if c:
                    return c, origem
        except Exception:
            continue
    return None, ""


def save_client(rede: str, data: Any) -> None:
    write_json(contas_dir() / f"{rede}_client.json", data)


def remove_client(rede: str) -> None:
    (contas_dir() / f"{rede}_client.json").unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Contas conectadas
# ---------------------------------------------------------------------------

class AccountStore:
    """Contas de uma rede + conta/privacidade preferidas por canal."""

    def __init__(self, rede: str, privacidades: tuple[str, ...], privacidade_padrao: str) -> None:
        self.rede = rede
        self.privacidades = privacidades
        self.privacidade_padrao = privacidade_padrao
        self.lock = threading.RLock()

    @property
    def path(self) -> Path:
        return contas_dir() / f"{self.rede}_contas.json"

    def load(self) -> dict[str, Any]:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                data.setdefault("contas", [])
                data.setdefault("por_canal", {})
                return data
        except Exception:
            pass
        return {"versao": 1, "contas": [], "por_canal": {}}

    def save(self, data: dict[str, Any]) -> None:
        write_json(self.path, data)

    def list(self) -> list[dict[str, Any]]:
        with self.lock:
            contas = self.load()["contas"]
        return [{k: v for k, v in c.items() if k not in SECRET_KEYS and not k.startswith("_")} for c in contas]

    def get_raw(self, account_id: str) -> dict[str, Any] | None:
        with self.lock:
            return next((c for c in self.load()["contas"] if c.get("id") == account_id), None)

    def upsert(self, conta: dict[str, Any]) -> None:
        with self.lock:
            data = self.load()
            data["contas"] = [c for c in data["contas"] if c.get("id") != conta["id"]] + [conta]
            self.save(data)

    def update(self, account_id: str, **fields: Any) -> None:
        with self.lock:
            data = self.load()
            for c in data["contas"]:
                if c.get("id") == account_id:
                    c.update(fields)
            self.save(data)

    def remove(self, account_id: str) -> dict[str, Any] | None:
        with self.lock:
            data = self.load()
            conta = next((c for c in data["contas"] if c.get("id") == account_id), None)
            if not conta:
                return None
            data["contas"] = [c for c in data["contas"] if c.get("id") != account_id]
            for pref in data["por_canal"].values():
                if pref.get("conta") == account_id:
                    pref["conta"] = ""
            self.save(data)
            return conta

    def has(self, account_id: str) -> bool:
        return bool(account_id) and self.get_raw(account_id) is not None

    def name(self, account_id: str) -> str:
        c = self.get_raw(account_id)
        return str((c or {}).get("nome") or account_id)

    def prefs(self, channel: str) -> dict[str, Any]:
        with self.lock:
            data = self.load()
        pref = data["por_canal"].get(channel) or {}
        ids = {c["id"] for c in data["contas"]}
        conta = pref.get("conta") if pref.get("conta") in ids else (data["contas"][0]["id"] if len(data["contas"]) == 1 else "")
        priv = pref.get("privacidade") if pref.get("privacidade") in self.privacidades else self.privacidade_padrao
        return {"conta": conta, "privacidade": priv}

    def set_prefs(self, channel: str, conta: str, privacidade: str) -> None:
        with self.lock:
            data = self.load()
            data["por_canal"][channel] = {"conta": conta, "privacidade": self.clean_privacy(privacidade)}
            self.save(data)

    def clean_privacy(self, privacidade: str) -> str:
        return privacidade if privacidade in self.privacidades else self.privacidade_padrao


class PendingAuth:
    """Logins abertos no navegador esperando a volta (state -> dados), por até 15 min."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._items: dict[str, dict[str, Any]] = {}

    def start(self, **data: Any) -> str:
        state = secrets.token_urlsafe(24)
        with self._lock:
            agora = time.time()
            for k in [k for k, v in self._items.items() if agora - v["_criado"] > 900]:
                self._items.pop(k, None)
            self._items[state] = {**data, "_criado": agora}
        return state

    def pop(self, state: str) -> dict[str, Any] | None:
        with self._lock:
            return self._items.pop(state, None)


# ---------------------------------------------------------------------------
# Proteção dos tokens (DPAPI)
# ---------------------------------------------------------------------------

def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class _Blob(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.WinDLL("crypt32")
    kernel32 = ctypes.WinDLL("kernel32")
    kernel32.LocalFree.argtypes = [ctypes.c_void_p]
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = _Blob(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = _Blob()
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    # CRYPTPROTECT_UI_FORBIDDEN = 0x1
    if not fn(ctypes.byref(blob_in), None, None, None, None, 0x1, ctypes.byref(blob_out)):
        raise OSError("DPAPI falhou")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(ctypes.cast(blob_out.pbData, ctypes.c_void_p))


def protect(secret: str) -> str:
    raw = secret.encode("utf-8")
    if os.name == "nt":
        try:
            return "dpapi:" + base64.b64encode(_dpapi(raw, True)).decode("ascii")
        except Exception:
            pass
    return "plain:" + base64.b64encode(raw).decode("ascii")


def unprotect(stored: str) -> str:
    kind, _, b64 = (stored or "").partition(":")
    raw = base64.b64decode(b64.encode("ascii")) if b64 else b""
    if kind == "dpapi":
        return _dpapi(raw, False).decode("utf-8")
    return raw.decode("utf-8")


def b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def new_pkce(hex_challenge: bool = False) -> tuple[str, str]:
    """(verifier, challenge S256). TikTok (apps de computador) usa o hash em hexadecimal."""
    verifier = b64url(secrets.token_bytes(48))
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, (digest.hex() if hex_challenge else b64url(digest))


# ---------------------------------------------------------------------------
# HTTP
# ---------------------------------------------------------------------------

def http_request(method: str, url: str, headers: dict[str, str] | None = None, body: bytes | None = None,
         timeout: float = 60.0) -> tuple[int, dict[str, str], bytes]:
    u = urllib.parse.urlsplit(url)
    conn_cls = http.client.HTTPSConnection if u.scheme == "https" else http.client.HTTPConnection
    conn = conn_cls(u.netloc, timeout=timeout)
    try:
        path = u.path + (f"?{u.query}" if u.query else "")
        conn.request(method, path or "/", body=body, headers=headers or {})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


def as_json(data: bytes) -> dict[str, Any]:
    try:
        out = json.loads(data.decode("utf-8") or "{}")
        return out if isinstance(out, dict) else {}
    except Exception:
        return {}


def form(data: dict[str, Any]) -> bytes:
    return urllib.parse.urlencode(data).encode("ascii")


FORM_HEADERS = {"Content-Type": "application/x-www-form-urlencoded"}


def wait_or_cancel(seconds: float, cancel: threading.Event | None) -> None:
    if cancel is not None:
        if cancel.wait(seconds):
            raise Cancelado()
    else:
        time.sleep(seconds)
