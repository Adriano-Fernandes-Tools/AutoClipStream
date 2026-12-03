"""Captura de chat ao vivo (Twitch IRC anônimo) e análise com detecção de idioma.

Conecta em modo somente leitura ao IRC da Twitch (justinfan), grava mensagens
sincronizadas com o bloco .mkv ativo em arquivos <stem>.chat.jsonl e analisa:
  1. Idioma predominante do chat (pt, en, es, ...) para escolher os marcadores certos.
  2. Picos de velocidade de mensagens + densidade de reações/emotes por janela de 10s.
"""

from __future__ import annotations

import json
import random
import re
import socket
import ssl
import threading
import time
from collections import Counter
from pathlib import Path
from typing import Any, Callable

TWITCH_IRC_HOST = "irc.chat.twitch.tv"
# IRC com TLS. A 443 vem primeiro: muitas redes, provedores e antivírus derrubam as portas
# de IRC (6697/6667) com "conexão cancelada pelo host remoto" (WinError 10054), e a
# Twitch aceita o mesmo chat na 443, a porta do HTTPS, que quase nunca é bloqueada.
TWITCH_IRC_PORTS = (443, 6697)


def _connect_irc() -> ssl.SSLSocket:
    """Conecta ao IRC da Twitch tentando as portas em ordem; erro da última se nenhuma der."""
    last_exc: Exception | None = None
    for port in TWITCH_IRC_PORTS:
        raw_sock: socket.socket | None = None
        try:
            raw_sock = socket.create_connection((TWITCH_IRC_HOST, port), timeout=15)
            return ssl.create_default_context().wrap_socket(raw_sock, server_hostname=TWITCH_IRC_HOST)
        except Exception as exc:
            last_exc = exc
            if raw_sock is not None:
                try:
                    raw_sock.close()
                except Exception:
                    pass
    assert last_exc is not None
    raise last_exc

# Marcadores para identificar o idioma do chat antes de pontuar reações
_LANG_STOPWORDS: dict[str, set[str]] = {
    "pt": {
        "que", "nao", "não", "uma", "com", "pra", "pro", "isso", "aqui",
        "cara", "mano", "muito", "vai", "voce", "você", "vc", "ele", "ela",
        "mds", "eita", "oxe", "krl", "kkk", "kkkk", "rsrs", "tá", "ta", "né", "ne",
        "meu", "minha", "esse", "essa", "tudo", "bem", "sim", "oi", "ola",
    },
    "en": {
        "the", "and", "you", "that", "this", "for", "with", "what", "bro",
        "lol", "lul", "lmao", "lmfao", "kekw", "omegalul", "wtf", "yes",
        "like", "just", "not", "is", "are", "was", "have", "can", "why",
        "how", "omg", "bruh", "fr", "nah", "sheesh",
    },
    "es": {
        "el", "la", "los", "las", "por", "para", "con", "jajaja", "jaja",
        "wey", "alv", "muy", "esto", "pero", "como", "esta", "está", "ese",
        "esa", "hola", "si", "sí", "xd", "no", "que",
    },
}

# Padrões de reação/hype específicos por idioma detectado
_REACTION_REGEX_BY_LANG: dict[str, re.Pattern[str]] = {
    "pt": re.compile(
        r"\b(kkk+|haha+|rsrs+|hue+|mano+|mds|meu deus|caral+ho|krl|eita|oxe|"
        r"clipa|clippa|salva|pog|poggers|kekw|lul|tankei|intankavel|intankável|"
        r"slk|seloko|brabo|lenda|f|gg|rip)\b|[?!]{2,}",
        re.IGNORECASE | re.UNICODE,
    ),
    "en": re.compile(
        r"\b(lul+|kekw|omegalul|lmao+|lmfao+|rofl|pog+|poggers|pogchamp|"
        r"wtf|omg|bruh|bro+|no way|clip it|clip|w|l|rip|gg|sheesh|insane|crazy)\b|[?!]{2,}",
        re.IGNORECASE | re.UNICODE,
    ),
    "es": re.compile(
        r"\b(jajaja+|jaja+|xd+|alv|no puede ser|clip|dios|god|bro+|"
        r"kekw|lul|pog|rip|gg|f|nmms|no mames)\b|[?!]{2,}",
        re.IGNORECASE | re.UNICODE,
    ),
}

_PRIVMSG_RE = re.compile(r"^:(?P<user>[^!]+)![^ ]+ PRIVMSG #[^ ]+ :(?P<msg>.*)$")


