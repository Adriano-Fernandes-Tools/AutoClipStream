"""Foto de perfil do canal (Twitch / YouTube / Kick) com cache local.

Lê a página pública do canal, pega a imagem indicada em <meta property="og:image">
e guarda em DATA_ROOT/avatars/. Não usa login nem chave de API.
"""

from __future__ import annotations

import re
import threading
import time
import urllib.parse
import urllib.request
from pathlib import Path

from config import DATA_ROOT, sanitize_channel_name

AVATAR_DIR = DATA_ROOT / "avatars"
CACHE_TTL_SEC = 7 * 24 * 3600       # renova a foto 1x por semana
FAIL_RETRY_SEC = 6 * 3600           # após falha, tenta de novo em 6h
MAX_BYTES = 3 * 1024 * 1024

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36"
)
_OG_RE = re.compile(
    r'<meta[^>]+(?:property|name)=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']'
    r'|<meta[^>]+content=["\']([^"\']+)["\'][^>]+(?:property|name)=["\']og:image["\']',
    re.IGNORECASE,
)
_ALLOWED_HOSTS = ("twitch.tv", "youtube.com", "youtu.be", "kick.com")
_LOCKS: dict[str, threading.Lock] = {}
_LOCKS_GUARD = threading.Lock()


def _lock_for(key: str) -> threading.Lock:
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _channel_page_url(url: str) -> str | None:
    """Normaliza a URL da live para a página do canal (ex.: remove /live do YouTube)."""
    try:
        p = urllib.parse.urlparse(url.strip())
    except ValueError:
        return None
    host = (p.hostname or "").lower()
    if p.scheme not in ("http", "https") or not any(host == h or host.endswith("." + h) for h in _ALLOWED_HOSTS):
        return None
    path = p.path.rstrip("/")
    if "youtube.com" in host and path.endswith("/live"):
        path = path[: -len("/live")]
    return urllib.parse.urlunparse((p.scheme, p.netloc, path or "/", "", "", ""))


def _http_get(url: str, limit: int) -> tuple[bytes, str]:
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=8) as resp:
        data = resp.read(limit + 1)
        ctype = resp.headers.get("Content-Type", "")
    if len(data) > limit:
        raise ValueError("resposta grande demais")
    return data, ctype


def _find_og_image(url: str, limit: int = 8 * 1024 * 1024) -> str | None:
    """Lê a página em pedaços e para assim que acha o og:image.

    A página de canal do YouTube passa de 2 MB; não precisamos baixá-la inteira.
    """
    req = urllib.request.Request(url, headers={"User-Agent": _UA, "Accept-Language": "pt-BR,pt;q=0.9,en;q=0.8"})
    buf = b""
    with urllib.request.urlopen(req, timeout=10) as resp:
        while len(buf) < limit:
            chunk = resp.read(128 * 1024)
            if not chunk:
                break
            # Reprocessa só o fim já lido + o novo pedaço (a tag pode cair na emenda).
            tail_start = max(0, len(buf) - 2048)
            buf += chunk
            m = _OG_RE.search(buf[tail_start:].decode("utf-8", errors="replace"))
            if m:
                return m.group(1) or m.group(2)
    return None


def _guess_mime(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "image/webp"
    if data[:6] in (b"GIF87a", b"GIF89a"):
        return "image/gif"
    return ""


def get_channel_avatar(channel_name: str, channel_url: str) -> tuple[bytes, str] | None:
    """Retorna (bytes, mime) da foto do canal, usando cache; None se não houver."""
    safe = sanitize_channel_name(channel_name)
    if not safe:
        return None
    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    img_path = AVATAR_DIR / f"{safe}.img"
    fail_path = AVATAR_DIR / f"{safe}.fail"

    def _cached() -> tuple[bytes, str] | None:
        if img_path.exists():
            data = img_path.read_bytes()
            mime = _guess_mime(data)
            if mime:
                return data, mime
        return None

    now = time.time()
    if img_path.exists() and now - img_path.stat().st_mtime < CACHE_TTL_SEC:
        return _cached()
    if fail_path.exists() and now - fail_path.stat().st_mtime < FAIL_RETRY_SEC:
        return _cached()

    page = _channel_page_url(channel_url or "")
    if not page:
        return _cached()

    with _lock_for(safe):
        # Outra thread pode ter baixado enquanto esperávamos a trava.
        if img_path.exists() and time.time() - img_path.stat().st_mtime < CACHE_TTL_SEC:
            return _cached()
        try:
            og = _find_og_image(page)
            if not og:
                raise ValueError("og:image não encontrado")
            img_url = urllib.parse.urljoin(page, og.replace("&amp;", "&"))
            if urllib.parse.urlparse(img_url).scheme not in ("http", "https"):
                raise ValueError("URL de imagem inválida")
            data, _ = _http_get(img_url, MAX_BYTES)
            if not _guess_mime(data):
                raise ValueError("arquivo não é imagem")
            tmp = img_path.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(img_path)
            fail_path.unlink(missing_ok=True)
        except Exception:
            try:
                fail_path.write_text(str(int(time.time())), encoding="utf-8")
            except OSError:
                pass
    return _cached()


def clear_channel_avatar(channel_name: str) -> None:
    """Remove a foto em cache (ex.: quando a URL do canal muda)."""
    safe = sanitize_channel_name(channel_name)
    for suffix in (".img", ".fail"):
        (AVATAR_DIR / f"{safe}{suffix}").unlink(missing_ok=True)
