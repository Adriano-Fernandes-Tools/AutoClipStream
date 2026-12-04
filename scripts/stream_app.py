"""Servidor local e API do Stream-clipping App (Edge --app mode).

Executa em http://127.0.0.1:8795 e oferece uma interface simples para:
- Cadastrar e gerenciar canais (Twitch / YouTube) em canais.json
- Iniciar/parar gravadores ao vivo em paralelo (ChannelRecorder)
- Disparar preparo de lotes (Whisper + grades visuais) em subprocesso (libera VRAM ao terminar)
- Finalizar lotes analisados gerando o XML do Premiere Pro
- Cortar clipes .mp4 opcionais, editar estado_live.md e acompanhar logs ao vivo

Uso:
    py -3.11 stream_app.py
    py -3.11 stream_app.py --port 8795
"""

from __future__ import annotations

import argparse
import atexit
import collections
import concurrent.futures
import ctypes
import errno
import importlib
import json
import logging
import multiprocessing
import os
import re
import runpy
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import traceback
import urllib.parse
import urllib.request
from datetime import datetime
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable

# Ensure script directory is available in module search path
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from config import (
    CANAIS_CONFIG_FILE,
    DATA_ROOT,
    DEFAULT_ANALYSIS_MODE,
    DEFAULT_AI_BACKEND,
    DEFAULT_AUTO_CLIP_SCORE,
    DEFAULT_DELETE_BLOCK_AFTER_CLIP,
    DEFAULT_QUALITY,
    DEFAULT_RECONNECT_SECONDS,
    DEFAULT_SEGMENT_MINUTES,
    DEFAULT_TRANSCRIPTION_MODE,
    IS_FROZEN,
    PRE_TRANSCRICOES_DIRNAME,
    channel_root_of,
    channel_subdir,
    pop_layout_migration_messages,
    resolve_channel_subpath,
    pre_transcription_paths,
    PROJECT_ROOT,
    SCRIPTS_DIR,
    SUBPROCESS_FLAGS,
    VIDEO_EXTENSIONS,
    build_script_command,
    close_existing_app_windows,
    detect_stream_category,
    get_live_status,
    TaskCancelled,
    check_cancelled,
    set_thread_cancel_event,
    BLOCK_ANALYSIS_FILENAME,
    block_analysis_path,
    block_clip_dirs_for_stem,
    block_clips_dir,
    channel_clips_roots,
    find_block_analysis,
    migrate_clip_layout,
    ensure_channel_structure,
    focus_existing_app_window,
    format_mmss,
    gerar_srt_trecho,
    get_canais_dir,
    list_channel_names,
    load_channels_config,
    load_manual_markers,
    open_folder_foreground,
    sanitize_channel_name,
    save_manual_markers,
)
from gravar_lives import ChannelRecorder
from tray_manager import TrayManager
from version import APP_NAME, APP_VERSION

WORKER_MODULES = frozenset(
    {
        "preparar_lote",
        "finalizar_lote",
        "cortar_marcadores",
        "editar_vertical",
        "auto_clip",
        "gravar_lives",
    }
)
ALLOWED_SUBPROCESS_MODULES = frozenset({"streamlink", "yt_dlp"})

HOST = "127.0.0.1"
PORT = 8795
UI_FILE = SCRIPTS_DIR / "app_ui.html"

LOGS_LOCK = threading.Lock()
LOG_SEQ = 0
LOG_EPOCH = 1  # muda quando os logs são limpos (a interface pede tudo de novo)
LOGS_GLOBAL: collections.deque[dict[str, Any]] = collections.deque(maxlen=250)
LOGS_BY_CHANNEL: dict[str, collections.deque[dict[str, Any]]] = {}


def append_log(source: str, text: str, *, channel: str = "") -> None:
    """Adiciona uma linha ao buffer de logs em memória.

    Se channel for informado, adiciona ao buffer específico do canal.
    Caso contrário, registra no buffer global/sistema (que é exibido em todos os canais).
    """
    global LOG_SEQ
    ts = datetime.now().strftime("%H:%M:%S")
    with LOGS_LOCK:
        LOG_SEQ += 1
        item = {
            "id": LOG_SEQ,
            "ts": ts,
            "source": str(source),
            "text": str(text),
            "channel": str(channel or ""),
        }
        if channel:
            buf = LOGS_BY_CHANNEL.setdefault(channel, collections.deque(maxlen=250))
            buf.append(item)
        else:
            LOGS_GLOBAL.append(item)


class _AppLogHandler(logging.Handler):
    """Redireciona logs do módulo logging para o buffer de logs do servidor."""

    def emit(self, record: logging.LogRecord) -> None:
        source = record.name.split(".")[-1].upper()
        ch = getattr(record, "channel", "")
        append_log(source, self.format(record), channel=ch)


_app_log_handler = _AppLogHandler()
_app_log_handler.setFormatter(logging.Formatter("%(message)s"))
logging.getLogger("cortar_marcadores").addHandler(_app_log_handler)
logging.getLogger("cortar_marcadores").setLevel(logging.WARNING)


def get_logs_payload(channels: list[str], limit: int = 150, after: int = 0, epoch: int = -1) -> dict[str, Any]:
    """Retorna os logs globais e os logs individuais de cada canal ativo.

    Com `after` (último id que a interface já tem) e o mesmo `epoch`, manda só as
    linhas novas (`incremental`), em vez de repetir até 150 linhas por canal a cada 2 s.
    """
    with LOGS_LOCK:
        incremental = after > 0 and epoch == LOG_EPOCH and after <= LOG_SEQ

        def _pick(buf: Any) -> list[dict[str, Any]]:
            items = list(buf)
            if incremental:
                items = [it for it in items if it["id"] > after]
            return items[-limit:]

        g_logs = _pick(LOGS_GLOBAL)
        ch_logs = {ch: _pick(LOGS_BY_CHANNEL.get(ch, ())) for ch in channels}
        return {
            "global": g_logs,
            "channels": ch_logs,
            "incremental": incremental,
            "epoch": LOG_EPOCH,
            "last_id": LOG_SEQ,
        }


def clear_logs(channel: str = "") -> None:
    global LOG_EPOCH
    with LOGS_LOCK:
        LOG_EPOCH += 1  # a interface volta a pedir a lista completa
        if channel and channel in LOGS_BY_CHANNEL:
            LOGS_BY_CHANNEL[channel].clear()
        elif not channel or channel == "global":
            LOGS_GLOBAL.clear()
            for ch in LOGS_BY_CHANNEL:
                LOGS_BY_CHANNEL[ch].clear()


def _detect_platform(url: str) -> str:
    low = (url or "").lower()
    if "twitch.tv" in low:
        return "twitch"
    if "youtube.com" in low or "youtu.be" in low:
        return "youtube"
    return "outro"


def _save_channels_config(cfg: dict[str, Any]) -> None:
    # Escrita atômica: os watchers leem o canais.json a cada poucos segundos e,
    # com write_text direto, pegavam o arquivo vazio ("Expecting value").
    tmp = CANAIS_CONFIG_FILE.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(cfg, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    for attempt in range(10):
        try:
            os.replace(str(tmp), str(CANAIS_CONFIG_FILE))
            return
        except PermissionError:
            if attempt == 9:
                raise
            time.sleep(0.05)


def _count_videos(folder: Path, recursive: bool = False) -> int:
    if not folder.exists():
        return 0
    iterator = folder.rglob("*") if recursive else folder.iterdir()
    return sum(
        1 for p in iterator if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
    )


def _count_dirs(folder: Path) -> int:
    if not folder.exists():
        return 0
    return sum(1 for p in folder.iterdir() if p.is_dir() and not p.name.startswith("."))


class RecorderManager:
    """Gerencia threads ativas de ChannelRecorder por canal."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._active: dict[str, dict[str, Any]] = {}
        self._errors: dict[str, str] = {}

    def set_error(self, channel: str, message: str) -> None:
        safe = sanitize_channel_name(channel)
        with self._lock:
            if message:
                self._errors[safe] = str(message)
            else:
                self._errors.pop(safe, None)

    def clear_error(self, channel: str) -> None:
        safe = sanitize_channel_name(channel)
        with self._lock:
            self._errors.pop(safe, None)

    def get_error(self, channel: str) -> str:
        safe = sanitize_channel_name(channel)
        with self._lock:
            return self._errors.get(safe, "")

    def _prune_locked(self) -> None:
        mortos = [name for name, info in self._active.items() if not info["thread"].is_alive()]
        for name in mortos:
            del self._active[name]

    def is_recording(self, channel_name: str) -> tuple[bool, str]:
        with self._lock:
            self._prune_locked()
            info = self._active.get(channel_name)
            if info:
                return True, str(info["started_at"])
            return False, ""

    def active_count(self) -> int:
        with self._lock:
            self._prune_locked()
            return len(self._active)

    def get_current_position(self, channel_name: str) -> dict[str, Any] | None:
        safe = sanitize_channel_name(channel_name)
        with self._lock:
            self._prune_locked()
            info = self._active.get(safe)
            rec = info.get("recorder") if info else None
        if rec is None:
            return None
        return rec.get_current_position()

    def block_remaining(self, channel_name: str) -> float | None:
        """Segundos que faltam para o bloco em gravação fechar (None se não está gravando)."""
        safe = sanitize_channel_name(channel_name)
        with self._lock:
            info = self._active.get(safe)
            rec = info.get("recorder") if info else None
        if rec is None:
            return None
        pos = rec.get_current_position()
        if pos is None:
            return None
        return float(rec.segment_seconds) - float(pos["segundo"])

    @staticmethod
    def _on_recorder_log(source: str, text: str, channel: str) -> None:
        append_log(source, text, channel=channel)
        if text.startswith("Bloco fechado"):
            # O bloco só chega na fila depois de fechado: processa já, sem esperar o próximo
            # ciclo. O 2º aviso cobre a folga de ~4 s da idade do arquivo nos watchers.
            for delay in (0.0, 4.5):
                for watcher in (AUTO_CLIP, AUTO_TRANSCRIBE):
                    t = threading.Timer(delay, watcher.wake)
                    t.daemon = True
                    t.start()

    def start_channel(self, entry: dict[str, Any], padroes: dict[str, Any]) -> tuple[bool, str]:
        name = sanitize_channel_name(str(entry.get("nome") or ""))
        url = str(entry.get("url") or "").strip()
        if not url or "EXEMPLO" in url.upper():
            return False, f"Canal '{name}' está com URL vazia ou de exemplo."

        cookies_val = entry.get("cookies")
        if not cookies_val and _detect_platform(url) == "youtube":
            cookies_val = padroes.get("cookies_youtube")

        with self._lock:
            self._prune_locked()
            if name in self._active:
                return False, f"Canal '{name}' já está gravando."
            self._errors.pop(name, None)

            stop_event = threading.Event()
            rec = ChannelRecorder(
                name=name,
                url=url,
                segment_minutes=int(
                    entry.get("duracao_bloco_minutos")
                    or padroes.get("duracao_bloco_minutos", DEFAULT_SEGMENT_MINUTES)
                ),
                quality=str(
                    entry.get("qualidade")
                    or padroes.get("qualidade", DEFAULT_QUALITY)
                ),
                engine=str(entry.get("motor") or "auto"),
                reconnect_seconds=int(
                    entry.get("intervalo_reconexao_segundos")
                    or padroes.get("intervalo_reconexao_segundos", DEFAULT_RECONNECT_SECONDS)
                ),
                cookies_file=str(cookies_val).strip() if cookies_val else None,
                stop_event=stop_event,
                on_log=lambda s, t: self._on_recorder_log(s, t, name),
                on_error=self.set_error,
            )
            t = threading.Thread(target=rec.run_forever, name=f"rec-{name}", daemon=True)
            self._active[name] = {
                "thread": t,
                "stop_event": stop_event,
                "recorder": rec,
                "started_at": datetime.now().strftime("%H:%M:%S"),
                "url": url,
            }
            t.start()

        append_log(name, f"Gravador iniciado via App ({url}).", channel=name)
        return True, f"Gravação iniciada para '{name}'."

    def start_all_active(self) -> tuple[int, list[str]]:
        cfg = load_channels_config()
        padroes = cfg.get("padroes", {})
        started = 0
        messages: list[str] = []
        for entry in cfg.get("canais", []):
            if not isinstance(entry, dict) or not entry.get("ativo", False):
                continue
            ok, msg = self.start_channel(entry, padroes)
            if ok:
                started += 1
            messages.append(msg)
        return started, messages

    def stop_channel(self, channel_name: str, wait_timeout: float = 12.0) -> bool:
        safe = sanitize_channel_name(channel_name)
        with self._lock:
            self._prune_locked()
            info = self._active.get(safe)
            if not info:
                return False
            info["stop_event"].set()
            thread: threading.Thread = info["thread"]

        thread.join(timeout=wait_timeout)
        with self._lock:
            self._prune_locked()
        append_log(safe, "Solicitada parada do gravador pelo App.", channel=safe)
        return True

    def stop_all(self, wait_timeout: float = 12.0) -> int:
        with self._lock:
            self._prune_locked()
            items = list(self._active.items())
            for _name, info in items:
                info["stop_event"].set()

        for _name, info in items:
            info["thread"].join(timeout=wait_timeout)

        with self._lock:
            self._prune_locked()
        if items:
            append_log("APP", f"{len(items)} gravador(es) encerrado(s) com segurança.")
        return len(items)


class JobManager:
    """Executa preparar_lote, finalizar_lote e cortar_marcadores em subprocesso único."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current_proc: subprocess.Popen[str] | None = None
        self._whisper_cancel: threading.Event | None = None
        self._state: dict[str, Any] = {
            "running": False,
            "kind": "",
            "channel": "",
            "started_at": "",
            "last_message": "",
            "last_error": "",
            "last_exit_code": None,
        }

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def cancel_job(self) -> tuple[bool, str]:
        """Cancela a tarefa em execução de forma forçada e limpa a árvore de processos."""
        with self._lock:
            whisper_ev = self._whisper_cancel
            if self._state["running"] and whisper_ev is not None:
                kind = self._state["kind"]
                channel = self._state["channel"]
            else:
                whisper_ev = None
        if whisper_ev is not None:
            append_log(kind.upper(), "Cancelamento de tarefa solicitado pelo usuário...", channel=channel)
            whisper_ev.set()
            return True, "Tarefa cancelada com sucesso."
        with self._lock:
            if not self._state["running"] or self._current_proc is None:
                return False, "Nenhuma tarefa em execução para cancelar."
            proc = self._current_proc
            kind = self._state["kind"]
            channel = self._state["channel"]

        append_log(kind.upper(), "Cancelamento de tarefa solicitado pelo usuário...", channel=channel)
        try:
            # No Windows, encerra toda a árvore do processo filho
            if os.name == "nt":
                subprocess.run(
                    ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                    capture_output=True,
                    creationflags=SUBPROCESS_FLAGS,
                )
            else:
                proc.terminate()
                time.sleep(0.5)
                if proc.poll() is None:
                    proc.kill()
        except Exception as exc:
            append_log(kind.upper(), f"Erro ao cancelar processo: {exc}", channel=channel)
            return False, f"Falha ao cancelar: {exc}"

        return True, "Tarefa cancelada com sucesso."

    def start_job(
        self,
        kind: str,
        channel: str,
        script_name: str,
        script_args: list[str],
    ) -> tuple[bool, str]:
        stem = script_name[:-3] if script_name.endswith(".py") else script_name
        script_path = SCRIPTS_DIR / script_name
        if IS_FROZEN:
            if stem not in WORKER_MODULES:
                return False, f"Worker desconhecido: {stem}"
        elif not script_path.exists():
            return False, f"Script não encontrado: {script_path}"

        with self._lock:
            if self._state["running"]:
                return (
                    False,
                    f"Já existe uma tarefa em andamento ({self._state['kind']} - {self._state['channel']}). Aguarde concluir.",
                )
            self._state = {
                "running": True,
                "kind": kind,
                "channel": channel,
                "started_at": datetime.now().strftime("%H:%M:%S"),
                "last_message": f"Iniciando {script_name}...",
                "last_error": "",
                "last_exit_code": None,
            }

        if stem == "preparar_lote" and "--pre-transcrever" in script_args:
            # Transcrição: usa o Whisper residente (modelo já carregado) em vez de abrir outro processo.
            videos = _resolve_pre_transcribe_targets(script_args)
            with self._lock:
                self._whisper_cancel = threading.Event()
            threading.Thread(
                target=self._run_whisper_job, args=(kind, channel, videos), name=f"job-{kind}", daemon=True
            ).start()
            return True, f"Tarefa '{kind}' iniciada."

        cmd = build_script_command(script_name, *script_args)
        if stem == "preparar_lote" and "--sem-whisper" not in script_args:
            # Timeline IA: blocos ainda sem transcrição são transcritos antes pelo Whisper
            # residente; o preparar_lote só reaproveita (não abre um segundo Whisper).
            with self._lock:
                self._whisper_cancel = threading.Event()
            threading.Thread(
                target=self._run_lote_job, args=(kind, channel, cmd, script_args), name=f"job-{kind}", daemon=True
            ).start()
            return True, f"Tarefa '{kind}' iniciada."
        t = threading.Thread(
            target=self._run_worker,
            args=(kind, channel, cmd),
            name=f"job-{kind}",
            daemon=True,
        )
        t.start()
        return True, f"Tarefa '{kind}' iniciada."

    def _run_lote_job(self, kind: str, channel: str, cmd: list[str], script_args: list[str]) -> None:
        ch_tag = channel if channel and channel != "todos" else ""
        cancel_ev = self._whisper_cancel
        try:
            faltando = _lote_videos_sem_transcricao(script_args)
            if faltando:
                append_log(kind.upper(), f"Transcrevendo {len(faltando)} gravação(ões) antes de montar a timeline...", channel=ch_tag)
                WHISPER.transcribe(
                    faltando,
                    log_tag=kind.upper(),
                    channel=ch_tag,
                    cancel_ev=cancel_ev,
                    on_line=lambda line: self._set_last_message(line),
                )
        except Exception as exc:
            append_log(kind.upper(), f"Aviso ao transcrever antes da timeline: {exc}", channel=ch_tag)
        with self._lock:
            self._whisper_cancel = None
        if cancel_ev is not None and cancel_ev.is_set():
            with self._lock:
                self._state["running"] = False
                self._state["last_exit_code"] = 1
                self._state["last_error"] = "Cancelado pelo usuário."
            append_log(kind.upper(), "Finalizado (código 1) - Cancelado pelo usuário.", channel=ch_tag)
            return
        self._run_worker(kind, channel, cmd)

    def _set_last_message(self, line: str) -> None:
        with self._lock:
            self._state["last_message"] = line

    def _run_whisper_job(self, kind: str, channel: str, videos: list[Path]) -> None:
        ch_tag = channel if channel and channel != "todos" else ""
        cancel_ev = self._whisper_cancel
        error_msg = ""
        exit_code = 0

        def _on_line(line: str) -> None:
            with self._lock:
                self._state["last_message"] = line

        try:
            if not videos:
                append_log(kind.upper(), "Nenhum vídeo para transcrever.", channel=ch_tag)
            else:
                append_log(kind.upper(), f"Transcrevendo {len(videos)} gravação(ões) com o Whisper...", channel=ch_tag)
                if len(videos) == 1 and ch_tag and _channel_cuts_automatic(ch_tag):
                    # o corte automático vem logo depois: adianta as cenas enquanto o Whisper roda
                    _prefetch_scenes_during_whisper(videos[0], cancel_ev)
                ok = WHISPER.transcribe(videos, log_tag=kind.upper(), channel=ch_tag, cancel_ev=cancel_ev, on_line=_on_line)
                if not ok:
                    exit_code = 1
                    error_msg = "Cancelado pelo usuário." if (cancel_ev and cancel_ev.is_set()) else "A transcrição falhou."
        except Exception as exc:
            exit_code = 1
            error_msg = str(exc)
        finally:
            with self._lock:
                self._whisper_cancel = None
                self._state["running"] = False
                self._state["last_exit_code"] = exit_code
                self._state["last_error"] = error_msg
                if not error_msg:
                    self._state["last_message"] = "Concluído."
            append_log(
                kind.upper(),
                f"Finalizado (código {exit_code})" + (f" - {error_msg}" if error_msg else ""),
                channel=ch_tag,
            )

    def _run_worker(self, kind: str, channel: str, cmd: list[str]) -> None:
        ch_tag = channel if channel and channel != "todos" else ""
        append_log(kind.upper(), f"Executando: {' '.join(cmd)}", channel=ch_tag)
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"

        exit_code = -1
        last_line = ""
        error_msg = ""

        try:
            proc = subprocess.Popen(
                cmd,
                cwd=str(DATA_ROOT),
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                env=env,
                creationflags=SUBPROCESS_FLAGS,
            )
            with self._lock:
                self._current_proc = proc

            if proc.stdout is not None:
                for raw in proc.stdout:
                    line = raw.rstrip("\r\n")
                    if line.strip():
                        last_line = line.strip()
                        append_log(kind.upper(), last_line, channel=ch_tag)
                        with self._lock:
                            self._state["last_message"] = last_line
            exit_code = proc.wait()
            if exit_code != 0:
                error_msg = f"Processo encerrou com código {exit_code}."
        except Exception as exc:
            error_msg = str(exc)
            append_log(kind.upper(), f"ERRO: {error_msg}", channel=ch_tag)
        finally:
            with self._lock:
                self._current_proc = None
                self._state["running"] = False
                self._state["last_exit_code"] = exit_code
                self._state["last_error"] = error_msg
                if not error_msg and not self._state["last_message"]:
                    self._state["last_message"] = "Concluído."
            append_log(
                kind.upper(),
                f"Finalizado (código {exit_code})" + (f" - {error_msg}" if error_msg else ""),
                channel=ch_tag,
            )


class WhisperWorker:
    """Whisper residente: um processo `preparar_lote --servidor-whisper` que mantém o modelo
    carregado entre um bloco e outro (antes cada bloco abria um processo e recarregava tudo,
    ~20 s a mais por transcrição). É encerrado depois de um tempo sem uso, liberando RAM/VRAM.
    """

    def __init__(self) -> None:
        self._job_lock = threading.Lock()  # um pedido por vez
        self._proc: subprocess.Popen[str] | None = None
        self._last_use = 0.0
        self._busy = False
        self._warm = False  # modelo já carregado no processo atual
        self._idle_thread: threading.Thread | None = None

    def is_loaded(self) -> bool:
        return self._proc is not None and self._proc.poll() is None

    def _ensure_proc(self) -> subprocess.Popen[str]:
        if self.is_loaded():
            assert self._proc is not None
            return self._proc
        self._warm = False
        env = os.environ.copy()
        env["PYTHONUTF8"] = "1"
        env["PYTHONIOENCODING"] = "utf-8"
        self._proc = subprocess.Popen(
            build_script_command("preparar_lote.py", "--servidor-whisper"),
            cwd=str(DATA_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            creationflags=SUBPROCESS_FLAGS,
        )
        if self._idle_thread is None or not self._idle_thread.is_alive():
            self._idle_thread = threading.Thread(target=self._idle_loop, name="whisper-idle-unload", daemon=True)
            self._idle_thread.start()
        return self._proc

    def transcribe(
        self,
        videos: list[Path],
        *,
        log_tag: str = "WHISPER",
        channel: str = "",
        cancel_ev: threading.Event | None = None,
        on_line: Callable[[str], None] | None = None,
    ) -> bool:
        """Transcreve os vídeos (bloqueia até terminar). False se falhou ou foi cancelado."""
        with self._job_lock:
            self._busy = True
            self._last_use = time.time()
            done = threading.Event()
            try:
                proc = self._ensure_proc()
                if cancel_ev is not None:
                    def _watch() -> None:
                        while not done.is_set():
                            if cancel_ev.wait(0.5):
                                self.stop()  # o Whisper pode passar minutos sem imprimir nada
                                return
                    threading.Thread(target=_watch, daemon=True, name="whisper-cancel-watch").start()
                padroes = load_channels_config().get("padroes", {})
                req = {
                    "videos": [str(v) for v in videos],
                    "modelo": str(padroes.get("whisper_model") or "auto"),
                    "idioma": None,
                }
                return self._request(proc, req, log_tag, channel, on_line)
            except Exception as exc:
                append_log(log_tag, f"Aviso no Whisper: {exc}", channel=channel)
                self.stop()
                return False
            finally:
                done.set()
                self._busy = False
                self._last_use = time.time()

    def _request(
        self,
        proc: subprocess.Popen[str],
        req: dict[str, Any],
        log_tag: str,
        channel: str,
        on_line: Callable[[str], None] | None = None,
    ) -> bool:
        """Envia um pedido ao servidor e repassa a saída ao log até o marcador de fim."""
        assert proc.stdin is not None and proc.stdout is not None
        proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()
        for raw in proc.stdout:
            line = raw.rstrip("\r\n")
            if line.startswith("__WHISPER_FIM__"):
                try:
                    ok = bool(json.loads(line.split(" ", 1)[1]).get("ok"))
                except Exception:
                    ok = True
                if ok:
                    self._warm = True
                return ok
            if line.strip():
                append_log(log_tag, line.strip(), channel=channel)
                if on_line:
                    on_line(line.strip())
        # stdout fechou sem o marcador: processo morreu ou foi cancelado
        self._proc = None
        return False

    def is_warm(self) -> bool:
        """Processo vivo e com o modelo já carregado."""
        return self.is_loaded() and self._warm

    def preload(self, channel: str = "") -> None:
        """Carrega o modelo antes do bloco fechar (sem transcrever). Não espera se estiver ocupado."""
        if self.is_warm() or not self._job_lock.acquire(blocking=False):
            return
        try:
            self._busy = True
            self._last_use = time.time()
            proc = self._ensure_proc()
            append_log("WHISPER", "Bloco perto de fechar: carregando o Whisper com antecedência...", channel=channel)
            modelo = str(load_channels_config().get("padroes", {}).get("whisper_model") or "auto")
            self._request(proc, {"preload": True, "modelo": modelo}, "WHISPER", channel)
        except Exception as exc:
            append_log("WHISPER", f"Aviso ao pré-carregar o Whisper: {exc}", channel=channel)
            self.stop()
        finally:
            self._busy = False
            self._last_use = time.time()
            self._job_lock.release()

    def stop(self) -> None:
        proc = self._proc
        self._proc = None
        self._warm = False
        if proc is None or proc.poll() is not None:
            return
        try:
            if os.name == "nt":
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True, creationflags=SUBPROCESS_FLAGS)
            else:
                proc.kill()
        except Exception:
            pass

    def _idle_loop(self) -> None:
        while True:
            time.sleep(20)
            if not self.is_loaded():
                return
            minutes = _idle_unload_minutes()
            if minutes <= 0 or self._busy:
                continue
            if _keep_models_loaded()["whisper"]:
                self._last_use = time.time()  # a contagem recomeça quando a gravação parar
                continue
            if time.time() - self._last_use >= minutes * 60:
                self.stop()
                append_log("WHISPER", f"Whisper descarregado após {minutes} min sem uso (memória liberada). Ele carrega de novo na próxima transcrição.")
                return


def _resolve_pre_transcribe_targets(args: list[str]) -> list[Path]:
    """Vídeos de uma linha `preparar_lote ... --pre-transcrever [arquivos]` (sem arquivos = fila do canal)."""
    idx = args.index("--pre-transcrever")
    files = [Path(a) for a in args[idx + 1:] if not a.startswith("--")]
    if files:
        return files
    canal = args[args.index("--canal") + 1] if "--canal" in args else ""
    canais = [sanitize_channel_name(canal)] if canal else list_channel_names()
    out: list[Path] = []
    for ch in canais:
        fila = ensure_channel_structure(ch)["02_para_processar"]
        if fila.exists():
            out += [v for v in sorted(fila.iterdir()) if v.is_file() and v.suffix.lower() in VIDEO_EXTENSIONS]
    return out


def _lote_videos_sem_transcricao(args: list[str]) -> list[Path]:
    """Vídeos que um `preparar_lote` (Timeline IA) vai pegar e que ainda não têm transcrição."""
    if "--canal" in args:
        canais = [sanitize_channel_name(args[args.index("--canal") + 1])]
    else:
        canais = list_channel_names()
    alvo: set[str] | None = None
    if "--arquivos" in args:
        alvo = set()
        for a in args[args.index("--arquivos") + 1:]:
            if a.startswith("--"):
                break
            alvo.add(Path(a).name)
    agora = time.time()
    out: list[Path] = []
    for ch in canais:
        paths = ensure_channel_structure(ch)
        fila = paths["02_para_processar"]
        if not fila.exists():
            continue
        for v in sorted(fila.iterdir()):
            if not v.is_file() or v.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            if alvo is not None and v.name not in alvo:
                continue
            try:
                if agora - v.stat().st_mtime < 3.0:  # ainda gravando
                    continue
            except OSError:
                continue
            pre_json, pre_srt = pre_transcription_paths(paths["root"], v.stem)
            if not pre_json.exists() and not pre_srt.exists():
                out.append(v)
    return out


def _idle_unload_minutes() -> int:
    try:
        return max(0, int(load_channels_config().get("padroes", {}).get("ia_descarregar_minutos", 10)))
    except Exception:
        return 10


def _keep_models_loaded() -> dict[str, bool]:
    """Mantém Whisper/IA carregados enquanto algum canal está gravando e vai precisar deles.

    Com blocos de 10 min e descarregamento após 10 min, o modelo sairia da memória bem
    na hora em que o próximo bloco fecha. Por isso a contagem de ociosidade só vale
    quando nenhum canal gravando usa aquilo de forma automática.
    """
    need = {"whisper": False, "ai": False}
    for _name, ch_need in _recording_model_needs():
        need["whisper"] = need["whisper"] or ch_need["whisper"]
        need["ai"] = need["ai"] or ch_need["ai"]
    return need


def _recording_model_needs() -> list[tuple[str, dict[str, bool]]]:
    """(canal, {'whisper','ai'}) de cada canal gravando, conforme o processamento automático dele."""
    out: list[tuple[str, dict[str, bool]]] = []
    try:
        cfg = load_channels_config()
        padroes = cfg.get("padroes", {})
        for c in cfg.get("canais", []):
            if not isinstance(c, dict):
                continue
            name = sanitize_channel_name(str(c.get("nome") or ""))
            if not name or not RECORDER_MGR.is_recording(name)[0]:
                continue
            g = lambda k, d="manual": str(c.get(k) or padroes.get(k) or d).lower()  # noqa: E731
            auto_cut = g("modo_corte", g("modo_analise")) == "automatico"
            auto_tl = g("modo_lote") == "automatico"
            out.append((name, {
                "whisper": g("modo_transcricao") != "desativado"
                and (g("modo_transcricao") == "automatico" or auto_cut or auto_tl),
                "ai": g("ai_backend", "desabilitado") == "llamacpp" and (auto_cut or auto_tl),
            }))
    except Exception:
        pass
    return out


# Quanto antes do bloco fechar o Whisper e a IA começam a carregar (o 1º bloco da live
# pagava ~15-20 s de carregamento; dos seguintes em diante eles já ficam carregados).
PRELOAD_BEFORE_BLOCK_END_S = 75.0


def _model_preload_loop(stop_ev: threading.Event) -> None:
    """Sobe Whisper/IA ~1 min antes do bloco fechar, para a análise começar sem esperar."""
    while not stop_ev.wait(10.0):
        try:
            for name, need in _recording_model_needs():
                if not (need["whisper"] or need["ai"]):
                    continue
                restante = RECORDER_MGR.block_remaining(name)
                if restante is None or restante > PRELOAD_BEFORE_BLOCK_END_S:
                    continue
                if need["whisper"] and not WHISPER.is_warm():
                    threading.Thread(target=WHISPER.preload, args=(name,), daemon=True, name="whisper-preload").start()
                if need["ai"]:
                    threading.Thread(target=_preload_llama, args=(name,), daemon=True, name="llama-preload").start()
        except Exception:
            pass


CLIPS_SIMULTANEOS_NVENC = 2


def _extract_clips(
    src: Path,
    jobs: list[tuple[Path, float, float]],
    channel: str,
    on_done: Callable[[Path, float, float], None],
    cancel_ev: threading.Event | None = None,
) -> None:
    """Corta os clipes `jobs` = [(arquivo, início, duração)], chamando on_done na ordem.

    O 1º sai sozinho (descobre se o NVENC funciona). Com NVENC os demais saem 2 por vez:
    GPUs com mais de um codificador NVENC aceleram e com um só não perde tempo. Na CPU
    (libx264) continua 1 por vez, para não pesar no PC durante a gravação.
    """
    from concurrent.futures import ThreadPoolExecutor

    from config import _CANCEL_LOCAL
    from cortar_marcadores import _cortar_trecho, nvenc_funcionando

    ev = cancel_ev or getattr(_CANCEL_LOCAL, "event", None)

    def _one(job: tuple[Path, float, float]) -> tuple[Path, float, float]:
        set_thread_cancel_event(ev)
        if ev is not None and ev.is_set():
            raise TaskCancelled()
        _cortar_trecho(src, job[0], job[1], job[2], modo_copia=False, encoder="auto", channel=channel)
        return job

    if not jobs:
        return
    on_done(*_one(jobs[0]))
    resto = jobs[1:]
    if not resto:
        return
    workers = CLIPS_SIMULTANEOS_NVENC if nvenc_funcionando() else 1
    with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="clip") as ex:
        for job in ex.map(_one, resto):  # resultados na ordem dos clipes
            on_done(*job)