def extract_twitch_channel_login(url: str) -> str | None:
    """Extrai o login do canal a partir de uma URL da Twitch."""
    m = re.search(r"twitch\.tv/([a-zA-Z0-9_]+)", url or "", re.IGNORECASE)
    if not m:
        return None
    login = m.group(1).lower()
    if login in ("videos", "directory", "settings", "subscriptions"):
        return None
    return login


class TwitchChatRecorder:
    """Thread daemon que captura mensagens do chat da Twitch e grava junto ao bloco atual."""

    def __init__(
        self,
        channel_login: str,
        get_position_fn: Callable[[], dict[str, Any] | None],
        recording_dir: Path,
        stop_event: threading.Event,
        on_log: Callable[[str, str], None] | None = None,
    ) -> None:
        self.channel_login = channel_login.lower().lstrip("#")
        self.get_position_fn = get_position_fn
        self.recording_dir = recording_dir
        self.stop_event = stop_event
        self.on_log = on_log
        self._thread: threading.Thread | None = None
        self._write_lock = threading.Lock()
        self.msg_count = 0

    def start(self) -> None:
        """Inicia a captura em background."""
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._run_loop,
            name=f"twitch-chat-{self.channel_login}",
            daemon=True,
        )
        self._thread.start()

    def _log(self, text: str) -> None:
        if self.on_log:
            try:
                self.on_log("CHAT", text)
            except Exception:
                pass

    def _append_message(self, user: str, msg: str) -> None:
        pos = None
        try:
            pos = self.get_position_fn()
        except Exception:
            pos = None
        if not pos or not pos.get("arquivo"):
            return

        mkv_name = str(pos["arquivo"])
        sec = round(float(pos.get("segundo") or 0.0), 2)
        chat_file = self.recording_dir / f"{Path(mkv_name).stem}.chat.jsonl"
        entry = {
            "t": sec,
            "u": user,
            "m": msg,
            "ts": round(time.time(), 2),
        }
        line = json.dumps(entry, ensure_ascii=False) + "\n"
        with self._write_lock:
            try:
                with chat_file.open("a", encoding="utf-8") as fp:
                    fp.write(line)
                self.msg_count += 1
            except Exception:
                pass

    def _is_recording(self) -> bool:
        try:
            pos = self.get_position_fn()
        except Exception:
            return False
        return bool(pos and pos.get("arquivo"))

    def _run_loop(self) -> None:
        # Só conecta ao chat enquanto há um bloco sendo gravado: com o canal offline as mensagens
        # seriam descartadas e as reconexões só encheriam o log.
        failures = 0
        while not self.stop_event.is_set():
            if not self._is_recording():
                self.stop_event.wait(5.0)
                continue
            sock: ssl.SSLSocket | None = None
            try:
                sock = _connect_irc()
                sock.settimeout(5.0)

                nick = f"justinfan{random.randint(10000, 99999)}"
                sock.sendall(f"PASS SCHMOOPIIE\r\nNICK {nick}\r\nJOIN #{self.channel_login}\r\n".encode("utf-8"))
                self._log(f"Conectado ao chat da Twitch (#{self.channel_login}) em modo leitura.")
                failures = 0

                buf = ""
                idle_since: float | None = None
                while not self.stop_event.is_set():
                    if self._is_recording():
                        idle_since = None
                    elif idle_since is None:
                        idle_since = time.time()
                    elif time.time() - idle_since > 60:
                        self._log(f"Gravação parada; chat (#{self.channel_login}) desconectado até a live voltar.")
                        break
                    try:
                        data = sock.recv(4096)
                        if not data:
                            break
                        buf += data.decode("utf-8", errors="replace")
                        while "\r\n" in buf:
                            line, buf = buf.split("\r\n", 1)
                            if line.startswith("PING"):
                                pong_payload = line.split(":", 1)[1] if ":" in line else "tmi.twitch.tv"
                                sock.sendall(f"PONG :{pong_payload}\r\n".encode("utf-8"))
                                continue
                            m = _PRIVMSG_RE.match(line)
                            if m:
                                user = m.group("user").strip()
                                text = m.group("msg").strip()
                                if text:
                                    self._append_message(user, text)
                    except socket.timeout:
                        continue
            except Exception as exc:
                if not self.stop_event.is_set():
                    failures += 1
                    delay = min(120.0, 10.0 * (2 ** min(failures - 1, 4)))
                    # Registra a 1ª falha e depois só de tempos em tempos, para não repetir a cada tentativa.
                    if failures == 1 or failures % 5 == 0:
                        self._log(
                            f"Chat (#{self.channel_login}) indisponível ({exc}). "
                            f"Tentando de novo em {int(delay)}s (tentativa {failures})."
                        )
                    self.stop_event.wait(delay)
            finally:
                if sock is not None:
                    try:
                        sock.close()
                    except Exception:
                        pass


