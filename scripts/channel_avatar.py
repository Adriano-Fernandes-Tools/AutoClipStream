"""Foto de perfil do canal (Twitch / YouTube / Kick) com cache local.

Lê a página pública do canal, pega a imagem indicada em <meta property="og:image">
e guarda em DATA_ROOT/avatars/. Não usa login nem chave de API.
"""

from __future__ import annotations

import hashlib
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
GENERIC_RETRY_SEC = 20 * 60         # página sem dados do canal: tenta de novo em 20 min
# Com o canal offline a Twitch entrega uma página genérica, cujo og:image é o logo da
# própria Twitch (ttv-static-metadata/twitch_logo3.jpg), não a foto do canal.
_GENERIC_OG_MARKERS = ("ttv-static-metadata/",)
# SHA-256 do twitch_logo3.jpg, para limpar caches antigos que guardaram o logo.
_GENERIC_IMG_SHA256 = {"a4180307e9d6947d5df679b418c85befed6464d05928f8d659624bf8694fa741"}


class _PaginaGenerica(Exception):
    """A página não trouxe os dados do canal (ex.: Twitch com o canal offline)."""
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
    src_path = AVATAR_DIR / f"{safe}.src"  # URL de onde a foto veio
    fail_path = AVATAR_DIR / f"{safe}.fail"

    def _cached() -> tuple[bytes, str] | None:
        if img_path.exists():
            data = img_path.read_bytes()
            mime = _guess_mime(data)
            if mime:
                return data, mime
        return None

    if img_path.exists() and not src_path.exists():
        # Cache de versão anterior: podia ter guardado o logo da Twitch no lugar da foto.
        try:
            if hashlib.sha256(img_path.read_bytes()).hexdigest() in _GENERIC_IMG_SHA256:
                img_path.unlink(missing_ok=True)
                fail_path.unlink(missing_ok=True)
            else:
                src_path.write_text("(cache anterior)", encoding="utf-8")
        except OSError:
            pass

    def _fresh() -> bool:
        return img_path.exists() and time.time() - img_path.stat().st_mtime < CACHE_TTL_SEC

    def _failed_recently() -> bool:
        try:
            motivo = fail_path.read_text(encoding="utf-8").split()[0]
            idade = time.time() - fail_path.stat().st_mtime
        except (OSError, IndexError):
            return False
        return idade < (GENERIC_RETRY_SEC if motivo == "generica" else FAIL_RETRY_SEC)

    if _fresh() or _failed_recently():
        return _cached()

    page = _channel_page_url(channel_url or "")
    if not page:
        return _cached()

    with _lock_for(safe):
        # Outra thread pode ter baixado enquanto esperávamos a trava.
        if _fresh() or _failed_recently():
            return _cached()
        try:
            # A Twitch alterna entre a página completa e a genérica: algumas tentativas resolvem.
            for tentativa in range(3):
                og = _find_og_image(page)
                if not og:
                    raise ValueError("og:image não encontrado")
                if not any(m in og for m in _GENERIC_OG_MARKERS):
                    break
                if tentativa < 2:
                    time.sleep(1.0)
            else:
                raise _PaginaGenerica()
            img_url = urllib.parse.urljoin(page, og.replace("&amp;", "&"))
            if urllib.parse.urlparse(img_url).scheme not in ("http", "https"):
                raise ValueError("URL de imagem inválida")
            data, _ = _http_get(img_url, MAX_BYTES)
            if not _guess_mime(data):
                raise ValueError("arquivo não é imagem")
            tmp = img_path.with_suffix(".tmp")
            tmp.write_bytes(data)
            tmp.replace(img_path)
            src_path.write_text(img_url, encoding="utf-8")
            fail_path.unlink(missing_ok=True)
        except _PaginaGenerica:
            _mark_failed(fail_path, "generica")
        except Exception:
            _mark_failed(fail_path, "erro")
    return _cached()


def _mark_failed(fail_path: Path, motivo: str) -> None:
    try:
        fail_path.write_text(f"{motivo} {int(time.time())}", encoding="utf-8")
    except OSError:
        pass


def clear_channel_avatar(channel_name: str) -> None:
    """Remove a foto em cache (ex.: quando a URL do canal muda)."""
    safe = sanitize_channel_name(channel_name)
    for suffix in (".img", ".src", ".fail"):
        (AVATAR_DIR / f"{safe}{suffix}").unlink(missing_ok=True)