_LLAMA_PRELOADING = threading.Lock()
_PRELOAD_STOP = threading.Event()


def _preload_llama(channel: str) -> None:
    if not _LLAMA_PRELOADING.acquire(blocking=False):
        return
    try:
        from llama_manager import ensure_llama_server_running, is_llama_server_healthy

        if is_llama_server_healthy(timeout=1.0):
            return
        append_log("LLAMA", "Bloco perto de fechar: carregando a IA local com antecedência...", channel=channel)
        ensure_llama_server_running(on_progress=lambda m: append_log("LLAMA", m, channel=channel))
    except Exception:
        pass  # sem log aqui (repetiria a cada 10 s); a análise do bloco avisa se a IA não subir
    finally:
        _LLAMA_PRELOADING.release()


RECORDER_MGR = RecorderManager()
JOB_MGR = JobManager()
WHISPER = WhisperWorker()
SERVER_REF: dict[str, Any] = {"server": None}
ANALYZE_CANCEL_EVENTS: dict[str, threading.Event] = {}
# Blocos sendo transcritos fora do JOB_MGR (auto-clip / Gerar cortes): o watcher de
# transcrição automática não dispara outro Whisper enquanto houver algum aqui.
_TRANSCRIBING: set[str] = set()
_TRANSCRIBING_LOCK = threading.Lock()
_CLIP_THUMB_SEM = threading.BoundedSemaphore(3)


def _is_transcribing_sync() -> bool:
    with _TRANSCRIBING_LOCK:
        return bool(_TRANSCRIBING)


def _list_untranscribed_queue_files(cfg: dict[str, Any] | None = None) -> list[Path]:
    """Lista blocos fechados em canais/*/02_para_processar/ sem pré-transcrição, respeitando config de cada canal."""
    canais_base = get_canais_dir()
    if not canais_base.exists():
        return []
    if cfg is None:
        cfg = load_channels_config()
    padroes = cfg.get("padroes", {})
    canais_dict = {
        sanitize_channel_name(str(c.get("nome", ""))): c
        for c in cfg.get("canais", [])
        if isinstance(c, dict)
    }
    agora = time.time()
    pendentes: list[Path] = []
    for channel_dir in sorted(canais_base.iterdir()):
        if not channel_dir.is_dir() or channel_dir.name.startswith("."):
            continue
        c_entry = canais_dict.get(channel_dir.name, {})
        modo_tr = str(
            c_entry.get("modo_transcricao")
            or padroes.get("modo_transcricao", DEFAULT_TRANSCRIPTION_MODE)
        ).lower()
        if modo_tr != "automatico":
            continue
        dir_fila = channel_subdir(channel_dir, "02_para_processar")
        if not dir_fila.exists():
            continue
        pre_dir = channel_subdir(dir_fila.parent, "transcricoes")
        for p in sorted(dir_fila.iterdir()):
            if not p.is_file() or p.suffix.lower() not in VIDEO_EXTENSIONS:
                continue
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if (agora - mtime) < 4.0:
                continue
            if (pre_dir / f"{p.stem}.json").exists():
                continue
            pendentes.append(p)
    return pendentes


class AutoTranscribeWatcher:
    """Monitora 02_para_processar/ e pré-transcreve blocos quando modo_transcricao == 'automatico'."""

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._failed_attempts: dict[str, int] = {}
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._loop, name="auto-transcribe-watcher", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def wake(self) -> None:
        self._wake_event.set()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                cfg = load_channels_config()
                if not JOB_MGR.snapshot()["running"] and not _is_transcribing_sync():
                    candidatos = _list_untranscribed_queue_files(cfg)
                    por_canal: dict[str, list[Path]] = {}
                    for arquivo in candidatos:
                        if self._failed_attempts.get(str(arquivo), 0) < 2:
                            por_canal.setdefault(arquivo.parent.parent.name, []).append(arquivo)
                    for channel, arquivos in por_canal.items():
                        if self._stop_event.is_set():
                            break
                        ok, _msg = JOB_MGR.start_job(
                            "auto-whisper",
                            channel,
                            "preparar_lote.py",
                            ["--pre-transcrever", *[str(p) for p in arquivos]],
                        )
                        if not ok:
                            break
                        while (
                            not self._stop_event.is_set()
                            and JOB_MGR.snapshot()["running"]
                        ):
                            self._stop_event.wait(1.0)
                        snap = JOB_MGR.snapshot()
                        if snap.get("last_exit_code", 0) != 0:
                            for p in arquivos:
                                pre_json = channel_subdir(p.parent.parent, "transcricoes") / f"{p.stem}.json"
                                if not pre_json.exists():
                                    key = str(p)
                                    self._failed_attempts[key] = (
                                        self._failed_attempts.get(key, 0) + 1
                                    )
            except Exception as exc:
                append_log("AUTO-WHISPER", f"Erro no watcher: {exc}")

            self._wake_event.wait(5.0)
            self._wake_event.clear()


AUTO_TRANSCRIBE = AutoTranscribeWatcher()


def _resolve_transcript_json(mkv_path: Path, pre_dir: Path) -> Path | None:
    """Finds the transcript JSON for a video block, checking multiple locations.

    Search order:
      1. _pre_transcricoes/<stem>.json  (auto-transcribed before batch)
      2. 03_em_processamento/<lote>/transcricoes/<stem>.json  (moved to batch)
      3. 04_para_edicao/<lote>/transcricoes/<stem>.json       (batch finalised)
    """
    # 1. pre-transcription cache (most common for auto-clip mode)
    candidate = pre_dir / f"{mkv_path.stem}.json"
    if candidate.exists():
        return candidate

    channel_dir = channel_root_of(mkv_path) or mkv_path.parent.parent  # canais/<canal>/
    # 1b. _sistema/transcricoes do canal (onde o Whisper grava, mesmo para vídeo dentro de lote)
    sys_json = channel_subdir(channel_dir, "transcricoes") / f"{mkv_path.stem}.json"
    if sys_json.exists():
        return sys_json

    # 2 & 3. scan processing and editing batch folders
    for batch_root in ("03_em_processamento", "04_para_edicao"):
        batch_base = channel_subdir(channel_dir, batch_root)
        if not batch_base.exists():
            continue
        for lote_dir in sorted(batch_base.iterdir(), reverse=True):
            if not lote_dir.is_dir():
                continue
            tr = lote_dir / "transcricoes" / f"{mkv_path.stem}.json"
            if tr.exists():
                return tr
    return None


def _write_clip_srt(
    mkv_path: Path,
    pre_dir: Path,
    inicio: float,
    dur_corte: float,
    clip_file: Path,
) -> bool:
    """Writes sibling .srt for a cut clip when transcript JSON exists."""
    tr_at_cut = _resolve_transcript_json(mkv_path, pre_dir)
    if tr_at_cut is None or not tr_at_cut.exists():
        return False
    try:
        raw_tr = json.loads(tr_at_cut.read_text(encoding="utf-8"))
        segs = raw_tr if isinstance(raw_tr, list) else raw_tr.get("segments", [])
        if not segs:
            return False
        gerar_srt_trecho(segs, inicio, dur_corte, clip_file.with_suffix(".srt"))
        return clip_file.with_suffix(".srt").exists()
    except Exception:
        return False


def _channel_cuts_automatic(channel: str) -> bool:
    try:
        padroes = load_channels_config().get("padroes", {})
        entry, _ = _find_channel_entry(channel)
        e = entry or {}
        modo = (
            e.get("modo_corte")
            or ("automatico" if e.get("modo_analise") == "automatico" else None)
            or padroes.get("modo_corte")
            or ("automatico" if padroes.get("modo_analise") == "automatico" else "manual")
        )
        return str(modo).lower() == "automatico"
    except Exception:
        return False


def _prefetch_scenes_during_whisper(video: Path, cancel_ev: threading.Event | None = None) -> None:
    """Com o Whisper na GPU, começa a detecção de cenas (CPU) enquanto ele transcreve; a análise
    depois só lê o resultado. Com o Whisper na CPU os dois disputariam o processador, então as
    cenas esperam e rodam junto com a análise."""
    try:
        from hardware_profile import resolve_whisper_settings

        if resolve_whisper_settings(load_channels_config().get("padroes", {}))[1] != "cuda":
            return
        from plugins.scene_detector import prefetch_scene_times

        prefetch_scene_times(video, cancel_ev)
    except Exception:
        pass


def _run_pre_transcribe_sync(
    channel: str,
    mkv_path: Path,
    cancel_ev: threading.Event | None = None,
) -> bool:
    """Transcreve um bloco usando o Whisper residente (modelo fica carregado entre blocos)."""
    _prefetch_scenes_during_whisper(mkv_path, cancel_ev)
    append_log("WHISPER", f"Transcrevendo áudio com Whisper: {mkv_path.name}...", channel=channel)
    key = str(mkv_path)
    with _TRANSCRIBING_LOCK:
        _TRANSCRIBING.add(key)
    try:
        return WHISPER.transcribe([mkv_path], log_tag="WHISPER", channel=channel, cancel_ev=cancel_ev)
    finally:
        with _TRANSCRIBING_LOCK:
            _TRANSCRIBING.discard(key)


def _momento_priority(m: dict[str, Any]) -> float:
    """Rank score prioritizing AI and vision detections over raw keyword spikes."""
    base = float(m.get("score", 0))
    tipo = str(m.get("tipo") or "").lower()
    if tipo == "ai":
        return base + 15.0
    if tipo in ("plugin", "vision", "ocr"):
        return base + 10.0
    return base


def select_top_momentos(
    momentos: list[dict[str, Any]],
    max_clips: int = 5,
    min_distance_sec: float = 35.0,
    dur_video: float = 0.0,
) -> list[dict[str, Any]]:
    """Seleciona os melhores momentos priorizando IA e garantindo distribuição ao longo do bloco."""
    if not momentos or max_clips <= 0:
        return []

    selected: list[dict[str, Any]] = []

    def _can_pick(sec: float) -> bool:
        return all(abs(sec - float(s.get("segundo", 0))) >= min_distance_sec for s in selected)

    # 1a passada: garante representatividade em faixas temporais (ex: inicio, meio, fim)
    if dur_video > 120.0 and max_clips >= 2:
        n_buckets = min(max_clips, 3)
        bucket_len = dur_video / n_buckets
        for b in range(n_buckets):
            if len(selected) >= max_clips:
                break
            b_start = b * bucket_len
            b_end = (b + 1) * bucket_len
            bucket_cands = [
                m for m in momentos
                if b_start <= float(m.get("segundo", 0)) < b_end
            ]
            bucket_cands.sort(key=_momento_priority, reverse=True)
            for m in bucket_cands:
                if _can_pick(float(m.get("segundo", 0))):
                    selected.append(m)
                    break

    # 2a passada: preenche as vagas restantes pelos melhores scores globais
    sorted_m = sorted(momentos, key=_momento_priority, reverse=True)
    for m in sorted_m:
        if len(selected) >= max_clips:
            break
        if m in selected:
            continue
        if _can_pick(float(m.get("segundo", 0))):
            selected.append(m)

    selected.sort(key=lambda x: float(x.get("segundo", 0)))
    return selected


def _compute_clip_window(center: float, dur_video: float, clip_duration: float) -> tuple[float, float]:
    """Calcula (inicio, duracao) proporcionais mantendo contexto antes do clímax."""
    pre_roll = min(15.0, max(5.0, clip_duration * 0.4))
    inicio = max(0.0, center - pre_roll)
    dur_corte = min(dur_video - inicio, clip_duration)
    return inicio, dur_corte


_ACTIVE_LOTE_ANALYSES: set[str] = set()
# canal -> arquivos que o botão "XML" está preparando (preparar_lote -> IA -> XML).
_TIMELINE_CHAIN: dict[str, list[str]] = {}
# canal -> Event de cancelamento da geração de timeline (preparo encadeado + análise da IA).
TIMELINE_CANCEL_EVENTS: dict[str, threading.Event] = {}


def _channel_ai_config(channel: str) -> tuple[dict[str, Any], str]:
    """Config efetiva do canal (padrões + canal) e o jogo resolvido."""
    cfg = load_channels_config()
    ch_config = dict(cfg.get("padroes", {}))
    entry, _ = _find_channel_entry(channel)
    if entry:
        ch_config.update({k: v for k, v in entry.items() if v is not None})
    jogo = str((entry or {}).get("jogo") or "auto").strip().lower()
    url = str((entry or {}).get("url") or "")
    if jogo in ("auto", "") and url:
        try:
            jogo = detect_stream_category(url).get("tag") or "geral"
        except Exception:
            jogo = "geral"
    return ch_config, (jogo or "geral")


def _reusable_analysis(channel: str, stem: str, has_transcript: bool) -> dict[str, Any] | None:
    """Reaproveita o analise.json do bloco (Gerar cortes) se ele já considerou a transcrição."""
    path = find_block_analysis(channel, stem)
    if path is None:
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict) or not isinstance(data.get("momentos"), list):
        return None
    if has_transcript and not data.get("has_transcript"):
        return None  # análise só de áudio (ou de versão antiga): refaz com a fala
    return data


def trigger_lote_ai_and_xml(channel: str, lote: str) -> tuple[bool, str]:
    safe_ch = sanitize_channel_name(channel)
    paths = ensure_channel_structure(safe_ch)
    lote_dir = paths["03_em_processamento"] / lote
    if not lote_dir.exists():
        return False, f"Lote '{lote}' não encontrado em 03_em_processamento."

    decisao_file = lote_dir / "decisao_lote.json"
    if decisao_file.exists():
        return False, f"Lote '{lote}' já possui decisao_lote.json."

    lote_key = f"{safe_ch}/{lote}"
    if lote_key in _ACTIVE_LOTE_ANALYSES:
        return True, f"Análise de IA do lote '{lote}' já está em andamento."

    _ACTIVE_LOTE_ANALYSES.add(lote_key)
    cancel_ev = TIMELINE_CANCEL_EVENTS.get(safe_ch)
    if cancel_ev is None or cancel_ev.is_set():
        cancel_ev = threading.Event()
        TIMELINE_CANCEL_EVENTS[safe_ch] = cancel_ev

    def _worker() -> None:
        set_thread_cancel_event(cancel_ev)
        try:
            append_log("LOTE", f"Iniciando análise com IA do lote '{lote}' ({safe_ch})...", channel=safe_ch)
            from auto_clip import analyze_block, save_auto_markers
            from premiere_xml import probe_video

            padroes, resolved_jogo = _channel_ai_config(safe_ch)
            min_score = float(padroes.get("auto_clip_min_score", DEFAULT_AUTO_CLIP_SCORE))
            if str(padroes.get("ai_backend", "")).strip().lower() == "llamacpp":
                try:
                    from llama_manager import ensure_llama_server_running, is_llama_server_healthy

                    if not is_llama_server_healthy(timeout=1.0):
                        append_log("LLAMA", "Iniciando IA Local (llama.cpp) automaticamente...", channel=safe_ch)
                        ensure_llama_server_running(on_progress=lambda m: append_log("LLAMA", m, channel=safe_ch))
                except Exception as llama_exc:
                    append_log("LLAMA", f"Aviso ao iniciar llama.cpp automaticamente: {llama_exc}", channel=safe_ch)

            video_files = sorted(
                p for p in lote_dir.iterdir()
                if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
            )
            if not video_files:
                append_log("LOTE", f"Nenhum arquivo de vídeo encontrado no lote '{lote}'.", channel=safe_ch)
                return

            transcricoes_dir = lote_dir / "transcricoes"
            manuais = load_manual_markers(safe_ch)

            blocos_decisao: list[dict[str, Any]] = []
            total_aprovados = 0
            total_descartados = 0

            for vpath in video_files:
                check_cancelled()
                tr_json = transcricoes_dir / f"{vpath.stem}.json"
                duracao = 600.0
                try:
                    duracao = float(probe_video(vpath)["duration"])
                except Exception:
                    pass

                manuais_deste = [
                    m for m in manuais
                    if m.get("arquivo") == vpath.name or m.get("bloco_arquivo") == vpath.name or m.get("bloco_stem") == vpath.stem
                ]

                has_tr = False
                if tr_json.exists():
                    try:
                        has_tr = bool(json.loads(tr_json.read_text(encoding="utf-8")).get("segments"))
                    except Exception:
                        has_tr = False
                analysis = _reusable_analysis(safe_ch, vpath.stem, has_tr)
                if analysis is not None:
                    append_log("LOTE", f"Reaproveitando a análise já feita do bloco: {vpath.name}", channel=safe_ch)
                else:
                    append_log("LOTE", f"Analisando bloco: {vpath.name}...", channel=safe_ch)
                    analysis = analyze_block(safe_ch, vpath, tr_json if tr_json.exists() else None, padroes, jogo=resolved_jogo)
                    try:
                        save_auto_markers(safe_ch, vpath.stem, analysis)
                    except Exception:
                        pass
                score = int(analysis.get("score", 0))
                momentos = analysis.get("momentos", [])

                marcadores: list[dict[str, Any]] = []
                for idx, m in enumerate(momentos, start=1):
                    center = float(m.get("segundo", 0.0))
                    in_s = max(0.0, center - 10.0)
                    out_s = min(duracao, center + 20.0)
                    desc = str(m.get("descricao") or f"Momento {idx}")
                    marcadores.append({
                        "in_seg": in_s,
                        "out_seg": out_s,
                        "titulo": desc,
                        "comentario": f"Score {m.get('score', score)}/100",
                        "tipo": "destaque",
                    })

                for mm in manuais_deste:
                    m_sec = float(mm.get("segundo", 0.0))
                    marcadores.append({
                        "in_seg": max(0.0, m_sec - 5.0),
                        "out_seg": min(duracao, m_sec + 25.0),
                        "titulo": f"★ {mm.get('nota') or 'Marcador manual'}",
                        "comentario": "Marcado ao vivo",
                        "tipo": "manual",
                    })

                eh_aprovado = (score >= min_score) or (len(marcadores) > 0) or bool(manuais_deste)
                if eh_aprovado:
                    total_aprovados += 1
                    blocos_decisao.append({
                        "arquivo": vpath.name,
                        "status": "aprovado",
                        "marcadores": marcadores,
                        "cortes_descartados": [],
                    })
                else:
                    total_descartados += 1
                    blocos_decisao.append({
                        "arquivo": vpath.name,
                        "status": "descartado",
                        "motivo_descarte": f"Pouca atividade relevante (score {score}/100)",
                        "marcadores": [],
                        "cortes_descartados": [],
                    })

            check_cancelled()
            decisao_payload = {
                "resumo_rodada": f"Lote {lote} analisado automaticamente. {total_aprovados} bloco(s) aprovado(s), {total_descartados} descartado(s).",
                "estado_atual_live": "Análise concluída com sucesso.",
                "arcos_em_aberto": [],
                "blocos": blocos_decisao,
            }
            decisao_file = lote_dir / "decisao_lote.json"
            decisao_file.write_text(json.dumps(decisao_payload, indent=2, ensure_ascii=False), encoding="utf-8")
            append_log("LOTE", f"decisao_lote.json gerado ({total_aprovados} aprovados, {total_descartados} descartados). Disparando geração de XML do Premiere...", channel=safe_ch)

            args = ["--canal", safe_ch, "--lote", lote]
            ok_job, msg_job = JOB_MGR.start_job("finalizar", safe_ch, "finalizar_lote.py", args)
            if not ok_job:
                # Outra tarefa ocupando o JOB_MGR: espera liberar e tenta de novo.
                for _ in range(1800):
                    if cancel_ev.wait(1.0):
                        raise TaskCancelled()
                    if not JOB_MGR.snapshot()["running"]:
                        ok_job, msg_job = JOB_MGR.start_job("finalizar", safe_ch, "finalizar_lote.py", args)
                        if ok_job:
                            break
                if not ok_job:
                    append_log("LOTE", f"Não foi possível gerar o XML do lote '{lote}': {msg_job}", channel=safe_ch)
        except TaskCancelled:
            append_log("LOTE", f"[AVISO] Geração da timeline do lote '{lote}' cancelada pelo usuário. O lote ficou aguardando IA.", channel=safe_ch)
        except Exception as exc:
            append_log("LOTE", f"Erro na auto-análise do lote '{lote}': {exc}", channel=safe_ch)
        finally:
            set_thread_cancel_event(None)
            _ACTIVE_LOTE_ANALYSES.discard(lote_key)
            if not any(k.startswith(f"{safe_ch}/") for k in _ACTIVE_LOTE_ANALYSES) and safe_ch not in _TIMELINE_CHAIN:
                TIMELINE_CANCEL_EVENTS.pop(safe_ch, None)

    threading.Thread(target=_worker, daemon=True, name=f"auto-lote-analyze-{safe_ch}").start()
    return True, f"Análise de IA e geração de XML iniciadas para o lote '{lote}'."