def detect_chat_language(messages: list[str], fallback_lang: str = "pt") -> str:
    """Identifica o idioma predominante das mensagens do chat ('pt', 'en', 'es')."""
    if not messages:
        return fallback_lang or "pt"

    sample = messages[:80]
    scores: Counter[str] = Counter()
    for msg in sample:
        tokens = re.findall(r"[a-zA-ZÀ-ÿ]+", msg.lower())
        if not tokens:
            continue
        for lang, vocab in _LANG_STOPWORDS.items():
            hits = sum(1 for tok in tokens if tok in vocab)
            if hits:
                scores[lang] += hits
        # Risada brasileira típica tem altíssimo sinal discriminante
        if re.search(r"\bkkk+\b", msg, re.IGNORECASE):
            scores["pt"] += 3
        if re.search(r"\bjajaja+\b", msg, re.IGNORECASE):
            scores["es"] += 3

    if not scores:
        return fallback_lang or "pt"

    best_lang, best_score = scores.most_common(1)[0]
    if best_score < 2 and fallback_lang in _LANG_STOPWORDS:
        return fallback_lang
    return best_lang


def analyze_chat_log(
    chat_path: Path,
    segment_seconds: int = 10,
    fallback_lang: str = "pt",
    force_lang: str | None = None,
) -> dict[str, Any]:
    """Analisa arquivo .chat.jsonl e retorna idioma detectado, chat_score e picos."""
    if not chat_path or not chat_path.exists():
        return {"chat_score": 0.0, "lang": fallback_lang, "total_msgs": 0, "peaks": []}

    records: list[dict[str, Any]] = []
    try:
        for line in chat_path.read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                records.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    except Exception:
        return {"chat_score": 0.0, "lang": fallback_lang, "total_msgs": 0, "peaks": []}

    if len(records) < 3:
        return {"chat_score": 0.0, "lang": fallback_lang, "total_msgs": len(records), "peaks": []}

    all_texts = [str(r.get("m") or "") for r in records if r.get("m")]
    if force_lang and force_lang in _REACTION_REGEX_BY_LANG:
        detected_lang = force_lang
    else:
        detected_lang = detect_chat_language(all_texts, fallback_lang=fallback_lang)
    reaction_re = _REACTION_REGEX_BY_LANG.get(detected_lang, _REACTION_REGEX_BY_LANG["pt"])

    windows: dict[int, list[dict[str, Any]]] = {}
    for rec in records:
        t = max(0.0, float(rec.get("t") or 0.0))
        bucket = int(t // segment_seconds) * segment_seconds
        windows.setdefault(bucket, []).append(rec)

    counts = [len(msgs) for msgs in windows.values()]
    avg_count = max(1.0, sum(counts) / max(1, len(counts)))

    peaks: list[dict[str, Any]] = []
    for bucket, msgs in sorted(windows.items()):
        count = len(msgs)
        reaction_hits = sum(1 for r in msgs if reaction_re.search(str(r.get("m") or "")))
        spike_ratio = count / avg_count
        reaction_ratio = reaction_hits / max(1, count)

        # Só considera pico relevante se tiver volume acima da média ou várias reações
        if count >= 2 and (spike_ratio >= 1.35 or reaction_hits >= 2):
            raw_score = min(100.0, 35.0 + (spike_ratio * 22.0) + (reaction_ratio * 35.0))
            sample_msgs = [str(r.get("m") or "").strip()[:60] for r in msgs[:3] if r.get("m")]
            peaks.append({
                "segundo": float(bucket + segment_seconds / 2.0),
                "score": round(raw_score, 1),
                "msg_count": count,
                "reaction_hits": reaction_hits,
                "lang": detected_lang,
                "descricao": " | ".join(sample_msgs),
            })

    best_chat_score = max((p["score"] for p in peaks), default=0.0)
    return {
        "chat_score": round(min(100.0, best_chat_score), 1),
        "lang": detected_lang,
        "total_msgs": len(records),
        "peaks": peaks,
    }