def _analysis_used_transcript(analysis: dict[str, Any], modo_tr: str) -> bool:
    """True se a análise já considerou a transcrição (ou se ela está desativada no canal).

    `transcricao_usada` é gravado pelo analyze_block mesmo quando o Whisper não achou fala;
    análises antigas (sem o campo) contam pelo texto/IA.
    """
    if modo_tr == "desativado":
        return True
    if "transcricao_usada" in analysis:
        return bool(analysis.get("transcricao_usada"))
    return bool(analysis.get("has_transcript")) or float(analysis.get("text_score") or 0) > 0 or analysis.get("ai_score") is not None


class AutoClipWatcher:
    """Monitora blocos gravados e corta clipes automaticamente quando modo_corte == 'automatico'.

    Antes de analisar, garante a transcrição do bloco (Whisper), a menos que a
    transcrição esteja desativada no canal.
    """

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._processed: set[str] = set()
        self._tr_failed: dict[str, tuple[int, float]] = {}
        self.current_file: str = ""  # gravação sendo transcrita/analisada/cortada agora

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._thread = threading.Thread(
            target=self._loop, name="auto-clip-watcher", daemon=True
        )
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()

    def wake(self) -> None:
        self._wake_event.set()

    def _loop(self) -> None:
        while not self._stop_event.is_set():
            ch_name = ""
            try:
                cfg = load_channels_config()
                padroes = cfg.get("padroes", {})
                from auto_clip import analyze_block, save_auto_markers
                from cortar_marcadores import _slugify
                from premiere_xml import probe_video

                min_score_default = float(padroes.get("auto_clip_min_score", DEFAULT_AUTO_CLIP_SCORE))
                custom_output_default = str(padroes.get("output_dir", "")).strip()

                for ch_name in list_channel_names():
                    if self._stop_event.is_set():
                        break
                    entry, _ = _find_channel_entry(ch_name)
                    ch_modo_corte = str(
                        (entry or {}).get("modo_corte")
                        or ("automatico" if (entry or {}).get("modo_analise") == "automatico" else None)
                        or padroes.get("modo_corte")
                        or ("automatico" if padroes.get("modo_analise") == "automatico" else "manual")
                    ).lower()

                    ch_modo_lote = str(
                        (entry or {}).get("modo_lote") or padroes.get("modo_lote", "manual")
                    ).lower()

                    ch_modo_xml = str(
                        (entry or {}).get("modo_xml") or padroes.get("modo_xml", "manual")
                    ).lower()

                    ch_paths = ensure_channel_structure(ch_name)
                    dir_fila = ch_paths["02_para_processar"]
                    pre_dir = channel_subdir(dir_fila.parent, "transcricoes")
                    if not dir_fila.exists():
                        continue

                    # Preparação de Lotes Automática se o canal estiver configurado para 'automatico'
                    if (
                        ch_modo_lote == "automatico"
                        and not JOB_MGR.snapshot()["running"]
                        and not _is_transcribing_sync()
                        and ch_name not in ANALYZE_CANCEL_EVENTS
                    ):
                        agora_ts = time.time()
                        blocos_prontos = [
                            f
                            for f in dir_fila.iterdir()
                            if f.is_file()
                            and f.suffix.lower() in VIDEO_EXTENSIONS
                            and (agora_ts - f.stat().st_mtime) >= 60.0
                            and str(f) != self.current_file
                            # Com cortes em Auto, o bloco só vai para a timeline depois de cortado.
                            and (ch_modo_corte != "automatico" or find_block_analysis(ch_name, f.stem) is not None)
                        ]
                        if blocos_prontos:
                            lote_args = ["--canal", ch_name, "--arquivos", *[f.name for f in blocos_prontos]]
                            modo_tr_lote = str((entry or {}).get("modo_transcricao") or padroes.get("modo_transcricao", "manual")).lower()
                            if modo_tr_lote == "desativado":
                                lote_args.append("--sem-whisper")
                            JOB_MGR.start_job("preparar-lote", ch_name, "preparar_lote.py", lote_args)

                    # Geração de XML Automática se o canal estiver configurado para 'automatico'
                    if ch_modo_xml == "automatico" and not JOB_MGR.snapshot()["running"]:
                        dir_proc = ch_paths["03_em_processamento"]
                        if dir_proc.exists():
                            for lote_folder in sorted(dir_proc.iterdir()):
                                if lote_folder.is_dir() and not lote_folder.name.startswith("."):
                                    dec_file = lote_folder / "decisao_lote.json"
                                    if not dec_file.exists():
                                        trigger_lote_ai_and_xml(ch_name, lote_folder.name)
                                        break

                    if ch_modo_corte != "automatico":
                        continue

                    ch_config = dict(padroes)
                    if entry:
                        ch_config.update({k: v for k, v in entry.items() if v is not None})
                    min_score = float(ch_config.get("auto_clip_min_score", min_score_default))
                    custom_output = str(ch_config.get("output_dir", custom_output_default)).strip()
                    if ch_name in ANALYZE_CANCEL_EVENTS:
                        continue  # "Gerar cortes" manual em andamento neste canal

                    for mkv_path in sorted(dir_fila.iterdir()):
                        self.current_file = ""
                        if self._stop_event.is_set():
                            break
                        if not mkv_path.is_file() or mkv_path.suffix.lower() not in VIDEO_EXTENSIONS:
                            continue

                        transcript_json = _resolve_transcript_json(mkv_path, pre_dir)
                        modo_tr = str(ch_config.get("modo_transcricao", padroes.get("modo_transcricao", "automatico"))).lower()

                        marker_file = find_block_analysis(ch_name, mkv_path.stem) or block_analysis_path(ch_name, mkv_path.stem)
                        old_m: dict[str, Any] | None = None
                        if marker_file.exists():
                            try:
                                old_m = json.loads(marker_file.read_text(encoding="utf-8"))
                            except Exception:
                                old_m = None
                        out_base_check = block_clips_dir(ch_name, mkv_path.stem)
                        has_clips = out_base_check.exists() and any(out_base_check.glob("*.mp4"))

                        # Bloco já analisado com a transcrição (mesmo que o Whisper não tenha achado fala)
                        # e com clipes: nada a fazer. Evita o loop de reanálise de blocos sem fala.
                        if old_m is not None and has_clips and _analysis_used_transcript(old_m, modo_tr):
                            continue

                        # Regra: clipe sempre usa a transcrição. Só pula o Whisper se a transcrição
                        # estiver desativada no canal; manual ou automático, transcreve aqui se faltar.
                        if transcript_json is None and modo_tr != "desativado":
                            if JOB_MGR.snapshot()["running"] or _is_transcribing_sync():
                                continue  # Whisper (ou outra tarefa) em andamento: tenta no próximo ciclo
                            try:
                                age = time.time() - mkv_path.stat().st_mtime
                            except OSError:
                                continue
                            if age < 4:
                                # O gravador só move o bloco para cá depois de fechado (grava em
                                # 01_gravando/); a folga cobre só cópia manual ainda em andamento.
                                continue
                            key = str(mkv_path)
                            fails, last_try = self._tr_failed.get(key, (0, 0.0))
                            if fails >= 2 and time.time() - last_try < 600:
                                continue  # falhou 2x: espera 10 min antes de tentar de novo
                            self.current_file = key
                            _run_pre_transcribe_sync(ch_name, mkv_path, cancel_ev=self._stop_event)
                            if self._stop_event.is_set():
                                break
                            transcript_json = _resolve_transcript_json(mkv_path, pre_dir)
                            if transcript_json is None:
                                fails += 1
                                self._tr_failed[key] = (fails, time.time())
                                if fails >= 2:
                                    append_log(
                                        "AUTO-CLIP",
                                        f"[AVISO] Transcrição de {mkv_path.name} falhou {fails}x. O clipe não é gerado "
                                        "sem transcrição; nova tentativa em 10 min (ou use Transcrever na gravação).",
                                        channel=ch_name,
                                    )
                                continue
                            self._tr_failed.pop(key, None)

                        # Reanalisa se a análise anterior foi feita sem a transcrição que agora existe.
                        should_reanalyze = (
                            old_m is not None
                            and transcript_json is not None
                            and not _analysis_used_transcript(old_m, modo_tr)
                        )

                        if should_reanalyze:
                            self._processed.discard(str(mkv_path))
                            # Remove clips from the audio-only pass so they are re-cut with
                            # proper transcript-derived names after the reanalysis below.
                            if has_clips and out_base_check.exists():
                                for old_clip in list(out_base_check.glob("*.mp4")) + list(out_base_check.glob("*.srt")):
                                    try:
                                        old_clip.unlink(missing_ok=True)
                                    except Exception:
                                        pass
                                append_log("AUTO-CLIP", f"Reanálise com transcrição: clips antigos (sem texto) removidos de {out_base_check.name}", channel=ch_name)
                        elif marker_file.exists() and has_clips:
                            continue
                        elif str(mkv_path) in self._processed:
                            continue  # já analisado nesta sessão (mesmo sem momento bom o bastante)

                        self._processed.add(str(mkv_path))
                        self.current_file = str(mkv_path)
                        entry, _ = _find_channel_entry(ch_name)
                        canal_jogo = str(entry.get("jogo") or "auto").strip().lower() if entry else "auto"
                        canal_url = str(entry.get("url") or "") if entry else ""
                        if canal_jogo in ("auto", "") and canal_url:
                            cat_info = detect_stream_category(canal_url)
                            resolved_jogo = cat_info.get("tag") or "geral"
                        else:
                            resolved_jogo = canal_jogo

                        if marker_file.exists() and not should_reanalyze:
                            try:
                                analysis = json.loads(marker_file.read_text(encoding="utf-8"))
                            except Exception:
                                append_log("AUTO-CLIP", f"Analisando momentos: {ch_name}/{mkv_path.name}...", channel=ch_name)
                                analysis = analyze_block(ch_name, mkv_path, transcript_json, ch_config, jogo=resolved_jogo)
                                save_auto_markers(ch_name, mkv_path.stem, analysis)
                        else:
                            append_log("AUTO-CLIP", f"Analisando momentos: {ch_name}/{mkv_path.name}...", channel=ch_name)
                            analysis = analyze_block(ch_name, mkv_path, transcript_json, ch_config, jogo=resolved_jogo)
                            save_auto_markers(ch_name, mkv_path.stem, analysis)

                        score = float(analysis.get("score", 0.0))
                        momentos = analysis.get("momentos", [])
                        append_log("AUTO-CLIP", f"[{ch_name}] Score: {score:.0f}/100 | Momentos: {len(momentos)}", channel=ch_name)

                        # Extrai clips se ha momentos detectados, independente do score global.
                        # O score global e um indicador; os picos individuais ja foram filtrados em auto_clip.py.
                        best_m_score = max((float(m.get("score", 0)) for m in momentos), default=0.0)
                        if momentos and best_m_score >= min_score / 2:
                            out_base = block_clips_dir(ch_name, mkv_path.stem)
                            out_base.mkdir(parents=True, exist_ok=True)

                            try:
                                dur_video = float(probe_video(mkv_path)["duration"])
                                max_clips = max(1, min(15, int(ch_config.get("max_clips_por_bloco", 5))))
                                clip_dur = max(10.0, min(120.0, float(ch_config.get("duracao_corte_segundos", 30.0))))
                                min_dist = max(25.0, clip_dur * 0.9)
                                cortes_feitos = 0
                                top_momentos = select_top_momentos(
                                    momentos,
                                    max_clips=max_clips,
                                    min_distance_sec=min_dist,
                                    dur_video=dur_video,
                                )
                                jobs: list[tuple[Path, float, float]] = []
                                for idx, m in enumerate(top_momentos, start=1):
                                    center = float(m.get("segundo", 0))
                                    inicio, dur_corte = _compute_clip_window(center, dur_video, clip_dur)
                                    if dur_corte <= 2.0:
                                        continue
                                    desc = str(m.get("descricao") or f"momento_{idx}")
                                    slug = _slugify(desc, max_len=36)
                                    jobs.append((out_base / f"{idx:02d}_{slug}_{int(center)}s.mp4", inicio, dur_corte))

                                def _clip_ok(clip_file: Path, inicio: float, dur_corte: float) -> None:
                                    nonlocal cortes_feitos
                                    srt_ok = _write_clip_srt(mkv_path, pre_dir, inicio, dur_corte, clip_file)
                                    lbl = "★ Clip e legenda (.srt) extraídos" if srt_ok else ("★ Clip extraído (sem fala no trecho)" if _resolve_transcript_json(mkv_path, pre_dir) else "★ Clip extraído (sem transcrição)")
                                    append_log("AUTO-CLIP", f"{lbl} ({format_mmss(inicio)} -> {format_mmss(inicio+dur_corte)}): {clip_file.name}", channel=ch_name)
                                    cortes_feitos += 1

                                _extract_clips(mkv_path, jobs, ch_name, _clip_ok, cancel_ev=self._stop_event)

                                deletar_bloco = bool((entry or {}).get("deletar_bloco_apos_clip", False))
                                # Only delete the source block if the clip was made WITH transcript context.
                                # Without a transcript the auto-clip result is audio-only and may be poor quality;
                                # keeping the file allows a re-analysis once Whisper finishes.
                                had_transcript = transcript_json is not None or modo_tr == "desativado"
                                if deletar_bloco and cortes_feitos > 0 and had_transcript:
                                    try:
                                        mkv_path.unlink(missing_ok=True)
                                        mkv_path.with_suffix(".chat.jsonl").unlink(missing_ok=True)
                                        append_log("AUTO-CLIP", f"Gravação removida após os clipes para economizar espaço: {mkv_path.name}", channel=ch_name)
                                    except Exception as del_err:
                                        append_log("AUTO-CLIP", f"Aviso ao remover bloco da fila: {del_err}", channel=ch_name)
                            except TaskCancelled:
                                break  # app fechando
                            except Exception as exc:
                                append_log("AUTO-CLIP", f"Aviso ao cortar clip: {exc}", channel=ch_name)

            except Exception as exc:
                append_log("AUTO-CLIP", f"Erro no auto-clip: {exc}", channel=ch_name if 'ch_name' in locals() else "")
            self.current_file = ""

            self._wake_event.wait(6.0)
            self._wake_event.clear()


AUTO_CLIP = AutoClipWatcher()


class PublishWorker:
    """Processa a fila de publicação (aba Publicar): gera o 9:16 que faltar e prepara o post.

    O 9:16 é gerado pelo editar_vertical.py como uma tarefa normal do app (aparece em
    "tarefa em andamento" e espera outras tarefas terminarem), todos os clipes pendentes
    do canal numa só especificação para carregar o Whisper das legendas uma vez.
    """

    def __init__(self) -> None:
        self._stop_event = threading.Event()
        self._wake_event = threading.Event()
        self._upload_wake = threading.Event()
        self._thread: threading.Thread | None = None
        self._upload_thread: threading.Thread | None = None
        self._pausa_ate: dict[str, float] = {}  # rede -> até quando os envios esperam

    def start(self) -> None:
        import publisher

        if not publisher.PUBLICAR_ATIVO:  # aba Publicar desligada ("em breve")
            return
        if self._thread is not None and self._thread.is_alive():
            return
        try:
            for ch in list_channel_names():
                publisher.reset_interrupted(ch)
        except Exception:
            pass
        self._thread = threading.Thread(target=self._loop, name="publish-worker", daemon=True)
        self._thread.start()
        # Envio para as redes em outra thread: só usa a internet, não espera a fila de tarefas.
        self._upload_thread = threading.Thread(target=self._upload_loop, name="publish-upload", daemon=True)
        self._upload_thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        self._upload_wake.set()

    def wake(self) -> None:
        self._wake_event.set()
        self._upload_wake.set()

    def wake_uploads(self, reset_pause: bool = False) -> None:
        if reset_pause:
            self._pausa_ate.clear()
        self._upload_wake.set()

    # --- envio para as redes ----------------------------------------------------

    def _pausada(self, rede: str) -> bool:
        return time.time() < self._pausa_ate.get(rede, 0.0)

    def _upload_loop(self) -> None:
        import publisher

        while not self._stop_event.is_set():
            try:
                for rede in publisher.redes_ativas():
                    for ch in list_channel_names():
                        for it in publisher.pending_uploads(ch, rede):
                            if self._stop_event.is_set() or self._pausada(rede):
                                break
                            self._upload_rede(ch, it, rede)
            except Exception as exc:
                append_log("PUBLICAR", f"Erro no envio para as redes: {exc}")
            self._upload_wake.wait(15.0)
            self._upload_wake.clear()

    def _upload_rede(self, ch: str, it: dict[str, Any], rede: str) -> None:
        import publisher

        mod = publisher.rede_module(rede)
        d = (it.get("destinos") or {}).get(rede) or {}
        item_id = it["id"]

        def _set(**f: Any) -> None:
            publisher.update_destino(ch, item_id, rede, **f)

        arq = Path(it.get("arquivo") or "")
        if not it.get("arquivo") or not arq.is_file():
            _set(status=publisher.ERRO, erro="O vídeo preparado não existe mais em para_postar/.")
            return
        conta = str(d.get("conta") or "")
        if not mod.STORE.has(conta):
            _set(status=publisher.ERRO, erro=f"A conta do {mod.NOME} escolhida não está mais conectada.")
            return
        nome = mod.STORE.name(conta)
        _set(status=publisher.ENVIANDO, erro="")
        append_log("PUBLICAR", f"Enviando para o {mod.NOME} ({nome}): {it.get('titulo') or arq.name}", channel=ch)
        ultimo = [-1.0]

        def _prog(frac: float) -> None:
            if frac >= 1.0 or frac - ultimo[0] >= 0.04:
                ultimo[0] = frac
                _set(progresso=round(frac * 100, 1))

        try:
            r = mod.upload_video(
                conta, arq, str(it.get("titulo") or ""), str(it.get("descricao") or ""),
                str(d.get("privacidade") or "public"), on_progress=_prog, cancel=self._stop_event,
                session_url=str(d.get("sessao") or ""), on_session=lambda url: _set(sessao=url),
            )
            _set(status=publisher.ENVIADO, video_id=r["id"], url=r["url"], progresso=100.0, sessao="",
                 erro=str(r.get("aviso") or ""), enviado_em=datetime.now().isoformat(timespec="seconds"))
            append_log("PUBLICAR", f"No {mod.NOME} ({nome}): {r['url']}", channel=ch)
            if r.get("aviso"):
                append_log("PUBLICAR", f"{mod.NOME}: {r['aviso']}", channel=ch)
        except mod.Cancelado:
            _set(status=publisher.AGUARDANDO)
        except mod.RedeError as exc:
            if exc.temporario:
                # Cota/limite do dia ou rede instável: o item espera e os envios dessa rede pausam um pouco.
                self._pausa_ate[rede] = time.time() + 30 * 60
                _set(status=publisher.AGUARDANDO, erro=f"{exc} (nova tentativa automática em 30 min)")
            else:
                _set(status=publisher.ERRO, erro=str(exc), sessao="" if exc.reconectar else d.get("sessao", ""))
            append_log("PUBLICAR", f"{mod.NOME}: {exc}", channel=ch)
        except Exception as exc:
            _set(status=publisher.ERRO, erro=f"Falha no envio: {exc}")
            append_log("PUBLICAR", f"Falha no envio para o {mod.NOME}: {exc}", channel=ch)

    def _loop(self) -> None:
        import publisher

        while not self._stop_event.is_set():
            try:
                for ch in list_channel_names():
                    if self._stop_event.is_set():
                        break
                    if publisher.pending_items(ch):
                        self._process_channel(ch)
            except Exception as exc:
                append_log("PUBLICAR", f"Erro na fila de publicação: {exc}")
            self._wake_event.wait(10.0)
            self._wake_event.clear()

    def _wait_job_slot(self) -> bool:
        while JOB_MGR.snapshot()["running"] or _is_transcribing_sync():
            if self._stop_event.wait(2.0):
                return False
        return True

    def _process_channel(self, ch: str) -> None:
        import publisher
        from premiere_xml import probe_video

        itens = publisher.pending_items(ch)
        precisa_9x16: list[dict[str, Any]] = []
        prontos: list[tuple[dict[str, Any], Path]] = []
        for it in itens:
            vert = Path(it.get("vertical_path") or "") if it.get("vertical_path") else None
            if it.get("usar_pronto") and vert is not None and vert.is_file():
                prontos.append((it, vert))
            elif it.get("src_path") and Path(it["src_path"]).is_file():
                precisa_9x16.append(it)
            else:
                publisher.update_item(ch, it["id"], status=publisher.ERRO, erro="O vídeo do clipe não existe mais.")

        for it, vert in prontos:
            self._export(ch, it, vert)

        if not precisa_9x16 or not self._wait_job_slot():
            return
        entry, _cfg = _find_channel_entry(ch)
        specs: list[dict[str, Any]] = []
        for it in precisa_9x16:
            try:
                dur = float(probe_video(Path(it["src_path"])).get("duration") or 30.0)
                specs.append(publisher.build_vertical_clip_entry(ch, entry, it, dur))
                publisher.update_item(ch, it["id"], status=publisher.GERANDO_9X16, erro="")
            except Exception as exc:
                publisher.update_item(ch, it["id"], status=publisher.ERRO, erro=f"Não deu para ler o clipe: {exc}")
        if not specs:
            return
        spec_dir = ensure_channel_structure(ch)["cache"]
        spec_dir.mkdir(parents=True, exist_ok=True)
        spec_path = spec_dir / f"publicar_spec_{int(time.time())}.json"
        spec_path.write_text(json.dumps({"clips": specs}, indent=2, ensure_ascii=False), encoding="utf-8")
        append_log("PUBLICAR", f"Gerando {len(specs)} vídeo(s) 9:16 com o preset do canal para publicar...", channel=ch)
        ok, msg = JOB_MGR.start_job("publicar", ch, "editar_vertical.py", ["--spec", str(spec_path)])
        if not ok:
            # Outra tarefa começou nesse meio-tempo: volta para a fila e tenta no próximo ciclo.
            for it in precisa_9x16:
                publisher.update_item(ch, it["id"], status=publisher.NA_FILA)
            return
        time.sleep(0.5)
        while JOB_MGR.snapshot()["running"] and not self._stop_event.is_set():
            self._stop_event.wait(1.0)
        exit_code = JOB_MGR.snapshot().get("last_exit_code", 0)
        for it, spec in zip(precisa_9x16, specs):
            out = Path(spec["output_path"])
            if exit_code == 0 and publisher.wait_for_file(out):
                publisher.update_item(ch, it["id"], vertical_path=str(out))
                self._export(ch, it, out)
            elif self._stop_event.is_set():
                publisher.update_item(ch, it["id"], status=publisher.NA_FILA)
            else:
                publisher.update_item(ch, it["id"], status=publisher.ERRO, erro="Falha ao gerar o 9:16 (veja o Log ao vivo).")
        try:
            spec_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _export(self, ch: str, it: dict[str, Any], vert: Path) -> None:
        import publisher

        try:
            dest = publisher.export_item(ch, it, vert)
            publisher.update_item(ch, it["id"], status=publisher.PRONTO, arquivo=str(dest), erro="")
            append_log("PUBLICAR", f"Pronto para postar: {dest.parent.name}/{dest.name} (+ texto em .txt)", channel=ch)
            if it.get("destinos"):
                self._upload_wake.set()
        except Exception as exc:
            publisher.update_item(ch, it["id"], status=publisher.ERRO, erro=f"Falha ao preparar: {exc}")


PUBLISHER = PublishWorker()


def _count_lote_clips(lote_dir: Path, dir_cortes: Path) -> int:
    """Clipes MP4 já gerados para um lote: cortes do lote + cortes de cada bloco dele."""
    total = 0
    cands = [dir_cortes / lote_dir.name]
    try:
        # 05_cortes_extraidos/<bloco>/ (+ nomes antigos cortes_<bloco> e auto_<bloco>).
        cands += [
            dir_cortes / f"{prefix}{p.stem}"
            for p in lote_dir.iterdir()
            if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS
            for prefix in ("", "cortes_", "auto_")
        ]
    except OSError:
        pass
    for d in cands:
        if d.is_dir():
            total += sum(1 for p in d.glob("*.mp4") if "_9x16" not in p.stem.lower())
    return total


_DURATION_CACHE: dict[str, tuple[float, float | None]] = {}
_DURATION_PENDING: set[str] = set()
_DURATION_LOCK = threading.Lock()
_DURATION_POOL = concurrent.futures.ThreadPoolExecutor(max_workers=2, thread_name_prefix="ffprobe")


def _video_duration_cached(p: Path) -> float | None:
    """Duração do vídeo via ffprobe, com cache por mtime (a lista é lida a cada polling)."""
    try:
        st = p.stat()
    except OSError:
        return None
    key = str(p)
    hit = _DURATION_CACHE.get(key)
    if hit is not None and hit[0] == st.st_mtime:
        return hit[1]
    if time.time() - st.st_mtime < 5.0:
        return None  # ainda sendo escrito/movido
    # O ffprobe roda em segundo plano: o /api/state não espera (na abertura do app
    # eram ~4 s para medir todas as gravações em fila). A duração aparece no próximo polling.
    with _DURATION_LOCK:
        if key in _DURATION_PENDING:
            return None
        _DURATION_PENDING.add(key)
    _DURATION_POOL.submit(_probe_duration_bg, p, key, st.st_mtime)
    return None


def _probe_duration_bg(p: Path, key: str, mtime: float) -> None:
    dur: float | None = None
    try:
        from premiere_xml import probe_video

        dur = round(float(probe_video(p)["duration"]), 1)
    except Exception:
        dur = None
    finally:
        _DURATION_CACHE[key] = (mtime, dur)
        with _DURATION_LOCK:
            _DURATION_PENDING.discard(key)


def _video_duration_blocking(p: Path) -> float | None:
    """Versão que espera o ffprobe (para quem precisa do valor na hora)."""
    dur = _video_duration_cached(p)
    if dur is not None:
        return dur
    try:
        from premiere_xml import probe_video

        return round(float(probe_video(p)["duration"]), 1)
    except Exception:
        return None


def _videos_of(folder: Path) -> list[Path]:
    try:
        return sorted(p for p in folder.iterdir() if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS)
    except OSError:
        return []


def _count_block_clips(channel: str, stem: str) -> int:
    total = 0
    for d in block_clip_dirs_for_stem(channel, stem):
        if d.is_dir():
            total += sum(1 for p in d.glob("*.mp4") if "_9x16" not in p.stem.lower())
    return total


def _channel_clip_index(channel: str) -> dict[str, tuple[int, bool]]:
    """{nome da pasta de cortes: (clipes MP4 16:9, tem analise.json)} de todas as raízes de cortes."""
    index: dict[str, tuple[int, bool]] = {}
    for root in channel_clips_roots(channel):
        try:
            dirs = [d for d in os.scandir(root) if d.is_dir()]
        except OSError:
            continue
        for d in dirs:
            n = 0
            has_an = False
            try:
                for f in os.scandir(d.path):
                    low = f.name.lower()
                    if low.endswith(".mp4") and "_9x16" not in low:
                        n += 1
                    elif f.name == BLOCK_ANALYSIS_FILENAME:
                        has_an = True
            except OSError:
                continue
            prev = index.get(d.name, (0, False))
            index[d.name] = (prev[0] + n, prev[1] or has_an)
    return index


def _scan_channel_recordings(channel: str, channel_dir: Path) -> list[dict[str, Any]]:
    """Gravações ainda sem timeline (02_para_processar) com o status de cada uma."""
    dir_fila = channel_subdir(channel_dir, "02_para_processar")
    pre_dir = channel_subdir(dir_fila.parent, "transcricoes")
    markers_by_file: dict[str, int] = {}
    try:
        for mm in load_manual_markers(channel):
            arq = str(mm.get("arquivo") or "").strip()
            if arq:
                markers_by_file[arq] = markers_by_file.get(arq, 0) + 1
    except Exception:
        pass
    pending = set(_TIMELINE_CHAIN.get(channel) or [])
    # Uma leitura das pastas de cortes por canal (antes: vários glob/stat por gravação a cada 2 s).
    clip_index = _channel_clip_index(channel)
    legacy_markers = channel_dir / "marcadores_automaticos"  # análises do layout antigo
    try:
        transcribed = {p.stem for p in pre_dir.iterdir() if p.suffix.lower() == ".json"}
    except OSError:
        transcribed = set()
    out: list[dict[str, Any]] = []
    for p in _videos_of(dir_fila):
        try:
            st = p.stat()
        except OSError:
            continue
        n_clips = sum(clip_index.get(n, (0, False))[0] for n in (p.stem, f"cortes_{p.stem}", f"auto_{p.stem}"))
        has_analysis = clip_index.get(p.stem, (0, False))[1] or (legacy_markers / f"{p.stem}.json").is_file()
        out.append(
            {
                "name": p.name,
                "stem": p.stem,
                "size_mb": round(st.st_size / (1024 * 1024), 1),
                "duration": _video_duration_cached(p),
                "transcribed": p.stem in transcribed,
                "clips_count": n_clips,
                "has_analysis": has_analysis,
                "markers": markers_by_file.get(p.name, 0),
                "timeline_pending": p.name in pending,
            }
        )
    return out


def _lote_videos_info(lote_dir: Path) -> tuple[list[str], float]:
    names: list[str] = []
    total = 0.0
    for v in _videos_of(lote_dir):
        names.append(v.name)
        total += _video_duration_cached(v) or 0.0
    return names, round(total, 1)


def _scan_channel_lotes(channel_dir: Path) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Lê os lotes em 03_em_processamento/ e 04_para_edicao/ de um canal."""
    lotes_proc: list[dict[str, Any]] = []
    ch_name = channel_dir.name
    job = JOB_MGR.snapshot()
    job_on_channel = bool(job.get("running")) and job.get("channel") == ch_name
    dir_cortes = channel_subdir(channel_dir, "05_cortes_extraidos")
    dir_proc = channel_subdir(channel_dir, "03_em_processamento")
    if dir_proc.exists():
        for lote_dir in sorted(dir_proc.iterdir(), reverse=True):
            if not lote_dir.is_dir():
                continue
            has_decision = (lote_dir / "decisao_lote.json").exists()
            names, total_dur = _lote_videos_info(lote_dir)
            analyzing = (
                f"{ch_name}/{lote_dir.name}" in _ACTIVE_LOTE_ANALYSES
                or (has_decision and job_on_channel and job.get("kind") == "finalizar")
                or (not has_decision and ch_name in _TIMELINE_CHAIN and job_on_channel)
            )
            lotes_proc.append(
                {
                    "lote_id": lote_dir.name,
                    "videos_count": len(names),
                    "videos": names,
                    "duration": total_dur,
                    "has_decision": has_decision,
                    "has_pacote": (lote_dir / "_pacote_ia.md").exists(),
                    "clips_count": _count_lote_clips(lote_dir, dir_cortes),
                    "analyzing": analyzing,
                }
            )

    lotes_edicao: list[dict[str, Any]] = []
    dir_edicao = channel_subdir(channel_dir, "04_para_edicao")
    if dir_edicao.exists():
        for lote_dir in sorted(dir_edicao.iterdir(), reverse=True):
            if not lote_dir.is_dir():
                continue
            xmls = sorted(p.name for p in lote_dir.glob("*.xml"))
            edls = sorted(p.name for p in lote_dir.glob("*.edl"))
            has_capcut = (lote_dir / f"capcut_draft_{lote_dir.name}" / "draft_content.json").exists()
            cortes_lote_dir = dir_cortes / lote_dir.name
            names, total_dur = _lote_videos_info(lote_dir)
            markers_total = 0
            dec_hist = channel_subdir(channel_dir, "_historico_lotes") / lote_dir.name / "decisao_lote.json"
            if dec_hist.exists():
                try:
                    dec = json.loads(dec_hist.read_text(encoding="utf-8"))
                    markers_total = sum(len(b.get("marcadores") or []) for b in dec.get("blocos") or [] if b.get("arquivo") in names)
                except Exception:
                    markers_total = 0
            lotes_edicao.append(
                {
                    "lote_id": lote_dir.name,
                    "videos_count": len(names),
                    "videos": names,
                    "duration": total_dur,
                    "markers_count": markers_total,
                    "has_srt": (lote_dir / f"{ch_name}_{lote_dir.name}_legenda.srt").exists(),
                    "xml_files": xmls,
                    "edl_files": edls,
                    "has_capcut": has_capcut,
                    "resumo_exists": (lote_dir / "resumo_lote.md").exists(),
                    "cortes_count": _count_videos(cortes_lote_dir),
                    "clips_count": _count_lote_clips(lote_dir, dir_cortes),
                }
            )

    return lotes_proc, lotes_edicao


def _get_local_ip() -> str:
    """Retorna o IP da maquina na rede local para facilitar acesso remoto."""
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.settimeout(0.2)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def build_state_payload(logs_after: int = 0, logs_epoch: int = -1) -> dict[str, Any]:
    cfg = load_channels_config()
    padroes = cfg.get("padroes", {})
    config_entries: dict[str, dict[str, Any]] = {}
    ordered_names: list[str] = []

    for entry in cfg.get("canais", []):
        if not isinstance(entry, dict):
            continue
        name = sanitize_channel_name(str(entry.get("nome") or ""))
        if name not in config_entries:
            config_entries[name] = entry
            ordered_names.append(name)

    base_canais = get_canais_dir()
    canais_out: list[dict[str, Any]] = []
    for name in ordered_names:
        entry = config_entries.get(name)
        in_config = entry is not None
        url = str((entry or {}).get("url") or "").strip()
        channel_dir = base_canais / name

        counts = {
            "01_gravando": _count_videos(channel_subdir(channel_dir, "01_gravando")),
            "02_para_processar": _count_videos(channel_subdir(channel_dir, "02_para_processar")),
            "03_em_processamento": _count_dirs(channel_subdir(channel_dir, "03_em_processamento")),
            "04_para_edicao": _count_dirs(channel_subdir(channel_dir, "04_para_edicao")),
            "05_cortes_extraidos": _count_videos(channel_subdir(channel_dir, "05_cortes_extraidos"), recursive=True),
            "06_arquivo_descartados": _count_dirs(channel_subdir(channel_dir, "06_arquivo_descartados")),
        }
        lotes_proc, lotes_edicao = _scan_channel_lotes(channel_dir)
        recording, rec_since = RECORDER_MGR.is_recording(name)

        dir_fila = channel_subdir(channel_dir, "02_para_processar")
        pre_dir = channel_subdir(dir_fila.parent, "transcricoes")
        pre_count = 0
        if dir_fila.exists() and pre_dir.exists():
            pre_count = sum(
                1
                for p in dir_fila.iterdir()
                if p.is_file()
                and p.suffix.lower() in VIDEO_EXTENSIONS
                and (pre_dir / f"{p.stem}.json").exists()
            )

        # Reconsulta a cada 2 min (em segundo plano) para manter o status ao vivo/offline atualizado.
        cat_info = detect_stream_category(url, cache_ttl=120.0) if url else {"raw": "", "tag": "geral"}
        live_info = get_live_status(url) if url else {"live": None, "title": ""}
        canais_out.append(
            {
                "nome": name,
                "url": url,
                "ao_vivo": True if recording else live_info.get("live"),
                "titulo_live": live_info.get("title", ""),
                "plataforma": _detect_platform(url),
                "ativo": bool((entry or {}).get("ativo", False)),
                "jogo": str((entry or {}).get("jogo") or "auto").strip().lower(),
                "deletar_bloco_apos_clip": bool((entry or {}).get("deletar_bloco_apos_clip", False)),
                "categoria_detectada": cat_info.get("raw", ""),
                "tag_detectada": cat_info.get("tag", "geral"),
                "modo_transcricao": str(
                    (entry or {}).get("modo_transcricao")
                    or padroes.get("modo_transcricao", DEFAULT_TRANSCRIPTION_MODE)
                ),
                "modo_corte": str(
                    (entry or {}).get("modo_corte")
                    or ("automatico" if (entry or {}).get("modo_analise") == "automatico" else None)
                    or padroes.get("modo_corte")
                    or ("automatico" if padroes.get("modo_analise") == "automatico" else "manual")
                ),
                "modo_lote": str(
                    (entry or {}).get("modo_lote") or padroes.get("modo_lote", "manual")
                ),
                "modo_xml": str(
                    (entry or {}).get("modo_xml") or padroes.get("modo_xml", "manual")
                ),
                "ai_backend": str(
                    (entry or {}).get("ai_backend") or padroes.get("ai_backend", DEFAULT_AI_BACKEND)
                ),
                "ai_local_url": str(
                    (entry or {}).get("ai_local_url") or padroes.get("ai_local_url", "http://localhost:11434")
                ),
                "ai_modelo": str(
                    (entry or {}).get("ai_modelo") or padroes.get("ai_modelo", "gemma3:4b")
                ),
                "ai_api_url": str(
                    (entry or {}).get("ai_api_url") or padroes.get("ai_api_url", "")
                ),
                "ai_api_key": str(
                    (entry or {}).get("ai_api_key") or padroes.get("ai_api_key", "")
                ),
                "duracao_bloco_minutos": int(
                    (entry or {}).get(
                        "duracao_bloco_minutos",
                        padroes.get("duracao_bloco_minutos", DEFAULT_SEGMENT_MINUTES),
                    )
                ),
                "qualidade": str(
                    (entry or {}).get(
                        "qualidade", padroes.get("qualidade", DEFAULT_QUALITY)
                    )
                ),
                "motor": str((entry or {}).get("motor") or "auto"),
                "cookies": str((entry or {}).get("cookies") or ""),
                "vertical_preset": (entry or {}).get("vertical_preset") if isinstance((entry or {}).get("vertical_preset"), dict) else None,
                "in_config": in_config,
                "recording": recording,
                "recording_since": rec_since,
                "current_segment": RECORDER_MGR.get_current_position(name) if recording else None,
                "manual_markers": load_manual_markers(name),
                "last_error": RECORDER_MGR.get_error(name),
                "pre_transcribed_count": pre_count,
                "counts": counts,
                "lotes_em_processamento": lotes_proc,
                "lotes_edicao": lotes_edicao,
                "recordings": _scan_channel_recordings(name, channel_dir),
            }
        )

    from hardware_profile import detect_hardware_profile

    import publisher

    return {
        "app_version": APP_VERSION,
        "publicar_ativo": bool(publisher.PUBLICAR_ATIVO),
        "is_frozen": IS_FROZEN,
        "data_root": str(DATA_ROOT),
        "project_root": str(PROJECT_ROOT),
        "diretorio_canais_efetivo": str(get_canais_dir()),
        "hardware_profile": detect_hardware_profile(),
        "padroes": {
            "setup_complete": bool(padroes.get("setup_complete", False)),
            "modo_transcricao": padroes.get("modo_transcricao", DEFAULT_TRANSCRIPTION_MODE),
            "whisper_model": padroes.get("whisper_model", "auto"),
            "whisper_device": padroes.get("whisper_device", "auto"),
            "chat_capture_enabled": bool(padroes.get("chat_capture_enabled", True)),
            "modo_corte": padroes.get(
                "modo_corte",
                "automatico" if padroes.get("modo_analise") == "automatico" else "manual",
            ),
            "modo_lote": padroes.get("modo_lote", "manual"),
            "modo_xml": padroes.get("modo_xml", "manual"),
            "modo_analise": padroes.get("modo_analise", DEFAULT_ANALYSIS_MODE),
            "ai_backend": padroes.get("ai_backend", DEFAULT_AI_BACKEND),
            "ai_api_url": padroes.get("ai_api_url", ""),
            "ai_api_key": padroes.get("ai_api_key", ""),
            "ai_modelo": padroes.get("ai_modelo", "gemma3:4b"),
            "ai_local_url": padroes.get("ai_local_url", "http://localhost:11434"),
            "auto_clip_min_score": int(padroes.get("auto_clip_min_score", DEFAULT_AUTO_CLIP_SCORE)),
            "max_clips_por_bloco": int(padroes.get("max_clips_por_bloco", 5)),
            "duracao_corte_segundos": int(padroes.get("duracao_corte_segundos", 30)),
            "deletar_bloco_apos_clip": bool(padroes.get("deletar_bloco_apos_clip", DEFAULT_DELETE_BLOCK_AFTER_CLIP)),
            "ia_descarregar_minutos": int(padroes.get("ia_descarregar_minutos", 10)),
            "diretorio_canais": padroes.get("diretorio_canais", ""),
            "output_dir": padroes.get("output_dir", ""),
            "duracao_bloco_minutos": int(padroes.get("duracao_bloco_minutos", DEFAULT_SEGMENT_MINUTES)),
            "qualidade": padroes.get("qualidade", DEFAULT_QUALITY),
            "intervalo_reconexao_segundos": int(padroes.get("intervalo_reconexao_segundos", DEFAULT_RECONNECT_SECONDS)),
        },
        "canais": canais_out,
        "recording_active_count": RECORDER_MGR.active_count(),
        "job": JOB_MGR.snapshot(),
        "analyzing": {
            ch: {"cancelling": ev.is_set()} for ch, ev in list(ANALYZE_CANCEL_EVENTS.items())
        },
        "timeline_busy": {
            ch: {"cancelling": bool(TIMELINE_CANCEL_EVENTS.get(ch) and TIMELINE_CANCEL_EVENTS[ch].is_set())}
            for ch in {*(_TIMELINE_CHAIN.keys()), *(k.split("/", 1)[0] for k in list(_ACTIVE_LOTE_ANALYSES))}
        },
        "logs": get_logs_payload([c["nome"] for c in canais_out], 150, logs_after, logs_epoch),
        "server_info": {
            "port": PORT,
            "url_local": f"http://127.0.0.1:{PORT}",
            "url_network": f"http://{_get_local_ip()}:{PORT}",
        },
    }


def _limpar_fila_apos_clip(entry, padroes) -> bool:
    valor_padrao = padroes.get("deletar_bloco_apos_clip", DEFAULT_DELETE_BLOCK_AFTER_CLIP)
    return bool((entry or {}).get("deletar_bloco_apos_clip", valor_padrao))


def _find_channel_entry(name: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    cfg = load_channels_config()
    safe = sanitize_channel_name(name)
    for entry in cfg.get("canais", []):
        if isinstance(entry, dict) and sanitize_channel_name(str(entry.get("nome") or "")) == safe:
            return entry, cfg
    return None, cfg


def _validate_safe_project_path(raw_path: str) -> Path:
    candidate = Path(raw_path).resolve()
    allowed_roots: list[Path] = [
        DATA_ROOT.resolve(),
        PROJECT_ROOT.resolve(),
        get_canais_dir().resolve(),
    ]
    try:
        cfg = load_channels_config()
        pad = cfg.get("padroes", {})
        for extra in (pad.get("diretorio_canais"), pad.get("output_dir")):
            if extra and str(extra).strip():
                allowed_roots.append(Path(str(extra).strip()).resolve())
        for ch in cfg.get("canais", []):
            if isinstance(ch, dict) and ch.get("output_dir"):
                allowed_roots.append(Path(str(ch["output_dir"]).strip()).resolve())
    except Exception:
        pass

    if not any(candidate == root or candidate.is_relative_to(root) for root in allowed_roots):
        raise PermissionError("Acesso fora das pastas autorizadas da aplicação não é permitido.")
    return candidate


class StreamAppHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        # Silencia logs padrão do BaseHTTPRequestHandler no terminal
        return

    def _send_bytes(
        self,
        status: int,
        body: bytes,
        content_type: str,
    ) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status: int, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, raw, "application/json; charset=utf-8")

    def _read_json_body(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length") or "0")
        if length <= 0:
            return {}
        raw = self.rfile.read(length)
        data = json.loads(raw.decode("utf-8"))
        if not isinstance(data, dict):
            raise ValueError("Payload JSON deve ser um objeto.")
        return data

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            if path in ("/", "/index.html"):
                if not UI_FILE.exists():
                    self._send_bytes(
                        HTTPStatus.NOT_FOUND,
                        b"app_ui.html nao encontrado",
                        "text/plain; charset=utf-8",
                    )
                    return
                html_bytes = UI_FILE.read_bytes()
                self._send_bytes(HTTPStatus.OK, html_bytes, "text/html; charset=utf-8")
                return

            if path.startswith("/assets/"):
                asset_name = path[len("/assets/"):]
                asset_path = SCRIPTS_DIR / "assets" / asset_name
                if asset_path.exists() and asset_path.is_file():
                    _ext = asset_path.suffix.lower()
                    _mime = {
                        ".svg": "image/svg+xml",
                        ".ico": "image/x-icon",
                        ".png": "image/png",
                    }.get(_ext, "application/octet-stream")
                    self._send_bytes(HTTPStatus.OK, asset_path.read_bytes(), _mime)
                else:
                    self._send_bytes(HTTPStatus.NOT_FOUND, b"asset not found", "text/plain")
                return

            if path == "/api/state":
                q = urllib.parse.parse_qs(parsed.query)
                try:
                    after = int((q.get("logs_after") or ["0"])[0])
                    epoch = int((q.get("logs_epoch") or ["-1"])[0])
                except ValueError:
                    after, epoch = 0, -1
                self._send_json(HTTPStatus.OK, build_state_payload(after, epoch))
                return

            if (path.startswith("/api/publish/") or path.startswith("/oauth/")) and self._publicar_bloqueado():
                return

            if path == "/api/publish/queue":
                self._handle_publish_queue(urllib.parse.parse_qs(parsed.query))
                return

            if path == "/api/publish/accounts":
                self._handle_publish_accounts(urllib.parse.parse_qs(parsed.query))
                return

            if path in ("/oauth/youtube", "/oauth/tiktok", "/oauth/instagram"):
                self._handle_oauth_callback(path.rsplit("/", 1)[1], urllib.parse.parse_qs(parsed.query))
                return

            if path == "/api/channel/avatar":
                from channel_avatar import get_channel_avatar

                qs = urllib.parse.parse_qs(parsed.query)
                raw_ch = (qs.get("channel") or [""])[0]
                entry, _cfg = _find_channel_entry(raw_ch) if raw_ch else (None, {})
                result = get_channel_avatar(raw_ch, str((entry or {}).get("url") or "")) if entry else None
                if not result:
                    self._send_bytes(HTTPStatus.NOT_FOUND, b"", "text/plain")
                    return
                body, mime = result
                self.send_response(HTTPStatus.OK)
                self.send_header("Content-Type", mime)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "private, max-age=3600")
                self.end_headers()
                self.wfile.write(body)
                return

            if path == "/api/channel/details":
                qs = urllib.parse.parse_qs(parsed.query)
                raw_ch = (qs.get("channel") or [""])[0]
                if not raw_ch:
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Parâmetro 'channel' obrigatório."})
                    return
                safe = sanitize_channel_name(raw_ch)
                channel_dir = get_canais_dir() / safe
                estado_path = channel_dir / "_sistema" / "estado_live.md"
                estado_text = (
                    estado_path.read_text(encoding="utf-8")
                    if estado_path.exists()
                    else ""
                )

                fila_arquivos: list[dict[str, Any]] = []
                dir_fila = channel_subdir(channel_dir, "02_para_processar")
                pre_dir = channel_subdir(dir_fila.parent, "transcricoes")
                if dir_fila.exists():
                    for p in sorted(dir_fila.iterdir()):
                        if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS:
                            st = p.stat()
                            fila_arquivos.append(
                                {
                                    "name": p.name,
                                    "size_mb": round(st.st_size / (1024 * 1024), 1),
                                    "mtime": datetime.fromtimestamp(st.st_mtime).strftime("%Y-%m-%d %H:%M:%S"),
                                    "pre_transcribed": (pre_dir / f"{p.stem}.json").exists(),
                                }
                            )

                resumos: list[dict[str, str]] = []
                dir_edicao = channel_subdir(channel_dir, "04_para_edicao")
                if dir_edicao.exists():
                    for lote_dir in sorted(dir_edicao.iterdir(), reverse=True)[:8]:
                        if not lote_dir.is_dir():
                            continue
                        r_path = lote_dir / "resumo_lote.md"
                        if r_path.exists():
                            resumos.append(
                                {
                                    "lote_id": lote_dir.name,
                                    "content": r_path.read_text(encoding="utf-8"),
                                }
                            )

                self._send_json(
                    HTTPStatus.OK,
                    {
                        "channel": safe,
                        "estado_live": estado_text,
                        "fila_arquivos": fila_arquivos,
                        "resumos": resumos,
                    },
                )
                return

            if path == "/api/ollama/status":
                self._handle_ollama_status()
                return

            if path == "/api/hardware/profile":
                from hardware_profile import detect_hardware_profile
                self._send_json(HTTPStatus.OK, detect_hardware_profile())
                return

            if path == "/api/llamacpp/status":
                from llama_manager import get_llamacpp_status
                self._send_json(HTTPStatus.OK, get_llamacpp_status())
                return

            if path == "/api/env/status":
                from env_manager import get_environment_status

                cfg = load_channels_config()
                pad = cfg.get("padroes", {})
                status_payload = get_environment_status()
                status_payload["setup_complete"] = bool(pad.get("setup_complete", False))
                real_channels = [
                    c for c in cfg.get("canais", [])
                    if isinstance(c, dict)
                    and str(c.get("url") or "").strip()
                    and "EXEMPLO" not in str(c.get("url") or "").upper()
                ]
                status_payload["has_channels"] = len(real_channels) > 0
                self._send_json(HTTPStatus.OK, status_payload)
                return

            if path == "/api/update/check":
                from update_manager import check_for_update

                qs = urllib.parse.parse_qs(parsed.query)
                force = (qs.get("force") or [""])[0] in ("1", "true", "yes")
                self._send_json(HTTPStatus.OK, check_for_update(force=force))
                return

            if path == "/api/update/status":
                from update_manager import get_update_status

                self._send_json(HTTPStatus.OK, get_update_status())
                return

            if path == "/api/browse/folder":
                self._handle_browse_folder()
                return

            if path == "/api/media":
                qs = urllib.parse.parse_qs(parsed.query)
                self._handle_media_stream(qs)
                return

            if path == "/api/clips/list":
                qs = urllib.parse.parse_qs(parsed.query)
                self._handle_clips_list(qs)
                return

            if path == "/api/clips/vtt":
                qs = urllib.parse.parse_qs(parsed.query)
                self._handle_clips_vtt(qs)
                return

            if path == "/api/channel/analytics":
                qs = urllib.parse.parse_qs(parsed.query)
                self._handle_channel_analytics(qs)
                return

            if path == "/api/channel/frame":
                qs = urllib.parse.parse_qs(parsed.query)
                self._handle_channel_frame(qs)
                return

            if path == "/api/recordings/thumb":
                self._handle_recording_thumb(urllib.parse.parse_qs(parsed.query))
                return
            if path == "/api/clips/thumb":
                self._handle_clip_thumb(urllib.parse.parse_qs(parsed.query))
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint não encontrado."})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        try:
            body = self._read_json_body()
        except Exception as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"JSON inválido: {exc}"})
            return

        try:
            if path == "/api/job/cancel":
                self._handle_job_cancel(body)
                return
            if path == "/api/channel/set-jogo":
                self._handle_set_channel_jogo(body)
                return
            if path == "/api/browse/folder":
                self._handle_browse_folder()
                return
            if path == "/api/channel/transcribe-queue":
                self._handle_transcribe_queue(body)
                return
            if path == "/api/channel/analyze-clips":
                self._handle_analyze_clips(body)
                return
            if path == "/api/channels/save":
                self._handle_channels_save(body)
                return
            if path == "/api/settings":
                self._handle_settings(body)
                return
            if path == "/api/channels/delete":
                self._handle_channels_delete(body)
                return
            if path == "/api/record/start":
                self._handle_record_start(body)
                return
            if path == "/api/record/stop":
                self._handle_record_stop(body)
                return
            if path == "/api/prepare":
                self._handle_prepare(body)
                return
            if path == "/api/finalize":
                self._handle_finalize(body)
                return
            if path == "/api/lote/export-timeline":
                self._handle_lote_export_timeline(body)
                return
            if path == "/api/lote/auto-analyze":
                self._handle_lote_auto_analyze(body)
                return
            if path == "/api/cut":
                self._handle_cut(body)
                return
            if path == "/api/clips/delete":
                self._handle_clips_delete(body)
                return
            if path.startswith("/api/publish/") and self._publicar_bloqueado():
                return
            if path in ("/api/publish/add", "/api/publish/remove", "/api/publish/retry", "/api/publish/suggest", "/api/publish/send"):
                self._handle_publish_post(path, body)
                return
            if path.startswith("/api/publish/accounts/"):
                self._handle_publish_accounts_post(path, body)
                return
            if path == "/api/clips/render-vertical":
                self._handle_clips_render_vertical(body)
                return
            if path == "/api/recordings/timeline":
                self._handle_recordings_timeline(body)
                return
            if path == "/api/recordings/action":
                self._handle_recording_action(body)
                return
            if path == "/api/lote/action":
                self._handle_lote_action(body)
                return
            if path == "/api/clips/cut-moment":
                self._handle_clip_moment(body)
                return
            if path == "/api/channel/estado":
                self._handle_save_estado(body)
                return
            if path == "/api/markers/add":
                self._handle_markers_add(body)
                return
            if path == "/api/markers/delete":
                self._handle_markers_delete(body)
                return
            if path == "/api/open-folder":
                self._handle_open_folder(body)
                return
            if path == "/api/open-browser":
                self._handle_open_browser()
                return
            if path == "/api/ollama/pull":
                self._handle_ollama_pull(body)
                return
            if path == "/api/ollama/install":
                self._handle_ollama_install()
                return
            if path == "/api/llamacpp/setup":
                self._handle_llamacpp_setup()
                return
            if path == "/api/llamacpp/stop":
                from llama_manager import stop_llama_server
                stop_llama_server()
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if path == "/api/env/ffmpeg-install":
                from env_manager import start_ffmpeg_install_async

                started = start_ffmpeg_install_async(on_progress=lambda m: append_log("ENV", m))
                self._send_json(HTTPStatus.OK, {"ok": True, "started": started})
                return
            if path == "/api/update/apply":
                from update_manager import start_update_async

                dl_url = str(body.get("download_url") or "").strip()
                started = start_update_async(
                    download_url=dl_url,
                    on_progress=lambda m: append_log("UPDATE", m),
                    on_shutdown=lambda: _perform_full_shutdown(delay=0.9, close_ui_windows=True),
                )
                self._send_json(HTTPStatus.OK, {"ok": True, "started": started})
                return
            if path == "/api/focus-window":
                threading.Thread(
                    target=_launch_edge_and_watch,
                    args=(HOST, PORT),
                    daemon=True,
                    name="focus-app-window",
                ).start()
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if path == "/api/logs/clear":
                clear_logs(str(body.get("channel") or ""))
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if path == "/api/shutdown":
                self._handle_shutdown()
                return

            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Endpoint não encontrado."})
        except PermissionError as exc:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": str(exc)})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def _handle_channels_save(self, body: dict[str, Any]) -> None:
        cfg = load_channels_config()
        if isinstance(body.get("padroes"), dict):
            cfg["padroes"].update(body["padroes"])

        ch = body.get("channel")
        if isinstance(ch, dict):
            nome = sanitize_channel_name(str(ch.get("nome") or ""))
            url = str(ch.get("url") or "").strip()
            if not url:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "A URL da live é obrigatória."})
                return

            novo_item: dict[str, Any] = {
                "nome": nome,
                "url": url,
                "deletar_bloco_apos_clip": bool(ch.get("deletar_bloco_apos_clip", False)),
                "ativo": bool(ch.get("ativo", True)),
                "motor": str(ch.get("motor") or "auto"),
                "duracao_bloco_minutos": max(
                    1,
                    int(
                        ch.get("duracao_bloco_minutos")
                        or cfg["padroes"].get("duracao_bloco_minutos", DEFAULT_SEGMENT_MINUTES)
                    ),
                ),
                "qualidade": str(ch.get("qualidade") or cfg["padroes"].get("qualidade", DEFAULT_QUALITY)),
            }
            if "jogo" in ch:
                novo_item["jogo"] = str(ch["jogo"]).strip().lower()
            cookies = str(ch.get("cookies") or "").strip()
            if cookies or _detect_platform(url) == "youtube":
                novo_item["cookies"] = cookies

            original_raw = str(body.get("original_name") or nome)
            original_safe = sanitize_channel_name(original_raw)

            canais = [c for c in cfg.get("canais", []) if isinstance(c, dict)]
            replaced = False
            for idx, existing in enumerate(canais):
                ex_name = sanitize_channel_name(str(existing.get("nome") or ""))
                if ex_name in (original_safe, nome):
                    if "jogo" not in novo_item and "jogo" in existing:
                        novo_item["jogo"] = existing["jogo"]
                    for k in (
                        "modo_transcricao",
                        "modo_corte",
                        "modo_lote",
                        "modo_xml",
                        "ai_backend",
                        "ai_modelo",
                        "ai_api_url",
                        "ai_api_key",
                        "ai_local_url",
                        "output_dir",
                        "vertical_preset",
                    ):
                        if k not in novo_item and k in existing:
                            novo_item[k] = existing[k]
                    canais[idx] = novo_item
                    replaced = True
                    break
            if not replaced:
                canais.append(novo_item)
            cfg["canais"] = canais

            ensure_channel_structure(nome)
            append_log("APP", f"Canal '{nome}' salvo em canais.json.", channel=nome)

        _save_channels_config(cfg)
        self._send_json(HTTPStatus.OK, {"ok": True})

    def _handle_settings(self, body: dict[str, Any]) -> None:
        cfg = load_channels_config()
        padroes = cfg.setdefault("padroes", {})
        channel_name = body.get("channel")
        target_dict: dict[str, Any]
        channel_safe: str = ""

        if channel_name and str(channel_name).strip().lower() not in ("padroes", "global", "todos"):
            channel_safe = sanitize_channel_name(str(channel_name))
            found_entry = None
            for c in cfg.setdefault("canais", []):
                if isinstance(c, dict) and sanitize_channel_name(str(c.get("nome", ""))) == channel_safe:
                    found_entry = c
                    break
            if found_entry is None:
                found_entry = {"nome": channel_name}
                cfg["canais"].append(found_entry)
            target_dict = found_entry
            log_prefix = f"[{channel_safe}] "
        else:
            target_dict = padroes
            log_prefix = "[Padrão] "

        # --- Transcrição (Whisper) ---
        modo = body.get("modo_transcricao")
        if modo is not None:
            modo_norm = str(modo).strip().lower()
            if modo_norm in ("manual", "automatico", "desativado"):
                target_dict["modo_transcricao"] = modo_norm
                append_log("APP", f"{log_prefix}Modo de transcrição: {modo_norm}.", channel=channel_safe or None)
                if modo_norm == "automatico":
                    AUTO_TRANSCRIBE.wake()

        # --- Criação de Cortes (Clipes) ---
        modo_corte = body.get("modo_corte")
        if modo_corte is not None:
            modo_corte_norm = str(modo_corte).strip().lower()
            if modo_corte_norm in ("manual", "automatico", "desativado"):
                target_dict["modo_corte"] = modo_corte_norm
                target_dict["modo_analise"] = "automatico" if modo_corte_norm == "automatico" else "blocos"
                append_log("APP", f"{log_prefix}Criação de cortes: {modo_corte_norm}.", channel=channel_safe or None)
                if modo_corte_norm == "automatico":
                    AUTO_CLIP.wake()

        # --- Preparação de Lotes (Premiere) ---
        modo_lote = body.get("modo_lote")
        if modo_lote is not None:
            modo_lote_norm = str(modo_lote).strip().lower()
            if modo_lote_norm in ("manual", "automatico", "desativado"):
                target_dict["modo_lote"] = modo_lote_norm
                append_log("APP", f"{log_prefix}Preparação de lotes: {modo_lote_norm}.", channel=channel_safe or None)

        # --- Geração de XML (Premiere) ---
        modo_xml = body.get("modo_xml")
        if modo_xml is not None:
            modo_xml_norm = str(modo_xml).strip().lower()
            if modo_xml_norm in ("manual", "automatico"):
                target_dict["modo_xml"] = modo_xml_norm
                append_log("APP", f"{log_prefix}Geração de XML (Premiere): {modo_xml_norm}.", channel=channel_safe or None)
                if modo_xml_norm == "automatico":
                    AUTO_CLIP.wake()

        # Suporte legado para modo_analise
        modo_analise = body.get("modo_analise")
        if modo_analise is not None:
            modo_analise_norm = str(modo_analise).strip().lower()
            if modo_analise_norm in ("blocos", "automatico"):
                target_dict["modo_analise"] = modo_analise_norm
                target_dict["modo_corte"] = "automatico" if modo_analise_norm == "automatico" else "manual"
                append_log("APP", f"{log_prefix}Modo de análise: {modo_analise_norm}.", channel=channel_safe or None)

        # --- AI backend ---
        ai_backend = body.get("ai_backend")
        if ai_backend is not None:
            ai_backend_norm = str(ai_backend).strip().lower()
            if ai_backend_norm in ("desabilitado", "llamacpp", "api", "local", "local_custom"):
                target_dict["ai_backend"] = ai_backend_norm
                append_log("APP", f"{log_prefix}AI backend: {ai_backend_norm}.", channel=channel_safe or None)

        if body.get("whisper_model") is not None:
            wm = str(body["whisper_model"]).strip()
            if wm in ("auto", "small", "medium", "large-v3-turbo", "large-v3"):
                padroes["whisper_model"] = wm
                append_log("APP", f"Potência Whisper alterada para: {wm}")

        if body.get("whisper_device") is not None:
            wd = str(body["whisper_device"]).strip().lower()
            if wd in ("auto", "cuda", "cpu"):
                padroes["whisper_device"] = wd
                append_log("APP", f"Dispositivo Whisper alterado para: {wd}")

        if body.get("chat_capture_enabled") is not None:
            padroes["chat_capture_enabled"] = bool(body["chat_capture_enabled"])
            append_log(
                "APP",
                f"Captura de Chat Twitch: {'Ativada' if padroes['chat_capture_enabled'] else 'Desativada'}",
            )

        for key in ("ai_api_url", "ai_api_key", "ai_modelo", "ai_local_url"):
            if body.get(key) is not None:
                target_dict[key] = str(body[key]).strip()

        if body.get("auto_clip_min_score") is not None:
            score = int(body["auto_clip_min_score"])
            target_dict["auto_clip_min_score"] = max(0, min(100, score))

        if body.get("max_clips_por_bloco") is not None:
            max_c = max(1, min(15, int(body["max_clips_por_bloco"])))
            padroes["max_clips_por_bloco"] = max_c
            append_log("APP", f"Máximo de clipes por bloco: {max_c}")

        if body.get("duracao_corte_segundos") is not None:
            dur_c = max(10, min(120, int(body["duracao_corte_segundos"])))
            padroes["duracao_corte_segundos"] = dur_c
            append_log("APP", f"Duração padrão do corte: {dur_c}s")

        if body.get("ia_descarregar_minutos") is not None:
            mins = max(0, min(240, int(body["ia_descarregar_minutos"])))
            padroes["ia_descarregar_minutos"] = mins
            append_log("APP", "Descarregar Whisper e IA sem uso: " + (f"após {mins} min" if mins else "nunca"))

        if body.get("deletar_bloco_apos_clip") is not None:
            target_dict["deletar_bloco_apos_clip"] = bool(body["deletar_bloco_apos_clip"])
            append_log(
                "APP",
                f"{log_prefix}Excluir gravação após os clipes: {'Ativado' if target_dict['deletar_bloco_apos_clip'] else 'Desativado'}",
                channel=channel_safe or None,
            )

        # --- Pasta de canais / gravações (sempre global) ---
        if body.get("diretorio_canais") is not None:
            raw_dir = str(body["diretorio_canais"]).strip()
            if raw_dir and not Path(raw_dir).exists():
                try:
                    Path(raw_dir).mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"Não foi possível criar diretorio_canais: {exc}"},
                    )
                    return
            padroes["diretorio_canais"] = raw_dir
            append_log("APP", f"Diretório de canais: {raw_dir or '(canais/ no projeto)'}")

        # --- Pasta de saída de cortes ---
        if body.get("output_dir") is not None:
            raw_dir = str(body["output_dir"]).strip()
            if raw_dir and not Path(raw_dir).exists():
                try:
                    Path(raw_dir).mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    self._send_json(
                        HTTPStatus.BAD_REQUEST,
                        {"error": f"Não foi possível criar output_dir: {exc}"},
                    )
                    return
            target_dict["output_dir"] = raw_dir
            append_log("APP", f"{log_prefix}Pasta de saída: {raw_dir or '(padrão)'}", channel=channel_safe or None)

        # --- Gravação ---
        if body.get("duracao_bloco_minutos") is not None:
            target_dict["duracao_bloco_minutos"] = max(1, int(body["duracao_bloco_minutos"]))
        if body.get("qualidade") is not None:
            target_dict["qualidade"] = str(body["qualidade"]).strip() or DEFAULT_QUALITY

        if body.get("setup_complete") is not None:
            padroes["setup_complete"] = bool(body["setup_complete"])

        _save_channels_config(cfg)
        self._send_json(HTTPStatus.OK, {"ok": True, "target": channel_safe or "padroes"})

    def _handle_channels_delete(self, body: dict[str, Any]) -> None:
        nome = sanitize_channel_name(str(body.get("channel") or ""))
        if not nome:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Canal não informado."})
            return
        RECORDER_MGR.stop_channel(nome, wait_timeout=5.0)
        cfg = load_channels_config()
        cfg["canais"] = [
            c
            for c in cfg.get("canais", [])
            if isinstance(c, dict) and sanitize_channel_name(str(c.get("nome") or "")) != nome
        ]
        _save_channels_config(cfg)

        delete_files = bool(body.get("delete_files") or body.get("delete_folder"))
        if delete_files:
            canal_dir = get_canais_dir() / nome
            if canal_dir.exists():
                shutil.rmtree(canal_dir, ignore_errors=True)
                append_log("APP", f"Canal '{nome}' e seus arquivos apagados do disco.")
            else:
                append_log("APP", f"Canal '{nome}' removido de canais.json.")
        else:
            append_log("APP", f"Canal '{nome}' removido de canais.json (pastas preservadas).")

        self._send_json(HTTPStatus.OK, {"ok": True})

    def _handle_browse_folder(self) -> None:
        result_path = [""]

        def _ask() -> None:
            try:
                import tkinter as tk
                from tkinter import filedialog
                root = tk.Tk()
                root.withdraw()
                root.attributes("-topmost", True)
                selected = filedialog.askdirectory(title="Selecione a pasta")
                root.destroy()
                if selected:
                    result_path[0] = str(Path(selected).resolve())
                    return
            except ImportError:
                pass
            except Exception as exc:
                append_log("APP", f"Erro no seletor tkinter de pasta (usando fallback Win32): {exc}")

            # Pure-Win32 fallback when tkinter is absent in minimal builds
            try:
                from ctypes import wintypes

                class BROWSEINFOW(ctypes.Structure):
                    _fields_ = [
                        ("hwndOwner", wintypes.HWND),
                        ("pidlRoot", ctypes.c_void_p),
                        ("pszDisplayName", wintypes.LPWSTR),
                        ("lpszTitle", wintypes.LPCWSTR),
                        ("ulFlags", wintypes.UINT),
                        ("lpfn", ctypes.c_void_p),
                        ("lParam", wintypes.LPARAM),
                        ("iImage", ctypes.c_int),
                    ]

                shell32 = ctypes.windll.shell32
                ole32 = ctypes.windll.ole32
                ole32.CoInitialize(None)
                buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
                bi = BROWSEINFOW()
                bi.pszDisplayName = ctypes.cast(buf, wintypes.LPWSTR)
                bi.lpszTitle = "Selecione a pasta"
                bi.ulFlags = 0x0041  # BIF_NEWDIALOGSTYLE | BIF_RETURNONLYFSDIRS
                pidl = shell32.SHBrowseForFolderW(ctypes.byref(bi))
                if pidl:
                    path_buf = ctypes.create_unicode_buffer(wintypes.MAX_PATH)
                    if shell32.SHGetPathFromIDListW(pidl, path_buf):
                        result_path[0] = str(Path(path_buf.value).resolve())
                    ole32.CoTaskMemFree(pidl)
            except Exception as exc:
                append_log("APP", f"Erro no seletor de pasta Win32: {exc}")

        t = threading.Thread(target=_ask, daemon=True)
        t.start()
        t.join(timeout=60)
        self._send_json(HTTPStatus.OK, {"path": result_path[0]})

    def _handle_transcribe_queue(self, body: dict[str, Any]) -> None:
        channel = sanitize_channel_name(str(body.get("channel") or ""))
        files = body.get("files")
        if files and isinstance(files, list):
            # Processa arquivos específicos da fila
            ch_paths = ensure_channel_structure(channel) if channel else None
            fila_dir = ch_paths["02_para_processar"] if ch_paths else None
            target_paths: list[str] = []
            for f in files:
                p = (fila_dir / Path(f).name) if fila_dir else Path(f)
                if p.is_file():
                    target_paths.append(str(p))
            if not target_paths:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Nenhum arquivo selecionado válido encontrado na fila."})
                return
            args = ["--pre-transcrever", *target_paths]
            if channel:
                args = ["--canal", channel, *args]
        else:
            args = ["--canal", channel, "--pre-transcrever"] if channel else ["--todos", "--pre-transcrever"]

        ok, msg = JOB_MGR.start_job("transcrever", channel, "preparar_lote.py", args)
        if not ok:
            self._send_json(HTTPStatus.CONFLICT, {"error": msg})
            return
        append_log("APP", f"Transcrição manual da fila iniciada para '{channel or 'todos'}'.", channel=channel)
        self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})

    def _handle_analyze_clips(self, body: dict[str, Any]) -> None:
        channel = sanitize_channel_name(str(body.get("channel") or ""))
        if not channel:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe 'channel'."})
            return

        cancel_ev = threading.Event()
        ANALYZE_CANCEL_EVENTS[channel] = cancel_ev

        def _worker() -> None:
            append_log("AUTO-CLIP", f"Iniciando análise manual de cortes para '{channel}'...", channel=channel)
            # FFmpeg/análises consultam este Event e são interrompidos ao cancelar.
            set_thread_cancel_event(cancel_ev)
            try:
                from auto_clip import analyze_block, save_auto_markers
                from cortar_marcadores import _slugify
                from premiere_xml import probe_video

                cfg = load_channels_config()
                padroes = cfg.get("padroes", {})
                min_score = float(padroes.get("auto_clip_min_score", DEFAULT_AUTO_CLIP_SCORE))
                custom_output = str(padroes.get("output_dir", "")).strip()

                # Busca tag de jogo do canal (ou detecta ao vivo se auto)
                entry, _ = _find_channel_entry(channel)
                canal_jogo = str(entry.get("jogo") or "auto").strip().lower() if entry else "auto"
                canal_url = str(entry.get("url") or "") if entry else ""
                if canal_jogo in ("auto", "") and canal_url:
                    cat_info = detect_stream_category(canal_url)
                    resolved_jogo = cat_info.get("tag") or "geral"
                else:
                    resolved_jogo = canal_jogo

                ch_paths = ensure_channel_structure(channel)
                dir_fila = ch_paths["02_para_processar"]
                pre_dir = channel_subdir(dir_fila.parent, "transcricoes")
                if not dir_fila.exists():
                    append_log("AUTO-CLIP", f"Pasta 02_para_processar não encontrada em {channel}.", channel=channel)
                    return

                # Se veio lista específica de arquivos na requisição
                req_files = body.get("files")
                if req_files and isinstance(req_files, list):
                    mkv_files = [dir_fila / Path(f).name for f in req_files if (dir_fila / Path(f).name).is_file() and Path(f).suffix.lower() in VIDEO_EXTENSIONS]
                    is_from_lote = False
                else:
                    mkv_files = [p for p in sorted(dir_fila.iterdir()) if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS] if dir_fila.exists() else []
                    is_from_lote = False
                    if not mkv_files:
                        dir_proc = ch_paths["03_em_processamento"]
                        if dir_proc.exists():
                            for lote_folder in sorted(dir_proc.iterdir(), reverse=True):
                                if lote_folder.is_dir():
                                    l_files = [p for p in sorted(lote_folder.iterdir()) if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS]
                                    if l_files:
                                        mkv_files = l_files
                                        pre_dir = lote_folder / "transcricoes"
                                        is_from_lote = True
                                        append_log("AUTO-CLIP", f"Fila 02_para_processar vazia. Analisando {len(mkv_files)} vídeo(s) do lote '{lote_folder.name}'...", channel=channel)
                                        break

                if not mkv_files:
                    append_log("AUTO-CLIP", f"Nenhum vídeo na fila ou em lotes para {channel}.", channel=channel)
                    return

                ch_config = dict(padroes)
                if entry:
                    ch_config.update({k: v for k, v in entry.items() if v is not None})
                if str(ch_config.get("ai_backend", "")).strip().lower() == "llamacpp":
                    try:
                        from llama_manager import ensure_llama_server_running, is_llama_server_healthy

                        if not is_llama_server_healthy(timeout=1.0):
                            append_log("LLAMA", "Iniciando IA Local (llama.cpp) automaticamente...", channel=channel)
                            ensure_llama_server_running(on_progress=lambda m: append_log("LLAMA", m, channel=channel))
                    except Exception as llama_exc:
                        append_log("LLAMA", f"Aviso ao iniciar llama.cpp automaticamente: {llama_exc}", channel=channel)
                modo_tr = str(ch_config.get("modo_transcricao", "manual")).strip().lower()

                cortes_total = 0
                for mkv_path in mkv_files:
                    if cancel_ev.is_set():
                        append_log("AUTO-CLIP", f"Análise de cortes interrompida pelo usuário para '{channel}'.", channel=channel)
                        break

                    transcript_json = _resolve_transcript_json(mkv_path, pre_dir)
                    # Clipe sempre com transcrição, exceto se ela estiver desativada no canal.
                    if transcript_json is None and modo_tr != "desativado":
                        _run_pre_transcribe_sync(channel, mkv_path, cancel_ev=cancel_ev)
                        if cancel_ev.is_set():
                            append_log("AUTO-CLIP", f"Análise de cortes interrompida pelo usuário para '{channel}'.", channel=channel)
                            break
                        transcript_json = _resolve_transcript_json(mkv_path, pre_dir)

                    ai_mode = str(ch_config.get("ai_backend", "desabilitado")).strip().lower()
                    ai_tag = f" + IA ({ai_mode})" if ai_mode in ("llamacpp", "api", "local", "local_custom") else ""
                    if transcript_json is not None:
                        append_log("AUTO-CLIP", f"Analisando com Whisper + áudio + chat/cenas{ai_tag}: {mkv_path.name}...", channel=channel)
                    else:
                        motivo = "transcrição desativada" if modo_tr == "desativado" else "a transcrição falhou"
                        append_log("AUTO-CLIP", f"Analisando sem transcrição ({motivo}; áudio + chat/cenas): {mkv_path.name}...", channel=channel)

                    analysis = analyze_block(
                        channel,
                        mkv_path,
                        transcript_json,
                        ch_config,
                        jogo=resolved_jogo,
                    )
                    save_auto_markers(channel, mkv_path.stem, analysis)
                    score = float(analysis.get("score", 0.0))
                    momentos = analysis.get("momentos", [])
                    a_sc = analysis.get("audio_score")
                    t_sc = analysis.get("text_score")
                    ai_sc = analysis.get("ai_score")
                    score_parts = [
                        f"áudio {a_sc:.0f}" if isinstance(a_sc, (int, float)) else None,
                        f"texto {t_sc:.0f}" if isinstance(t_sc, (int, float)) else None,
                        f"IA {ai_sc}" if ai_sc is not None else None,
                    ]
                    detail_txt = " | ".join(p for p in score_parts if p)
                    detail_suffix = f" ({detail_txt})" if detail_txt else ""
                    append_log("AUTO-CLIP", f"[{channel}] {mkv_path.name}: Score {score:.0f}/100{detail_suffix} | {len(momentos)} momentos", channel=channel)

                    if cancel_ev.is_set():
                        break

                    # Extrai clips se ha momentos detectados, independente do score global.
                    # Ordena por score para pegar os melhores primeiro.
                    best_m_score = max((float(m.get("score", 0)) for m in momentos), default=0.0)
                    if momentos and best_m_score >= min_score / 2:
                        out_base = block_clips_dir(channel, mkv_path.stem)
                        out_base.mkdir(parents=True, exist_ok=True)

                        cortes_bloco = 0
                        try:
                            dur_video = float(probe_video(mkv_path)["duration"])
                            max_clips = max(1, min(15, int((entry or {}).get("max_clips_por_bloco") or padroes.get("max_clips_por_bloco", 5))))
                            clip_dur = max(10.0, min(120.0, float((entry or {}).get("duracao_corte_segundos") or padroes.get("duracao_corte_segundos", 30))))
                            min_dist = max(25.0, clip_dur * 0.9)
                            top_momentos = select_top_momentos(
                                momentos,
                                max_clips=max_clips,
                                min_distance_sec=min_dist,
                                dur_video=dur_video,
                            )
                            jobs: list[tuple[Path, float, float]] = []
                            for idx, m in enumerate(top_momentos, start=1):
                                center = float(m.get("segundo", 0))
                                inicio, dur_corte = _compute_clip_window(center, dur_video, clip_dur)
                                if dur_corte <= 2.0:
                                    continue
                                desc = str(m.get("descricao") or f"momento_{idx}")
                                slug = _slugify(desc, max_len=36)
                                jobs.append((out_base / f"{idx:02d}_{slug}_{int(center)}s.mp4", inicio, dur_corte))

                            def _clip_ok(clip_file: Path, inicio: float, dur_corte: float) -> None:
                                nonlocal cortes_total, cortes_bloco
                                # Resolve transcript at cut time — file may have moved to a batch folder
                                srt_ok = _write_clip_srt(mkv_path, pre_dir, inicio, dur_corte, clip_file)
                                lbl = "★ Clip e legenda (.srt) salvos" if srt_ok else ("★ Clip salvo (sem fala no trecho)" if _resolve_transcript_json(mkv_path, pre_dir) else "★ Clip salvo (sem transcrição)")
                                append_log("AUTO-CLIP", f"{lbl}: {clip_file.name}", channel=channel)
                                cortes_total += 1
                                cortes_bloco += 1

                            _extract_clips(mkv_path, jobs, channel, _clip_ok, cancel_ev=cancel_ev)

                            deletar_bloco = bool((entry or {}).get("deletar_bloco_apos_clip", False))
                            if deletar_bloco and cortes_bloco > 0 and not is_from_lote and not cancel_ev.is_set():
                                try:
                                    mkv_path.unlink(missing_ok=True)
                                    append_log("AUTO-CLIP", f"Gravação removida após os clipes para economizar espaço: {mkv_path.name}", channel=channel)
                                except Exception as del_err:
                                    append_log("AUTO-CLIP", f"Aviso ao remover bloco da fila: {del_err}", channel=channel)
                        except TaskCancelled:
                            raise
                        except Exception as exc:
                            append_log("AUTO-CLIP", f"Erro ao cortar clip: {exc}", channel=channel)

                if not cancel_ev.is_set():
                    append_log("AUTO-CLIP", f"Finalizada análise de {channel}. Total de {cortes_total} clip(s) extraído(s).", channel=channel)
                else:
                    append_log("AUTO-CLIP", f"[AVISO] Geração de cortes cancelada pelo usuário ({cortes_total} clip(s) já salvos).", channel=channel)
            except TaskCancelled:
                append_log("AUTO-CLIP", "[AVISO] Geração de cortes cancelada pelo usuário.", channel=channel)
            except Exception as exc:
                append_log("AUTO-CLIP", f"Erro na análise de cortes: {exc}", channel=channel)
            finally:
                set_thread_cancel_event(None)
                ANALYZE_CANCEL_EVENTS.pop(channel, None)

        threading.Thread(target=_worker, daemon=True, name="manual-clip-analysis").start()
        self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Análise de cortes iniciada para '{channel}'."})

    def _handle_clip_moment(self, body: dict[str, Any]) -> None:
        """Corta um único momento detectado (botão "Clipar" em Momentos detectados)."""
        channel = sanitize_channel_name(str(body.get("channel") or ""))
        stem = Path(str(body.get("stem") or "")).stem
        try:
            center = max(0.0, float(body.get("segundo")))
        except (TypeError, ValueError):
            center = -1.0
        if not channel or not stem or center < 0:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe 'channel', 'stem' e 'segundo'."})
            return
        if channel in ANALYZE_CANCEL_EVENTS:
            self._send_json(HTTPStatus.CONFLICT, {"error": "Já existe uma geração de cortes em andamento neste canal."})
            return

        ch_paths = ensure_channel_structure(channel)
        src: Path | None = None
        for key in ("02_para_processar", "03_em_processamento", "04_para_edicao"):
            base = ch_paths[key]
            if not base.exists():
                continue
            for cand in base.rglob(f"{stem}.*"):
                if cand.is_file() and cand.suffix.lower() in VIDEO_EXTENSIONS:
                    src = cand
                    break
            if src:
                break
        if src is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Vídeo original do bloco '{stem}' não foi encontrado (pode ter sido apagado)."})
            return

        descricao = str(body.get("descricao") or "").strip()
        cancel_ev = threading.Event()
        ANALYZE_CANCEL_EVENTS[channel] = cancel_ev

        def _worker() -> None:
            set_thread_cancel_event(cancel_ev)
            try:
                from cortar_marcadores import _cortar_trecho, _slugify
                from premiere_xml import probe_video

                entry, cfg = _find_channel_entry(channel)
                padroes = cfg.get("padroes", {})
                out_base = block_clips_dir(channel, stem)
                out_base.mkdir(parents=True, exist_ok=True)

                clip_dur = max(10.0, min(120.0, float((entry or {}).get("duracao_corte_segundos") or padroes.get("duracao_corte_segundos", 30))))
                dur_video = float(probe_video(src)["duration"])
                inicio, dur_corte = _compute_clip_window(center, dur_video, clip_dur)
                if dur_corte <= 2.0:
                    append_log("AUTO-CLIP", f"Momento em {format_mmss(center)} fora da duração do vídeo.", channel=channel)
                    return
                idx = len(list(out_base.glob("*.mp4"))) + 1
                slug = _slugify(descricao or f"momento_{int(center)}s", max_len=36)
                clip_file = out_base / f"{idx:02d}_{slug}_{int(center)}s.mp4"
                pre_dir = (src.parent / "transcricoes") if src.parent.parent in (ch_paths["03_em_processamento"], ch_paths["04_para_edicao"]) else ch_paths["transcricoes"]
                ch_cfg = dict(padroes)
                ch_cfg.update({k: v for k, v in (entry or {}).items() if v is not None})
                modo_tr = str(ch_cfg.get("modo_transcricao", "manual")).strip().lower()
                if modo_tr != "desativado" and _resolve_transcript_json(src, pre_dir) is None:
                    _run_pre_transcribe_sync(channel, src, cancel_ev=cancel_ev)
                    if cancel_ev.is_set():
                        raise TaskCancelled()
                append_log("AUTO-CLIP", f"Clipando momento {format_mmss(center)} de {src.name}...", channel=channel)
                _cortar_trecho(src, clip_file, inicio, dur_corte, modo_copia=False, encoder="auto", channel=channel)
                srt_ok = _write_clip_srt(src, pre_dir, inicio, dur_corte, clip_file)
                lbl = "★ Clip e legenda (.srt) salvos" if srt_ok else ("★ Clip salvo (sem fala no trecho)" if _resolve_transcript_json(src, pre_dir) else "★ Clip salvo (sem transcrição)")
                append_log("AUTO-CLIP", f"{lbl}: {clip_file.name}", channel=channel)
            except TaskCancelled:
                append_log("AUTO-CLIP", "[AVISO] Corte do momento cancelado pelo usuário.", channel=channel)
            except Exception as exc:
                append_log("AUTO-CLIP", f"Erro ao clipar momento: {exc}", channel=channel)
            finally:
                set_thread_cancel_event(None)
                ANALYZE_CANCEL_EVENTS.pop(channel, None)

        threading.Thread(target=_worker, daemon=True, name="clip-moment").start()
        self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Clipando momento {format_mmss(center)}..."})

    def _handle_record_start(self, body: dict[str, Any]) -> None:
        if body.get("all"):
            started, msgs = RECORDER_MGR.start_all_active()
            if started == 0:
                self._send_json(
                    HTTPStatus.BAD_REQUEST,
                    {"error": "Nenhum canal ativo válido pronto para gravar. Verifique canais.json.", "messages": msgs},
                )
                return
            self._send_json(HTTPStatus.OK, {"ok": True, "started": started, "messages": msgs})
            return

        channel = sanitize_channel_name(str(body.get("channel") or ""))
        entry, cfg = _find_channel_entry(channel)
        if not entry:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": f"Canal '{channel}' não está cadastrado em canais.json."},
            )
            return
        ok, msg = RECORDER_MGR.start_channel(entry, cfg.get("padroes", {}))
        status = HTTPStatus.OK if ok else HTTPStatus.BAD_REQUEST
        self._send_json(status, {"ok": ok, "message": msg} if ok else {"error": msg})

    def _handle_record_stop(self, body: dict[str, Any]) -> None:
        if body.get("all"):
            stopped = RECORDER_MGR.stop_all()
            self._send_json(HTTPStatus.OK, {"ok": True, "stopped": stopped})
            return
        channel = sanitize_channel_name(str(body.get("channel") or ""))
        stopped = RECORDER_MGR.stop_channel(channel)
        self._send_json(HTTPStatus.OK, {"ok": True, "stopped": stopped})

    def _handle_prepare(self, body: dict[str, Any]) -> None:
        args: list[str] = []
        target_label = ""
        if body.get("all"):
            args.append("--todos")
        else:
            channel = sanitize_channel_name(str(body.get("channel") or ""))
            if not channel:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe 'channel' ou 'all'."})
                return
            args.extend(["--canal", channel])
            target_label = channel

        if body.get("intervalo_frames"):
            args.extend(["--intervalo-frames", str(int(body["intervalo_frames"]))])
        if body.get("sem_whisper"):
            args.append("--sem-whisper")
        if body.get("sem_frames"):
            args.append("--sem-frames")

        files = body.get("files")
        if files and isinstance(files, list):
            target_filenames = [Path(f).name for f in files if str(f).strip()]
            if target_filenames:
                args.extend(["--arquivos", *target_filenames])

        ok, msg = JOB_MGR.start_job("preparar", target_label, "preparar_lote.py", args)
        if not ok:
            self._send_json(HTTPStatus.CONFLICT, {"error": msg})
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})

    def _handle_finalize(self, body: dict[str, Any]) -> None:
        args: list[str] = []
        channel = sanitize_channel_name(str(body.get("channel") or ""))
        lote = str(body.get("lote") or "").strip()
        if channel:
            args.extend(["--canal", channel])
        else:
            args.append("--todos")
        if lote:
            args.extend(["--lote", lote])
        if body.get("xml_por_bloco"):
            args.append("--xml-por-bloco")

        ok, msg = JOB_MGR.start_job("finalizar", channel, "finalizar_lote.py", args)
        if not ok:
            self._send_json(HTTPStatus.CONFLICT, {"error": msg})
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})

    def _handle_lote_auto_analyze(self, body: dict[str, Any]) -> None:
        channel = sanitize_channel_name(str(body.get("channel") or ""))
        lote = str(body.get("lote") or "").strip()
        if not channel or not lote:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe 'channel' e 'lote'."})
            return
        ok, msg = trigger_lote_ai_and_xml(channel, lote)
        if not ok:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": msg})
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})

    # ---------- Gravações (lista principal) e timelines ----------

    def _channel_busy_reason(self, channel: str) -> str:
        job = JOB_MGR.snapshot()
        if job.get("running") and job.get("channel") == channel:
            return f"Aguarde a tarefa em andamento ({job.get('kind')})."
        if channel in ANALYZE_CANCEL_EVENTS:
            return "Aguarde a geração de cortes terminar."
        if channel in _TIMELINE_CHAIN or any(k.startswith(f"{channel}/") for k in _ACTIVE_LOTE_ANALYSES):
            return "Aguarde a geração da timeline terminar."
        return ""

    def _handle_recordings_timeline(self, body: dict[str, Any]) -> None:
        """Botão "XML": prepara um lote com as gravações escolhidas e já chama a IA + XML."""
        channel = sanitize_channel_name(str(body.get("channel") or ""))
        files = [Path(str(f)).name for f in (body.get("files") or []) if str(f).strip()]
        if not channel or not files:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe 'channel' e 'files'."})
            return
        fila = ensure_channel_structure(channel)["02_para_processar"]
        files = [f for f in files if (fila / f).is_file() and Path(f).suffix.lower() in VIDEO_EXTENSIONS]
        if not files:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Gravação não encontrada (ela pode já ter virado timeline)."})
            return
        if channel in _TIMELINE_CHAIN:
            self._send_json(HTTPStatus.CONFLICT, {"error": "Já existe uma timeline sendo gerada neste canal."})
            return
        ok, msg = JOB_MGR.start_job(
            "preparar", channel, "preparar_lote.py", ["--canal", channel, "--sem-frames", "--arquivos", *files]
        )
        if not ok:
            self._send_json(HTTPStatus.CONFLICT, {"error": msg})
            return

        cancel_ev = threading.Event()
        TIMELINE_CANCEL_EVENTS[channel] = cancel_ev
        _TIMELINE_CHAIN[channel] = list(files)
        append_log("LOTE", f"Gerando timeline com IA de {len(files)} gravação(ões): {', '.join(files)}", channel=channel)

        def _chain() -> None:
            lote_id = ""
            try:
                time.sleep(0.5)
                while JOB_MGR.snapshot().get("running"):
                    if cancel_ev.wait(0.5) and JOB_MGR.snapshot().get("kind") == "preparar":
                        JOB_MGR.cancel_job()
                if cancel_ev.is_set():
                    append_log("LOTE", "[AVISO] Geração da timeline cancelada antes da análise da IA.", channel=channel)
                    return
                snap = JOB_MGR.snapshot()
                dir_proc = ensure_channel_structure(channel)["03_em_processamento"]
                for lote_dir in sorted(dir_proc.iterdir(), reverse=True) if dir_proc.exists() else []:
                    if lote_dir.is_dir() and (lote_dir / files[0]).exists() and not (lote_dir / "decisao_lote.json").exists():
                        lote_id = lote_dir.name
                        break
                if not lote_id:
                    append_log("LOTE", f"Não foi possível preparar o lote (código {snap.get('last_exit_code')}). Veja o log acima.", channel=channel)
                    return
                if snap.get("last_exit_code") not in (0, None):
                    append_log(
                        "LOTE",
                        "[AVISO] O preparo do lote falhou (veja o erro acima). Ele ficou em Prontos p/ edição "
                        "aguardando a IA: use Gerar XML para tentar de novo ou Voltar para gravações.",
                        channel=channel,
                    )
                    return
                ok_t, msg_t = trigger_lote_ai_and_xml(channel, lote_id)
                if not ok_t:
                    append_log("LOTE", msg_t, channel=channel)
            except Exception as exc:
                append_log("LOTE", f"Erro ao gerar a timeline: {exc}", channel=channel)
            finally:
                _TIMELINE_CHAIN.pop(channel, None)
                if not any(k.startswith(f"{channel}/") for k in _ACTIVE_LOTE_ANALYSES):
                    TIMELINE_CANCEL_EVENTS.pop(channel, None)

        threading.Thread(target=_chain, daemon=True, name=f"timeline-chain-{channel}").start()
        self._send_json(HTTPStatus.OK, {"ok": True, "message": "Gerando a timeline com IA..."})

    def _handle_recording_action(self, body: dict[str, Any]) -> None:
        channel = sanitize_channel_name(str(body.get("channel") or ""))
        name = Path(str(body.get("file") or "")).name
        action = str(body.get("action") or "").strip().lower()
        if not channel or not name or not action:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe 'channel', 'file' e 'action'."})
            return
        paths = ensure_channel_structure(channel)
        fila = paths["02_para_processar"]
        video = fila / name
        if not video.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Gravação não encontrada."})
            return
        stem = video.stem
        # Transcrição: .json interno em _sistema/transcricoes e .srt ao lado do vídeo.
        pre_json, pre_srt = pre_transcription_paths(paths["root"], stem)
        sidecars = [pre_json, pre_srt, fila / f"{stem}.chat.jsonl"]

        if action in ("open", "open_srt"):
            target = video if action == "open" else pre_srt
            if not target.exists():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Esta gravação ainda não foi transcrita."})
                return
            try:
                os.startfile(str(target))  # type: ignore[attr-defined]
            except Exception as exc:
                self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})
                return
            self._send_json(HTTPStatus.OK, {"ok": True})
            return

        busy = self._channel_busy_reason(channel)
        if not busy and AUTO_CLIP.current_file == str(video):
            busy = "O corte automático está processando esta gravação. Aguarde terminar."
        if busy:
            self._send_json(HTTPStatus.CONFLICT, {"error": busy})
            return

        def _rm(p: Path) -> None:
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

        if action == "reset_transcription":
            _rm(pre_json)
            _rm(pre_srt)
            append_log("APP", f"Transcrição de {name} apagada para refazer.", channel=channel)
        elif action == "reset_clips":
            removed = 0
            for d in block_clip_dirs_for_stem(channel, stem):
                if not d.is_dir():
                    continue
                for f in list(d.iterdir()):
                    if f.is_file() and (f.suffix.lower() in (".mp4", ".srt", ".vtt") or f.name == BLOCK_ANALYSIS_FILENAME or f.name.endswith(".meta.json")):
                        _rm(f)
                        removed += 1
                try:
                    d.rmdir()
                except OSError:
                    pass
            legacy = find_block_analysis(channel, stem)
            if legacy is not None:
                _rm(legacy)
            append_log("APP", f"Cortes de {name} apagados para refazer ({removed} arquivo(s)).", channel=channel)
        elif action == "discard":
            dest = paths["06_arquivo_descartados"] / "gravacoes"
            dest.mkdir(parents=True, exist_ok=True)
            shutil.move(str(video), str(dest / name))
            for src in sidecars:
                if src.exists():
                    shutil.move(str(src), str(dest / src.name))
            append_log("APP", f"Gravação {name} movida para descartados.", channel=channel)
        elif action == "delete":
            # Apaga o vídeo primeiro: se ele estiver aberto (FFmpeg/Whisper lendo), avisa
            # em vez de dizer "excluída" e deixar o vídeo sem transcrição na pasta.
            try:
                video.unlink(missing_ok=True)
            except OSError:
                pass
            if video.exists():
                self._send_json(
                    HTTPStatus.CONFLICT,
                    {"error": "Não foi possível excluir: o vídeo está em uso (provavelmente pelo corte automático). Tente de novo em instantes."},
                )
                return
            for src in sidecars:
                _rm(src)
            append_log("APP", f"Gravação {name} excluída.", channel=channel)
        else:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Ação desconhecida: {action}"})
            return
        self._send_json(HTTPStatus.OK, {"ok": True})

    def _handle_lote_action(self, body: dict[str, Any]) -> None:
        channel = sanitize_channel_name(str(body.get("channel") or ""))
        lote = Path(str(body.get("lote") or "")).name
        action = str(body.get("action") or "").strip().lower()
        if not channel or not lote or not action:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe 'channel', 'lote' e 'action'."})
            return
        paths = ensure_channel_structure(channel)
        lote_dir = paths["04_para_edicao"] / lote
        stage = "04"
        if not lote_dir.is_dir():
            lote_dir = paths["03_em_processamento"] / lote
            stage = "03"
        if not lote_dir.is_dir():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Timeline não encontrada."})
            return

        if action == "open_resumo":
            resumo = lote_dir / "resumo_lote.md"
            if not resumo.exists():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Este lote ainda não tem resumo da IA."})
                return
            os.startfile(str(resumo))  # type: ignore[attr-defined]
            self._send_json(HTTPStatus.OK, {"ok": True})
            return
        if action == "subtitle":
            if stage != "04":
                self._send_json(HTTPStatus.CONFLICT, {"error": "A legenda fica disponível quando a timeline estiver pronta."})
                return
            from finalizar_lote import exportar_timeline_lote

            res = exportar_timeline_lote(channel, lote, "srt")
            append_log("EXPORT", f"Legenda da timeline gerada para '{lote}': {Path(res['path']).name}", channel=channel)
            open_folder_foreground(lote_dir)
            self._send_json(HTTPStatus.OK, res)
            return

        lote_key = f"{channel}/{lote}"
        job = JOB_MGR.snapshot()
        if lote_key in _ACTIVE_LOTE_ANALYSES or (job.get("running") and job.get("channel") == channel and job.get("kind") in ("finalizar", "preparar", "preparar-lote", "cortar")):
            self._send_json(HTTPStatus.CONFLICT, {"error": "Aguarde a tarefa deste lote terminar."})
            return

        if action == "revert":
            fila = paths["02_para_processar"]
            pre_dir = channel_subdir(fila.parent, "transcricoes")
            pre_dir.mkdir(parents=True, exist_ok=True)
            videos = _videos_of(lote_dir)
            conflicts = [v.name for v in videos if (fila / v.name).exists()]
            if conflicts:
                self._send_json(HTTPStatus.CONFLICT, {"error": f"Já existe na lista de gravações: {', '.join(conflicts)}"})
                return
            tr_dirs = [lote_dir / "transcricoes", paths["_historico_lotes"] / lote / "transcricoes", lote_dir]
            for v in videos:
                shutil.move(str(v), str(fila / v.name))
                chat = lote_dir / f"{v.stem}.chat.jsonl"
                if chat.exists() and not (fila / chat.name).exists():
                    shutil.move(str(chat), str(fila / chat.name))
                for ext in (".json", ".srt"):
                    # .json volta para _sistema/transcricoes e o .srt para o lado do vídeo.
                    dst = (pre_dir / f"{v.stem}{ext}") if ext == ".json" else (fila / f"{v.stem}{ext}")
                    if dst.exists():
                        continue
                    for td in tr_dirs:
                        src = td / f"{v.stem}{ext}"
                        if src.exists():
                            shutil.copy2(str(src), str(dst))
                            break
            shutil.rmtree(lote_dir, ignore_errors=True)
            append_log("APP", f"Lote '{lote}' desfeito: {len(videos)} gravação(ões) de volta à lista.", channel=channel)
            self._send_json(HTTPStatus.OK, {"ok": True, "videos": len(videos)})
            return
        if action == "delete":
            shutil.rmtree(lote_dir, ignore_errors=True)
            append_log("APP", f"Timeline '{lote}' excluída (pasta e vídeos do lote).", channel=channel)
            self._send_json(HTTPStatus.OK, {"ok": True})
            return
        self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Ação desconhecida: {action}"})

    def _handle_cut(self, body: dict[str, Any]) -> None:
        channel = sanitize_channel_name(str(body.get("channel") or ""))
        lote = str(body.get("lote") or "").strip()
        if not channel or not lote:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe 'channel' e 'lote'."})
            return
        args = ["--canal", channel, "--lote", lote]
        if body.get("folga") is not None:
            args.extend(["--folga", str(float(body["folga"]))])
        if body.get("copia"):
            args.append("--copia")

        ok, msg = JOB_MGR.start_job("cortar", channel, "cortar_marcadores.py", args)
        if not ok:
            self._send_json(HTTPStatus.CONFLICT, {"error": msg})
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "message": msg})

    def _handle_save_estado(self, body: dict[str, Any]) -> None:
        channel = sanitize_channel_name(str(body.get("channel") or ""))
        content = str(body.get("content") or "")
        if not channel:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Canal não informado."})
            return
        paths = ensure_channel_structure(channel)
        paths["estado_live"].write_text(content, encoding="utf-8")
        append_log(channel, "estado_live.md atualizado manualmente pelo App.", channel=channel)
        self._send_json(HTTPStatus.OK, {"ok": True})

    def _handle_markers_add(self, body: dict[str, Any]) -> None:
        raw_ch = str(body.get("channel") or "").strip()
        if not raw_ch:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Canal não informado."})
            return
        channel = sanitize_channel_name(raw_ch)
        pos = RECORDER_MGR.get_current_position(channel)
        if pos is None:
            self._send_json(
                HTTPStatus.BAD_REQUEST,
                {"error": "Aguarde o bloco começar a gravar para marcar um ponto."},
            )
            return

        nota = str(body.get("nota") or "").strip()
        retrocesso = float(body.get("retrocesso_seg") or 0.0)
        seg = max(0.0, round(float(pos["segundo"]) - retrocesso, 2))
        item = {
            "id": f"m_{datetime.now().strftime('%Y%m%d_%H%M%S_%f')[:19]}",
            "criado_em": datetime.now().isoformat(timespec="seconds"),
            "arquivo": pos["arquivo"],
            "segundo": seg,
            "nota": nota,
        }
        markers = load_manual_markers(channel)
        markers.append(item)
        save_manual_markers(channel, markers)

        append_log(
            channel,
            f"★ Marcador manual em {format_mmss(seg)} ({pos['arquivo']})"
            + (f" — {nota}" if nota else ""),
            channel=channel,
        )
        self._send_json(HTTPStatus.OK, {"ok": True, "marker": item})

    def _handle_markers_delete(self, body: dict[str, Any]) -> None:
        raw_ch = str(body.get("channel") or "").strip()
        marker_id = str(body.get("id") or "").strip()
        if not raw_ch or not marker_id:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe 'channel' e 'id'."})
            return
        channel = sanitize_channel_name(raw_ch)
        markers = load_manual_markers(channel)
        restantes = [m for m in markers if str(m.get("id") or "") != marker_id]
        save_manual_markers(channel, restantes)
        self._send_json(HTTPStatus.OK, {"ok": True})

    def _handle_open_folder(self, body: dict[str, Any]) -> None:
        raw_path = str(body.get("path") or "").strip()
        if not raw_path:
            channel = body.get("channel")
            subdir = body.get("subdir")
            if channel:
                safe = sanitize_channel_name(str(channel))
                paths = ensure_channel_structure(safe)
                if subdir and subdir in paths:
                    target = paths[subdir]
                elif subdir:
                    # Aceita "chave/resto" (ex.: "04_para_edicao/<lote>") e traduz para a pasta real.
                    target = resolve_channel_subpath(paths["root"], str(subdir))
                else:
                    target = paths["root"]
            else:
                target = DATA_ROOT
        else:
            target = Path(raw_path)

        safe_target = _validate_safe_project_path(str(target))
        open_folder_foreground(safe_target)
        self._send_json(HTTPStatus.OK, {"ok": True, "path": str(safe_target)})

    def _handle_open_browser(self) -> None:
        url = f"http://127.0.0.1:{PORT}"
        try:
            if hasattr(os, "startfile"):
                os.startfile(url)
            else:
                import webbrowser
                webbrowser.open(url)
            self._send_json(HTTPStatus.OK, {"ok": True, "url": url})
        except Exception as exc:
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": str(exc)})

    def _handle_llamacpp_setup(self) -> None:
        from llama_manager import start_llamacpp_setup_async

        started = start_llamacpp_setup_async(on_progress=lambda msg: append_log("LLAMA", msg))
        msg = (
            "Instalação do llama.cpp iniciada em segundo plano. Acompanhe no console."
            if started
            else "Instalação do llama.cpp já está em andamento."
        )
        self._send_json(HTTPStatus.OK, {"ok": True, "started": started, "message": msg})

    def _handle_ollama_status(self) -> None:
        cfg = load_channels_config()
        local_url = str(cfg.get("padroes", {}).get("ai_local_url") or "http://localhost:11434").rstrip("/")
        running = False
        models: list[str] = []
        has_gemma = False

        try:
            req = urllib.request.Request(f"{local_url}/api/tags", headers={"User-Agent": "AutoClipStream"})
            with urllib.request.urlopen(req, timeout=1.8) as resp:
                if resp.status == 200:
                    data = json.loads(resp.read().decode("utf-8"))
                    running = True
                    models = [str(m.get("name", "")) for m in data.get("models", []) if isinstance(m, dict)]
                    has_gemma = any("gemma" in m.lower() for m in models)
        except Exception:
            running = False

        installed = (shutil.which("ollama") is not None) or (shutil.which("ollama.exe") is not None)
        self._send_json(HTTPStatus.OK, {
            "installed": installed,
            "running": running,
            "models": models,
            "has_gemma": has_gemma,
            "url": local_url,
        })

    def _handle_ollama_pull(self, body: dict[str, Any]) -> None:
        model_name = str(body.get("model") or "gemma3:4b").strip()
        cfg = load_channels_config()
        local_url = str(cfg.get("padroes", {}).get("ai_local_url") or "http://localhost:11434").rstrip("/")

        def _pull_worker() -> None:
            append_log("OLLAMA", f"Iniciando download do modelo '{model_name}'...")
            try:
                payload = json.dumps({"name": model_name, "stream": True}).encode("utf-8")
                req = urllib.request.Request(
                    f"{local_url}/api/pull",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(req, timeout=1800) as resp:
                    last_pct = -1
                    for raw_line in resp:
                        if not raw_line:
                            continue
                        try:
                            chunk = json.loads(raw_line.decode("utf-8"))
                            status = chunk.get("status", "")
                            total = chunk.get("total", 0)
                            completed = chunk.get("completed", 0)
                            if total > 0 and completed > 0:
                                pct = int((completed / total) * 100)
                                if pct >= last_pct + 10 or pct == 100:
                                    last_pct = pct
                                    bar_len = 10
                                    filled = int(bar_len * completed / total)
                                    bar = "█" * filled + "░" * (bar_len - filled)
                                    mb_done = completed / (1024 * 1024)
                                    mb_total = total / (1024 * 1024)
                                    append_log("OLLAMA", f"[{bar}] {pct}% ({mb_done:.0f}MB / {mb_total:.0f}MB) — {status}")
                            elif status:
                                append_log("OLLAMA", f"Status: {status}")
                        except Exception:
                            pass
                append_log("OLLAMA", f"Modelo '{model_name}' pronto para uso!")
                return
            except Exception as exc:
                append_log("OLLAMA", f"Tentando download via CLI local ({exc})...")

            ollama_bin = shutil.which("ollama") or "ollama"
            try:
                proc = subprocess.run(
                    [ollama_bin, "pull", model_name],
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=SUBPROCESS_FLAGS,
                )
                if proc.returncode == 0:
                    append_log("OLLAMA", f"Modelo '{model_name}' baixado com sucesso via CLI!")
                else:
                    append_log("OLLAMA", f"Falha no download via CLI: {proc.stderr[:150]}")
            except Exception as exc:
                append_log("OLLAMA", f"Erro ao baixar modelo '{model_name}': {exc}")

        threading.Thread(target=_pull_worker, daemon=True, name="ollama-pull").start()
        self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Download de '{model_name}' iniciado em segundo plano."})

    def _handle_ollama_install(self) -> None:
        def _install_worker() -> None:
            append_log("OLLAMA", "Instalação silenciosa do Ollama iniciada via winget...")
            try:
                cmd = [
                    "winget", "install", "-e", "--id", "Ollama.Ollama",
                    "--accept-source-agreements", "--accept-package-agreements",
                    "--silent", "--disable-interactivity"
                ]
                proc = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.STDOUT,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    creationflags=SUBPROCESS_FLAGS,
                )
                if proc.stdout:
                    for line in proc.stdout:
                        line_str = line.strip()
                        if line_str and ("%" in line_str or "Baixando" in line_str or "Instalando" in line_str or "Encontrado" in line_str):
                            append_log("OLLAMA", line_str)
                proc.wait()
                if proc.returncode == 0:
                    append_log("OLLAMA", "Ollama instalado com sucesso! Serviço disponível em http://localhost:11434")
                else:
                    append_log("OLLAMA", f"Winget finalizado com código {proc.returncode}")
            except Exception as exc:
                append_log("OLLAMA", f"Erro no instalador: {exc}")

        threading.Thread(target=_install_worker, daemon=True, name="ollama-install").start()
        self._send_json(HTTPStatus.OK, {"ok": True, "message": "Instalação silenciosa do Ollama disparada via winget."})

    def _handle_job_cancel(self, body: dict[str, Any]) -> None:
        channel = sanitize_channel_name(str(body.get("channel") or ""))
        cancelled_any = False
        msgs: list[str] = []

        # Cancela processo subprocess gerenciado por JOB_MGR
        if JOB_MGR.snapshot().get("running"):
            ok, msg = JOB_MGR.cancel_job()
            if ok:
                cancelled_any = True
                msgs.append(msg)

        # Cancela event de análise manual de cortes se ativo
        targets = [channel] if channel in ANALYZE_CANCEL_EVENTS else ([] if channel else list(ANALYZE_CANCEL_EVENTS))
        for ch in targets:
            ev = ANALYZE_CANCEL_EVENTS.get(ch)
            if ev is None:
                continue
            ev.set()
            cancelled_any = True
            append_log("AUTO-CLIP", "⛔ Cancelamento solicitado pelo usuário. Interrompendo a geração de cortes...", channel=ch)
        if targets and cancelled_any:
            msgs.append("Cancelando a geração de cortes...")

        # Cancela a geração de timeline (botão XML: preparo encadeado + análise da IA)
        tl_targets = [channel] if channel in TIMELINE_CANCEL_EVENTS else ([] if channel else list(TIMELINE_CANCEL_EVENTS))
        for ch in tl_targets:
            ev = TIMELINE_CANCEL_EVENTS.get(ch)
            if ev is None or ev.is_set():
                continue
            ev.set()
            cancelled_any = True
            append_log("LOTE", "⛔ Cancelamento solicitado pelo usuário. Interrompendo a geração da timeline...", channel=ch)
            msgs.append("Cancelando a geração da timeline...")

        if cancelled_any:
            self._send_json(HTTPStatus.OK, {"ok": True, "message": " | ".join(msgs)})
        else:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Nenhuma tarefa em execução para cancelar."})

    def _handle_set_channel_jogo(self, body: dict[str, Any]) -> None:
        channel = sanitize_channel_name(str(body.get("channel") or ""))
        jogo = str(body.get("jogo") or "").strip().lower()
        if not channel:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe 'channel'."})
            return

        cfg = load_channels_config()
        canais = cfg.setdefault("canais", [])
        found = False
        for c in canais:
            if sanitize_channel_name(c.get("nome", "")) == channel:
                c["jogo"] = jogo
                found = True
                break

        if not found:
            self._send_json(HTTPStatus.NOT_FOUND, {"error": f"Canal '{channel}' não encontrado em canais.json."})
            return

        _save_channels_config(cfg)
        append_log("APP", f"Jogo/Categoria de '{channel}' alterado para: '{jogo or 'Geral'}'.", channel=channel)
        self._send_json(HTTPStatus.OK, {"ok": True, "channel": channel, "jogo": jogo})

    def _handle_media_stream(self, qs: dict[str, list[str]]) -> None:
        raw_path = (qs.get("path") or [""])[0].strip()
        if not raw_path:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Parâmetro 'path' obrigatório."})
            return

        safe_path = _validate_safe_project_path(raw_path)
        if not safe_path.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Arquivo não encontrado."})
            return

        mime_map = {
            ".mp4": "video/mp4",
            ".mkv": "video/x-matroska",
            ".webm": "video/webm",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".png": "image/png",
        }
        ext = safe_path.suffix.lower()
        content_type = mime_map.get(ext)
        if not content_type:
            self._send_json(HTTPStatus.FORBIDDEN, {"error": "Tipo de mídia não permitido."})
            return

        file_size = safe_path.stat().st_size
        range_header = str(self.headers.get("Range") or "").strip()
        start = 0
        end = max(0, file_size - 1)
        status = HTTPStatus.OK

        if range_header.startswith("bytes=") and file_size > 0:
            spec = range_header[6:].split(",")[0].strip()
            parts = spec.split("-", 1)
            try:
                if parts[0]:
                    start = int(parts[0])
                    end = int(parts[1]) if len(parts) > 1 and parts[1] else file_size - 1
                elif len(parts) > 1 and parts[1]:
                    suffix_len = int(parts[1])
                    start = max(0, file_size - suffix_len)
                    end = file_size - 1
            except ValueError:
                start, end = 0, file_size - 1
            start = max(0, min(start, file_size - 1))
            end = max(start, min(end, file_size - 1))
            status = HTTPStatus.PARTIAL_CONTENT

        chunk_total = (end - start + 1) if file_size > 0 else 0
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(chunk_total))
        if status == HTTPStatus.PARTIAL_CONTENT:
            self.send_header("Content-Range", f"bytes {start}-{end}/{file_size}")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        if chunk_total <= 0:
            return

        try:
            with safe_path.open("rb") as fp:
                fp.seek(start)
                remaining = chunk_total
                while remaining > 0:
                    data = fp.read(min(262_144, remaining))
                    if not data:
                        break
                    self.wfile.write(data)
                    remaining -= len(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
            pass

    def _handle_clips_list(self, qs: dict[str, list[str]]) -> None:
        raw_ch = (qs.get("channel") or [""])[0].strip()
        if not raw_ch:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Parâmetro 'channel' obrigatório."})
            return
        safe_ch = sanitize_channel_name(raw_ch)
        paths = ensure_channel_structure(safe_ch)
        entry, cfg = _find_channel_entry(safe_ch)
        pad = cfg.get("padroes", {})
        custom_out = str((entry or {}).get("output_dir") or pad.get("output_dir") or "").strip()

        search_roots: list[Path] = [paths["05_cortes_extraidos"]]
        if custom_out:
            search_roots.append(Path(custom_out) / safe_ch)

        seen: set[Path] = set()
        clips: list[dict[str, Any]] = []
        for root in search_roots:
            if not root.exists():
                continue
            for mp4 in root.rglob("*.mp4"):
                resolved = mp4.resolve()
                if resolved in seen:
                    continue
                seen.add(resolved)
                st = resolved.stat()
                meta_path = resolved.with_suffix(".meta.json")
                meta_info: dict[str, Any] = {}
                if meta_path.exists():
                    try:
                        meta_info = json.loads(meta_path.read_text(encoding="utf-8-sig"))
                    except Exception:
                        pass
                is_vert = ("_9x16" in resolved.stem.lower()) or bool(meta_info.get("segmentos_visuais"))
                rel_group = resolved.parent.name if resolved.parent != root else "raiz"
                clips.append(
                    {
                        "name": resolved.name,
                        "path": str(resolved),
                        "group": rel_group,
                        "size_mb": round(st.st_size / (1024 * 1024), 1),
                        "mtime": st.st_mtime,
                        "mtime_str": datetime.fromtimestamp(st.st_mtime).strftime("%d/%m %H:%M"),
                        "has_srt": resolved.with_suffix(".srt").exists(),
                        "is_vertical": is_vert,
                        "headline": meta_info.get("headline") or [],
                        "media_url": "/api/media?path=" + urllib.parse.quote(str(resolved), safe=""),
                        "vtt_url": "/api/clips/vtt?path=" + urllib.parse.quote(str(resolved), safe=""),
                        # v=mtime: o navegador guarda a miniatura em cache até o clipe mudar
                        "thumb_url": "/api/clips/thumb?path=" + urllib.parse.quote(str(resolved), safe="") + f"&v={int(st.st_mtime)}",
                    }
                )

        clips.sort(key=lambda c: c["mtime"], reverse=True)
        self._send_json(HTTPStatus.OK, {"channel": safe_ch, "clips": clips[:80]})

    def _handle_clips_vtt(self, qs: dict[str, list[str]]) -> None:
        raw_path = (qs.get("path") or [""])[0].strip()
        if not raw_path:
            self._send_bytes(HTTPStatus.BAD_REQUEST, b"WEBVTT\n", "text/vtt; charset=utf-8")
            return
        safe_path = _validate_safe_project_path(raw_path)
        srt_path = safe_path.with_suffix(".srt")
        if not srt_path.exists():
            self._send_bytes(HTTPStatus.OK, b"WEBVTT\n\n", "text/vtt; charset=utf-8")
            return
        raw_srt = srt_path.read_text(encoding="utf-8-sig", errors="replace")
        vtt_body = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d{3})", r"\1.\2", raw_srt)
        vtt_bytes = ("WEBVTT\n\n" + vtt_body).encode("utf-8")
        self._send_bytes(HTTPStatus.OK, vtt_bytes, "text/vtt; charset=utf-8")

    def _handle_clips_delete(self, body: dict[str, Any]) -> None:
        raw_path = str(body.get("path") or "").strip()
        if not raw_path:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe 'path'."})
            return
        safe_path = _validate_safe_project_path(raw_path)
        if safe_path.suffix.lower() != ".mp4" or not safe_path.exists():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Clipe MP4 não encontrado."})
            return
        try:
            safe_path.unlink(missing_ok=True)
        except Exception as exc:
            self._send_json(
                HTTPStatus.CONFLICT,
                {"error": f"Não foi possível excluir '{safe_path.name}': {exc}"},
            )
            return
        for cand in (safe_path.with_suffix(".srt"), safe_path.with_suffix(".meta.json")):
            try:
                cand.unlink(missing_ok=True)
            except Exception:
                pass
        self._send_json(HTTPStatus.OK, {"ok": True})

    def _handle_channel_analytics(self, qs: dict[str, list[str]]) -> None:
        raw_ch = (qs.get("channel") or [""])[0].strip()
        if not raw_ch:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Parâmetro 'channel' obrigatório."})
            return
        safe_ch = sanitize_channel_name(raw_ch)
        paths = ensure_channel_structure(safe_ch)
        blocks: list[dict[str, Any]] = []
        # Análises ficam em 05_cortes_extraidos/<bloco>/analise.json (apagar a pasta apaga a análise).
        found: dict[str, Path] = {}
        for root in channel_clips_roots(safe_ch):
            if root.exists():
                for af in root.glob(f"*/{BLOCK_ANALYSIS_FILENAME}"):
                    found.setdefault(af.parent.name, af)
        legacy_dir = paths["root"] / "marcadores_automaticos"
        if legacy_dir.exists():
            for af in legacy_dir.glob("*.json"):
                found.setdefault(af.stem, af)
        if found:
            ordered = sorted(found.items(), key=lambda kv: kv[1].stat().st_mtime, reverse=True)
            for stem, jf in ordered[:15]:
                try:
                    data = json.loads(jf.read_text(encoding="utf-8-sig"))
                    momentos = data.get("momentos") or []
                    clipped_secs: list[int] = []
                    for cortes_dir in block_clip_dirs_for_stem(safe_ch, stem):
                        if not cortes_dir.exists():
                            continue
                        for mp4 in cortes_dir.glob("*.mp4"):
                            m_sec = re.search(r"_(\d+)s\.mp4$", mp4.name)
                            if m_sec:
                                clipped_secs.append(int(m_sec.group(1)))
                    for m in momentos:
                        sec = float(m.get("segundo") or 0.0)
                        m["clipped"] = any(abs(sec - cs) <= 5.0 for cs in clipped_secs)
                    blocks.append(
                        {
                            "stem": stem,
                            "video": str(data.get("video") or f"{stem}.mkv"),
                            "score": float(data.get("score") or 0.0),
                            "audio_score": float(data.get("audio_score") or 0.0),
                            "text_score": float(data.get("text_score") or 0.0),
                            "chat_score": float(data.get("chat_score") or 0.0),
                            "visual_score": float(data.get("visual_score") or 0.0),
                            "ai_score": data.get("ai_score"),
                            "duration_sec": float(data.get("duration_sec") or 600.0),
                            "momentos": momentos,
                            "timeline_series": data.get("timeline_series") or [],
                            "mtime_str": datetime.fromtimestamp(jf.stat().st_mtime).strftime("%d/%m %H:%M"),
                        }
                    )
                except Exception:
                    continue
        self._send_json(HTTPStatus.OK, {"channel": safe_ch, "blocks": blocks})

    def _handle_recording_thumb(self, qs: dict[str, list[str]]) -> None:
        """Miniatura pequena (JPG 320px) de uma gravação, com cache em disco."""
        safe_ch = sanitize_channel_name((qs.get("channel") or [""])[0])
        name = Path((qs.get("file") or [""])[0]).name
        if not safe_ch or not name:
            self.send_error(HTTPStatus.BAD_REQUEST)
            return
        paths = ensure_channel_structure(safe_ch)
        video: Path | None = None
        cand = paths["02_para_processar"] / name
        if cand.is_file():
            video = cand
        else:
            for key in ("03_em_processamento", "04_para_edicao"):
                hits = list(paths[key].glob(f"*/{name}")) if paths[key].exists() else []
                if hits:
                    video = hits[0]
                    break
        if video is None:
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        cache_dir = paths["cache"]
        cache_dir.mkdir(parents=True, exist_ok=True)
        out_jpg = cache_dir / f"thumb_{video.stem}.jpg"
        if not out_jpg.exists():
            from config import get_ffmpeg_bin

            dur = _video_duration_blocking(video) or 0.0
            sec = max(1.0, dur * 0.3) if dur > 3 else 0.5
            try:
                subprocess.run(
                    [get_ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-ss", f"{sec:.2f}", "-i", str(video),
                     "-frames:v", "1", "-vf", "scale=320:-2", "-q:v", "5", str(out_jpg)],
                    check=False, capture_output=True, timeout=20, creationflags=SUBPROCESS_FLAGS,
                )
            except Exception:
                pass
        if not out_jpg.exists():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        data = out_jpg.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=86400")
        self.end_headers()
        self.wfile.write(data)

    def _handle_clip_thumb(self, qs: dict[str, list[str]]) -> None:
        """Miniatura JPG (240px) de um clipe para a Biblioteca de cortes, com cache em disco.

        Substitui um <video preload=metadata> por item (80 vídeos abrindo ao mesmo tempo).
        """
        raw_path = (qs.get("path") or [""])[0].strip()
        try:
            clip = _validate_safe_project_path(raw_path) if raw_path else None
        except PermissionError:
            clip = None
        if clip is None or not clip.is_file() or clip.suffix.lower() != ".mp4":
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        root = channel_root_of(clip)
        cache_dir = (channel_subdir(root, "cache") if root else clip.parent / "_cache_frames") / "clip_thumbs"
        st = clip.stat()
        key = f"{clip.parent.name}__{clip.stem}_{int(st.st_mtime)}"
        out_jpg = cache_dir / f"{key[:180]}.jpg"
        if not out_jpg.exists():
            from config import get_ffmpeg_bin

            cache_dir.mkdir(parents=True, exist_ok=True)
            with _CLIP_THUMB_SEM:  # no máximo 3 FFmpeg de miniatura ao mesmo tempo
                if not out_jpg.exists():
                    tmp = out_jpg.with_suffix(".tmp.jpg")
                    try:
                        subprocess.run(
                            [get_ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-ss", "2", "-i", str(clip),
                             "-frames:v", "1", "-vf", "scale=240:-2", "-q:v", "5", str(tmp)],
                            check=False, capture_output=True, timeout=20, creationflags=SUBPROCESS_FLAGS,
                        )
                        if not tmp.exists() or tmp.stat().st_size == 0:
                            # clipe com menos de 2 s
                            subprocess.run(
                                [get_ffmpeg_bin(), "-hide_banner", "-loglevel", "error", "-y", "-i", str(clip),
                                 "-frames:v", "1", "-vf", "scale=240:-2", "-q:v", "5", str(tmp)],
                                check=False, capture_output=True, timeout=20, creationflags=SUBPROCESS_FLAGS,
                            )
                        if tmp.exists() and tmp.stat().st_size > 0:
                            os.replace(str(tmp), str(out_jpg))
                    except Exception:
                        pass
        if not out_jpg.exists():
            self.send_error(HTTPStatus.NOT_FOUND)
            return
        data = out_jpg.read_bytes()
        self.send_response(HTTPStatus.OK)
        self.send_header("Content-Type", "image/jpeg")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "max-age=604800, immutable")
        self.end_headers()
        self.wfile.write(data)

    def _handle_channel_frame(self, qs: dict[str, list[str]]) -> None:
        raw_ch = (qs.get("channel") or [""])[0].strip()
        raw_video = (qs.get("path") or [""])[0].strip()
        sec_str = (qs.get("sec") or ["4"])[0]
        try:
            sec = max(0.0, float(sec_str))
        except ValueError:
            sec = 4.0

        video_path: Path | None = None
        if raw_video:
            cand = _validate_safe_project_path(raw_video)
            if cand.is_file():
                video_path = cand
        if video_path is None and raw_ch:
            safe_ch = sanitize_channel_name(raw_ch)
            paths = ensure_channel_structure(safe_ch)
            for folder_key in ("05_cortes_extraidos", "02_para_processar", "04_para_edicao", "03_em_processamento"):
                base_dir = paths[folder_key]
                if base_dir.exists():
                    vids = sorted(
                        (p for p in base_dir.rglob("*") if p.is_file() and p.suffix.lower() in VIDEO_EXTENSIONS),
                        key=lambda p: p.stat().st_mtime,
                        reverse=True,
                    )
                    if vids:
                        video_path = vids[0]
                        break

        if video_path is None:
            self._send_json(HTTPStatus.NOT_FOUND, {"ok": False, "error": "Nenhum vídeo encontrado para extrair frame."})
            return

        from config import get_ffmpeg_bin
        from premiere_xml import probe_video

        try:
            info = probe_video(video_path)
            w = int(info.get("width") or 1920)
            h = int(info.get("height") or 1080)
            dur = float(info.get("duration") or 0.0)
            if dur > 1.0:
                sec = min(sec, max(0.5, dur * 0.5))
        except Exception:
            w, h = 1920, 1080

        cache_dir = (
            ensure_channel_structure(sanitize_channel_name(raw_ch))["cache"]
            if raw_ch
            else video_path.parent / "_cache_frames"
        )
        cache_dir.mkdir(parents=True, exist_ok=True)
        out_jpg = cache_dir / f"studio_{video_path.stem}_{int(round(sec))}.jpg"
        if not out_jpg.exists():
            cmd = [
                get_ffmpeg_bin(),
                "-hide_banner",
                "-loglevel",
                "error",
                "-y",
                "-ss",
                f"{sec:.2f}",
                "-i",
                str(video_path),
                "-frames:v",
                "1",
                "-q:v",
                "4",
                str(out_jpg),
            ]
            subprocess.run(cmd, check=False, capture_output=True, timeout=20, creationflags=SUBPROCESS_FLAGS)

        if not out_jpg.exists():
            self._send_json(HTTPStatus.INTERNAL_SERVER_ERROR, {"ok": False, "error": "Falha ao extrair frame de preview."})
            return

        self._send_json(
            HTTPStatus.OK,
            {
                "ok": True,
                "url": "/api/media?path=" + urllib.parse.quote(str(out_jpg.resolve()), safe=""),
                "width": w,
                "height": h,
                "video_path": str(video_path.resolve()),
            },
        )

    def _handle_publish_queue(self, qs: dict[str, list[str]]) -> None:
        import publisher

        raw_ch = (qs.get("channel") or [""])[0].strip()
        if not raw_ch:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Parâmetro 'channel' obrigatório."})
            return
        safe_ch = sanitize_channel_name(raw_ch)
        itens = publisher.load_queue(safe_ch)
        for it in itens:
            arq = it.get("arquivo")
            it["texto_post"] = publisher.post_text(it)
            it["media_url"] = ("/api/media?path=" + urllib.parse.quote(arq, safe="")) if arq and Path(arq).exists() else ""
        self._send_json(HTTPStatus.OK, {"channel": safe_ch, "itens": itens, "pasta": str(publisher.export_dir(safe_ch))})

    def _handle_publish_post(self, path: str, body: dict[str, Any]) -> None:
        import publisher

        raw_ch = str(body.get("channel") or "").strip()
        if not raw_ch:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Canal não informado."})
            return
        safe_ch = sanitize_channel_name(raw_ch)

        if path == "/api/publish/suggest":
            raw_path = str(body.get("path") or "").strip()
            if not raw_path:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe o clipe."})
                return
            clip = _validate_safe_project_path(raw_path)
            if not clip.is_file():
                self._send_json(HTTPStatus.NOT_FOUND, {"error": "Clipe não encontrado."})
                return
            cfg, jogo_tag = _channel_ai_config(safe_ch)
            entry, _ = _find_channel_entry(safe_ch)
            jogo = ""
            if entry and entry.get("url"):
                try:
                    jogo = detect_stream_category(str(entry["url"])).get("raw") or ""
                except Exception:
                    jogo = ""
            sug = publisher.suggest_text(safe_ch, clip, cfg, jogo or ("" if jogo_tag == "geral" else jogo_tag))
            self._send_json(HTTPStatus.OK, {"ok": True, **sug})
            return

        if path == "/api/publish/add":
            raw_items = body.get("items") or []
            if not isinstance(raw_items, list) or not raw_items:
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Escolha pelo menos um clipe."})
                return
            destinos: dict[str, dict[str, str]] = {}
            raw_dest = body.get("destinos") if isinstance(body.get("destinos"), dict) else {}
            for rede, d in raw_dest.items():
                if not isinstance(d, dict) or rede not in publisher.redes_ativas():
                    continue
                mod = publisher.rede_module(rede)
                conta = str(d.get("conta") or "").strip()
                if not mod.STORE.has(conta):
                    self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Escolha uma conta do {mod.NOME} conectada."})
                    return
                priv = mod.STORE.clean_privacy(str(d.get("privacidade") or ""))
                destinos[rede] = {"conta": conta, "privacidade": priv}
                mod.STORE.set_prefs(safe_ch, conta, priv)
            limpos: list[dict[str, Any]] = []
            for raw in raw_items:
                if not isinstance(raw, dict):
                    continue
                item = dict(raw)
                for k in ("src_path", "vertical_path"):
                    v = str(item.get(k) or "").strip()
                    item[k] = str(_validate_safe_project_path(v)) if v else ""
                item["destinos"] = destinos
                limpos.append(item)
            criados = publisher.add_items(safe_ch, limpos)
            PUBLISHER.wake()
            n_gerar = sum(1 for c in criados if not c["usar_pronto"])
            extra = f" ({n_gerar} vão ganhar o 9:16 agora)" if n_gerar else ""
            if destinos:
                nomes = ", ".join(publisher.rede_module(r).NOME for r in destinos)
                extra += f"; depois vão para: {nomes}"
            append_log("PUBLICAR", f"{len(criados)} clipe(s) na fila de publicação{extra}.", channel=safe_ch)
            self._send_json(HTTPStatus.OK, {"ok": True, "message": f"{len(criados)} clipe(s) adicionados à fila.", "itens": criados})
            return

        item_id = str(body.get("id") or "").strip()
        if path == "/api/publish/remove":
            ok = publisher.remove_item(safe_ch, item_id)
            self._send_json(HTTPStatus.OK if ok else HTTPStatus.CONFLICT, {"ok": ok} if ok else {"error": "Não dá para remover um item que está sendo gerado ou enviado."})
            return
        if path == "/api/publish/retry":
            it = publisher.retry_item(safe_ch, item_id)
            PUBLISHER.wake()
            PUBLISHER.wake_uploads(reset_pause=True)
            self._send_json(HTTPStatus.OK if it else HTTPStatus.NOT_FOUND, {"ok": bool(it)} if it else {"error": "Item não encontrado."})
            return
        if path == "/api/publish/send":
            rede = str(body.get("rede") or "youtube")
            if rede not in publisher.redes_ativas():
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Essa rede ainda não está disponível."})
                return
            mod = publisher.rede_module(rede)
            conta = str(body.get("conta") or "").strip()
            if not mod.STORE.has(conta):
                self._send_json(HTTPStatus.BAD_REQUEST, {"error": f"Escolha uma conta do {mod.NOME} conectada."})
                return
            priv = mod.STORE.clean_privacy(str(body.get("privacidade") or ""))
            it = publisher.set_destino(safe_ch, item_id, rede, conta, priv)
            if not it:
                self._send_json(HTTPStatus.CONFLICT, {"error": f"Esse clipe já foi (ou está sendo) enviado para o {mod.NOME}."})
                return
            mod.STORE.set_prefs(safe_ch, conta, priv)
            PUBLISHER.wake_uploads(reset_pause=True)
            self._send_json(HTTPStatus.OK, {"ok": True, "message": f"Vai para o {mod.NOME} ({mod.STORE.name(conta)})."})
            return

    def _publicar_bloqueado(self) -> bool:
        """Aba Publicar desligada (publisher.PUBLICAR_ATIVO): responde 403 e devolve True."""
        import publisher

        if publisher.PUBLICAR_ATIVO:
            return False
        self._send_json(HTTPStatus.FORBIDDEN, {"error": "A aba Publicar ainda não está disponível (em breve)."})
        return True

    def _oauth_redirect_uri(self, mod: Any) -> str:
        port = int(self.server.server_address[1])
        return f"http://127.0.0.1:{port}{mod.CALLBACK_PATH}"

    def _handle_publish_accounts(self, qs: dict[str, list[str]]) -> None:
        import publisher

        raw_ch = (qs.get("channel") or [""])[0]
        safe_ch = sanitize_channel_name(raw_ch) if raw_ch else ""
        redes: dict[str, Any] = {}
        for rede in publisher.REDES:
            mod = publisher.rede_module(rede)
            info: dict[str, Any] = {"nome": mod.NOME, "ativa": rede in publisher.redes_ativas(), "privacidades": list(mod.PRIVACIDADES)}
            if info["ativa"]:
                client, origem = mod.get_client()
                info.update({
                    "app_configurado": bool(client),
                    "app_origem": origem,
                    "redirect_uri": self._oauth_redirect_uri(mod),
                    "contas": mod.STORE.list(),
                    "prefs": mod.STORE.prefs(safe_ch) if safe_ch else {},
                })
            redes[rede] = info
        self._send_json(HTTPStatus.OK, {"redes": redes, "ordem": list(publisher.REDES)})

    def _handle_publish_accounts_post(self, path: str, body: dict[str, Any]) -> None:
        import publisher

        rede = str(body.get("rede") or "youtube")
        if rede not in publisher.redes_ativas():
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Essa rede ainda não está disponível."})
            return
        mod = publisher.rede_module(rede)
        try:
            if path == "/api/publish/accounts/client":
                mod.import_client(str(body.get("json") or ""))
                append_log("PUBLICAR", f"App do {mod.NOME} configurado.")
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if path == "/api/publish/accounts/client-remove":
                mod.remove_imported_client()
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
            if path == "/api/publish/accounts/connect":
                url = mod.start_auth(self._oauth_redirect_uri(mod))
                aberto = False
                try:
                    import webbrowser

                    aberto = bool(webbrowser.open(url))
                except Exception:
                    aberto = False
                self._send_json(HTTPStatus.OK, {"ok": True, "url": url, "aberto": aberto})
                return
            if path == "/api/publish/accounts/remove":
                ok = mod.remove_account(str(body.get("id") or ""))
                if ok:
                    append_log("PUBLICAR", f"Conta do {mod.NOME} desconectada.")
                self._send_json(HTTPStatus.OK if ok else HTTPStatus.NOT_FOUND, {"ok": ok} if ok else {"error": "Conta não encontrada."})
                return
            if path == "/api/publish/accounts/prefs":
                raw_ch = str(body.get("channel") or "").strip()
                if raw_ch:
                    mod.STORE.set_prefs(sanitize_channel_name(raw_ch), str(body.get("conta") or ""), str(body.get("privacidade") or ""))
                self._send_json(HTTPStatus.OK, {"ok": True})
                return
        except mod.RedeError as exc:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": str(exc)})
            return
        self._send_json(HTTPStatus.NOT_FOUND, {"error": "Rota não encontrada."})

    def _handle_oauth_callback(self, rede: str, qs: dict[str, list[str]]) -> None:
        import html as _html

        import publisher

        state = (qs.get("state") or [""])[0]
        code = (qs.get("code") or [""])[0]
        erro = (qs.get("error") or [""])[0]
        ok = False
        if rede not in publisher.redes_ativas():
            msg = "Essa rede ainda não está disponível."
        elif erro:
            msg = "Login cancelado." if erro in ("access_denied", "user_denied") else f"A rede recusou o login ({erro})."
        elif not code or not state:
            msg = "Resposta do login incompleta."
        else:
            mod = publisher.rede_module(rede)
            try:
                conta = mod.finish_auth(state, code)
                ok = True
                msg = f"Conta do {mod.NOME} conectada: {conta['nome']}"
                append_log("PUBLICAR", msg)
            except mod.RedeError as exc:
                msg = str(exc)
            except Exception as exc:
                msg = f"Falha ao conectar: {exc}"
        cor = "#22c55e" if ok else "#f87171"
        page = f"""<!doctype html><html lang="pt-BR"><head><meta charset="utf-8"><title>AutoClipStream</title></head>
<body style="font-family:Segoe UI,system-ui,sans-serif;background:#0f1115;color:#e5e7eb;display:flex;align-items:center;justify-content:center;height:100vh;margin:0">
<div style="text-align:center;max-width:480px;padding:24px">
<div style="font-size:42px;color:{cor}">{'&#10004;' if ok else '&#10006;'}</div>
<h2 style="margin:8px 0">{_html.escape(msg)}</h2>
<p style="color:#9ca3af">{'Pode fechar esta aba e voltar para o AutoClipStream.' if ok else 'Volte para o AutoClipStream e tente de novo.'}</p>
</div></body></html>"""
        self._send_bytes(HTTPStatus.OK, page.encode("utf-8"), "text/html; charset=utf-8")

    def _handle_clips_render_vertical(self, body: dict[str, Any]) -> None:
        raw_ch = str(body.get("channel") or "").strip()
        raw_video = str(body.get("video_path") or "").strip()
        if not raw_ch or not raw_video:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe 'channel' e 'video_path'."})
            return

        safe_ch = sanitize_channel_name(raw_ch)
        src_path = _validate_safe_project_path(raw_video)
        if not src_path.is_file():
            self._send_json(HTTPStatus.NOT_FOUND, {"error": "Vídeo de origem não encontrado."})
            return

        layout_mode = str(body.get("layout_mode") or "split").strip().lower()
        if layout_mode not in ("split", "split_zoom", "fullscreen_game", "centro_blur"):
            layout_mode = "split"
        headline_style = str(body.get("headline_style") or "solta").strip().lower()
        if headline_style not in ("solta", "vermelha", "branca"):
            headline_style = "solta"
        legenda_cor = str(body.get("legenda_cor") or "amarelo").strip().lower()
        if legenda_cor not in ("amarelo", "verde", "branco"):
            legenda_cor = "amarelo"
        watermark = str(body.get("watermark") or f"@{safe_ch}").strip() or f"@{safe_ch}"
        legenda_ativada = bool(body.get("legenda_ativada", True))
        raw_lines = body.get("headline_lines") or [src_path.stem.replace("_", " ").upper()]
        if isinstance(raw_lines, str):
            headline_lines = [ln.strip() for ln in raw_lines.splitlines() if ln.strip()]
        else:
            headline_lines = [str(ln).strip() for ln in raw_lines if str(ln).strip()]
        if not headline_lines:
            headline_lines = ["MOMENTO EPICO"]

        cam_crop = body.get("cam_crop")
        game_crop = body.get("game_crop")

        if bool(body.get("save_channel_preset")):
            cfg = load_channels_config()
            for ch in cfg.setdefault("canais", []):
                if isinstance(ch, dict) and sanitize_channel_name(str(ch.get("nome") or "")) == safe_ch:
                    vp = {
                        "layout_mode": layout_mode,
                        "headline_style": headline_style,
                        "legenda_cor": legenda_cor,
                        "watermark": watermark,
                    }
                    if isinstance(cam_crop, list) and len(cam_crop) == 4:
                        vp["cam_crop"] = [int(v) for v in cam_crop]
                    if isinstance(game_crop, list) and len(game_crop) == 4:
                        vp["game_crop"] = [int(v) for v in game_crop]
                    ch["vertical_preset"] = vp
                    _save_channels_config(cfg)
                    break

        from premiere_xml import probe_video

        dur = float(probe_video(src_path).get("duration") or 30.0)
        base_stem = re.sub(r"_9x16$", "", src_path.stem, flags=re.IGNORECASE)
        out_mp4 = src_path.parent / f"{base_stem}_9x16.mp4"

        clip_entry: dict[str, Any] = {
            "id": out_mp4.stem,
            "src": str(src_path),
            "canal": safe_ch,
            "in_seg": 0.0,
            "out_seg": dur,
            "output_path": str(out_mp4),
            "headline": headline_lines[:3],
            "headline_estilo": headline_style,
            "legenda_cor": legenda_cor,
            "legenda_ativada": legenda_ativada,
            "watermark": watermark,
            "segmentos_visuais": [{"inicio": 0.0, "fim": dur, "modo": layout_mode}],
        }
        if isinstance(cam_crop, list) and len(cam_crop) == 4:
            clip_entry["cam_crop"] = [int(v) for v in cam_crop]
        if isinstance(game_crop, list) and len(game_crop) == 4:
            clip_entry["game_crop"] = [int(v) for v in game_crop]

        paths = ensure_channel_structure(safe_ch)
        spec_dir = paths["cache"]
        spec_dir.mkdir(parents=True, exist_ok=True)
        spec_path = spec_dir / f"vertical_spec_{int(time.time())}.json"
        spec_path.write_text(
            json.dumps({"output_dir": str(out_mp4.parent), "clips": [clip_entry]}, indent=2, ensure_ascii=False),
            encoding="utf-8",
        )

        ok, msg = JOB_MGR.start_job("vertical", safe_ch, "editar_vertical.py", ["--spec", str(spec_path)])
        if not ok:
            self._send_json(HTTPStatus.CONFLICT, {"error": msg})
            return
        self._send_json(HTTPStatus.OK, {"ok": True, "message": msg, "output_path": str(out_mp4)})

    def _handle_lote_export_timeline(self, body: dict[str, Any]) -> None:
        raw_ch = str(body.get("channel") or "").strip()
        lote = str(body.get("lote") or "").strip()
        fmt = str(body.get("format") or "edl").strip().lower()
        if not raw_ch or not lote:
            self._send_json(HTTPStatus.BAD_REQUEST, {"error": "Informe 'channel' e 'lote'."})
            return
        safe_ch = sanitize_channel_name(raw_ch)
        from finalizar_lote import exportar_timeline_lote

        res = exportar_timeline_lote(safe_ch, lote, fmt)
        append_log("EXPORT", f"Timeline ({fmt.upper()}) gerada para '{lote}': {Path(res['path']).name}", channel=safe_ch)
        self._send_json(HTTPStatus.OK, res)

    def _handle_shutdown(self) -> None:
        self._send_json(HTTPStatus.OK, {"ok": True, "message": "Encerrando servidor..."})
        _perform_full_shutdown(delay=0.25)


def _perform_full_shutdown(*, delay: float = 0.0, close_ui_windows: bool = False) -> None:
    """Stops background watchers, recorders, llama server, tray icon, and HTTP server."""
    def _stop_async() -> None:
        if delay > 0:
            time.sleep(delay)
        if close_ui_windows:
            close_existing_app_windows(APP_NAME)
        AUTO_CLIP.stop()
        AUTO_TRANSCRIBE.stop()
        WHISPER.stop()
        RECORDER_MGR.stop_all(wait_timeout=6.0)
        try:
            from llama_manager import stop_llama_server
            stop_llama_server()
        except Exception:
            pass
        tray = SERVER_REF.get("tray")
        if tray is not None:
            try:
                tray.stop()
            except Exception:
                pass
        srv = SERVER_REF.get("server")
        if srv is not None:
            try:
                srv.shutdown()
            except Exception:
                pass
        # Guarantee process exit when shutting down for an installer update
        if close_ui_windows:
            threading.Timer(2.0, lambda: os._exit(0)).start()

    threading.Thread(target=_stop_async, daemon=True, name="app-shutdown").start()


def _wait_for_server(host: str, port: int, timeout: float = 15.0) -> bool:
    """Aguarda o servidor HTTP ficar disponível na porta antes de abrir o Edge."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return True
        except (ConnectionRefusedError, OSError):
            time.sleep(0.25)
    return False


_EDGE_LAUNCH_LOCK = threading.Lock()
_LAST_EDGE_LAUNCH_TS = 0.0


def _launch_edge_and_watch(host: str, port: int) -> None:
    """Foca a janela existente do app ou abre uma nova em modo Edge --app."""
    global _LAST_EDGE_LAUNCH_TS
    _wait_for_server(host, port)

    with _EDGE_LAUNCH_LOCK:
        if focus_existing_app_window(APP_NAME):
            return
        now = time.monotonic()
        if now - _LAST_EDGE_LAUNCH_TS < 2.5:
            return
        _LAST_EDGE_LAUNCH_TS = now

        local_app = os.environ.get("LOCALAPPDATA") or ""
        edge_paths = [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            str(Path(local_app) / "Microsoft" / "Edge" / "Application" / "msedge.exe") if local_app else "",
        ]
        edge_exe = next((p for p in edge_paths if p and Path(p).exists()), None)
        url = f"http://{host}:{port}"
        if edge_exe:
            cmd = [edge_exe, f"--app={url}", "--window-size=1240,780"]
        else:
            cmd = ["cmd", "/c", "start", url]

        try:
            subprocess.Popen(cmd)
        except Exception as exc:
            append_log("APP", f"Aviso ao abrir aplicativo no navegador: {exc}")


def _check_update_from_tray(tray: TrayManager, host: str, port: int) -> None:
    """Triggered from tray menu: checks updates and displays a balloon toast."""
    try:
        from update_manager import check_for_update

        res = check_for_update(force=True)
        if not res.get("ok"):
            tray.show_balloon(APP_NAME, f"Erro ao verificar atualizações: {res.get('error', '')}", is_error=True)
            return
        if res.get("has_update"):
            msg = f"Nova versão {res.get('remote_version')} disponível! Abrindo o painel..."
            tray.show_balloon(APP_NAME, msg)
            append_log("UPDATE", msg)
            _launch_edge_and_watch(host, port)
        else:
            tray.show_balloon(APP_NAME, f"Você já está na versão mais recente ({res.get('current_version')}).")
    except Exception as exc:
        tray.show_balloon(APP_NAME, f"Erro ao verificar atualizações: {exc}", is_error=True)


def _create_single_instance_mutex() -> tuple[int, bool]:
    """Creates a named Windows mutex and reports whether an instance is already active."""
    if sys.platform != "win32":
        return 0, False
    try:
        kernel32 = ctypes.windll.kernel32
        handle = int(kernel32.CreateMutexW(None, False, "AutoClipStreamRunningMutex") or 0)
        already_exists = (kernel32.GetLastError() == 183) if handle else False
        return handle, already_exists
    except Exception:
        return 0, False


def _notify_running_instance_focus(host: str, port: int) -> bool:
    """Asks the already-running local server to focus or open the app window."""
    url = f"http://{host}:{port}/api/focus-window"
    for _ in range(4):
        try:
            req = urllib.request.Request(url, data=b"{}", method="POST", headers={"Content-Type": "application/json"})
            with urllib.request.urlopen(req, timeout=1.5) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            time.sleep(0.35)
    return focus_existing_app_window(APP_NAME)


def _configure_utf8_stdio() -> None:
    """Ensures text workers and server logs emit UTF-8 instead of cp1252 on Windows."""
    for stream in (sys.stdout, sys.stderr):
        if stream is not None and hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except Exception:
                pass


def _dispatch_worker_or_module(argv: list[str]) -> int | None:
    """Executes internal workers or modules when invoked in frozen --worker/--module mode."""
    if len(argv) >= 2 and argv[0] == "--worker":
        _configure_utf8_stdio()
        stem = argv[1]
        if stem not in WORKER_MODULES:
            print(f"[ERROR] Unknown worker: {stem}", file=sys.stderr)
            return 2
        sys.argv = [f"{stem}.py", *argv[2:]]
        try:
            mod = importlib.import_module(stem)
            ret = mod.main()
            return int(ret or 0)
        except SystemExit as exc:
            code = exc.code
            return int(code) if isinstance(code, int) else (0 if code is None else 1)
        except Exception:
            traceback.print_exc(file=sys.stderr)
            return 1

    if len(argv) >= 2 and argv[0] == "--module":
        mod_name = argv[1]
        if mod_name not in ALLOWED_SUBPROCESS_MODULES:
            print(f"[ERROR] Unknown module: {mod_name}", file=sys.stderr)
            return 2
        sys.argv = [mod_name, *argv[2:]]
        try:
            runpy.run_module(mod_name, run_name="__main__")
            return 0
        except SystemExit as exc:
            code = exc.code
            return int(code) if isinstance(code, int) else (0 if code is None else 1)

    return None


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Servidor local do Stream-clipping App.")
    parser.add_argument("--host", default=HOST, help=f"Endereço (padrão: {HOST}).")
    parser.add_argument("--port", type=int, default=PORT, help=f"Porta HTTP (padrão: {PORT}).")
    parser.add_argument("--open-app", action="store_true", help="Abre no Microsoft Edge ao iniciar.")
    parser.add_argument("--tray-only", action="store_true", help="Inicia apenas na bandeja sem abrir janela.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    multiprocessing.freeze_support()
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    dispatched = _dispatch_worker_or_module(raw_argv)
    if dispatched is not None:
        return dispatched

    args = parse_args(raw_argv)
    _configure_utf8_stdio()
    _mutex_handle, already_running = _create_single_instance_mutex()
    if already_running:
        if not args.tray_only and (args.open_app or IS_FROZEN):
            _notify_running_instance_focus(args.host, args.port)
        if _mutex_handle:
            try:
                ctypes.windll.kernel32.CloseHandle(_mutex_handle)
            except Exception:
                pass
        return 0

    class _LocalServer(ThreadingHTTPServer):
        allow_reuse_address = False

    try:
        server = _LocalServer((args.host, args.port), StreamAppHandler)
    except OSError as exc:
        if exc.errno == errno.EADDRINUSE or getattr(exc, "winerror", None) == 10048:
            print(f"AutoClipStream v{APP_VERSION} já está rodando em http://{args.host}:{args.port}/")
            if not args.tray_only and (args.open_app or IS_FROZEN):
                _notify_running_instance_focus(args.host, args.port)
            if _mutex_handle:
                try:
                    ctypes.windll.kernel32.CloseHandle(_mutex_handle)
                except Exception:
                    pass
            return 0
        raise

    SERVER_REF["server"] = server
    tray = TrayManager(
        on_open=lambda: _launch_edge_and_watch(args.host, args.port),
        on_open_folder=lambda: open_folder_foreground(get_canais_dir()),
        on_check_update=lambda: _check_update_from_tray(tray, args.host, args.port),
        on_exit=lambda: _perform_full_shutdown(),
        get_status_text=lambda: (
            f"{APP_NAME} v{APP_VERSION} • {RECORDER_MGR.active_count()} gravando"
            if RECORDER_MGR.active_count() > 0
            else f"{APP_NAME} v{APP_VERSION} • Ocioso"
        ),
    )
    SERVER_REF["tray"] = tray
    tray.start()

    tray_stop_ev = threading.Event()

    def _tray_tooltip_loop() -> None:
        while not tray_stop_ev.wait(4.0):
            cnt = RECORDER_MGR.active_count()
            tip = (
                f"{APP_NAME} v{APP_VERSION} — {cnt} canal(is) gravando"
                if cnt > 0
                else f"{APP_NAME} v{APP_VERSION} — Servidor ativo"
            )
            tray.update_tooltip(tip)

    threading.Thread(target=_tray_tooltip_loop, daemon=True, name="tray-tooltip").start()

    atexit.register(tray.stop)
    atexit.register(AUTO_CLIP.stop)
    atexit.register(AUTO_TRANSCRIBE.stop)
    atexit.register(RECORDER_MGR.stop_all, 6.0)

    # Layout novo: 05_cortes_extraidos/<bloco>/ com clipes + analise.json.
    # Converte pastas antigas (cortes_/auto_ e marcadores_automaticos/) antes dos watchers rodarem.
    # Antes disso, cada canal passa do layout antigo (01_gravando ... 06_arquivo_descartados)
    # para gravando/ gravacoes/ prontos_para_edicao/ cortes/ descartados/ _sistema/.
    try:
        canais_dir = get_canais_dir()
        for ch_dir in sorted(canais_dir.iterdir()) if canais_dir.exists() else []:
            if not ch_dir.is_dir() or ch_dir.name.startswith((".", "_")):
                continue
            ensure_channel_structure(ch_dir.name)
            for ch_name, msg in pop_layout_migration_messages():
                append_log("APP", msg, channel=ch_name)
            if channel_subdir(ch_dir, "05_cortes_extraidos").exists():
                for msg in migrate_clip_layout(ch_dir.name):
                    append_log("APP", f"Cortes reorganizados: {msg}", channel=ch_dir.name)
    except Exception as exc:
        append_log("APP", f"Aviso ao reorganizar pastas dos canais: {exc}")

    AUTO_TRANSCRIBE.start()
    AUTO_CLIP.start()
    PUBLISHER.start()
    threading.Thread(
        target=_model_preload_loop, args=(_PRELOAD_STOP,), daemon=True, name="model-preload"
    ).start()

    def _ffmpeg_stable_check() -> None:
        try:
            from env_manager import maybe_upgrade_ffmpeg_to_stable

            maybe_upgrade_ffmpeg_to_stable(on_progress=lambda m: append_log("ENV", m))
        except Exception as exc:
            append_log("ENV", f"Aviso ao verificar build do FFmpeg: {exc}")

    threading.Thread(target=_ffmpeg_stable_check, daemon=True, name="ffmpeg-stable-check").start()

    if not args.tray_only and (args.open_app or IS_FROZEN):
        threading.Thread(
            target=_launch_edge_and_watch,
            args=(args.host, args.port),
            daemon=True,
            name="edge-window-watcher",
        ).start()

    def _sig_handler(signum, frame) -> None:
        _perform_full_shutdown()

    signal.signal(signal.SIGINT, _sig_handler)
    if hasattr(signal, "SIGBREAK"):
        signal.signal(signal.SIGBREAK, _sig_handler)

    try:
        from llama_manager import set_keep_alive_check, set_unload_callback

        set_unload_callback(lambda msg: append_log("LLAMA", msg))
        set_keep_alive_check(lambda: _keep_models_loaded()["ai"])
    except Exception:
        pass
    append_log("APP", f"{APP_NAME} v{APP_VERSION} iniciado em http://{args.host}:{args.port}/")
    print(f"{APP_NAME} v{APP_VERSION} rodando em http://{args.host}:{args.port}/", flush=True)

    try:
        server.serve_forever()
    finally:
        tray_stop_ev.set()
        tray.stop()
        AUTO_CLIP.stop()
        AUTO_TRANSCRIBE.stop()
        WHISPER.stop()
        RECORDER_MGR.stop_all(6.0)
        server.server_close()
        if _mutex_handle:
            try:
                ctypes.windll.kernel32.CloseHandle(_mutex_handle)
            except Exception:
                pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
