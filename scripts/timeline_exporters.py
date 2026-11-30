"""Timeline exporters for DaVinci Resolve (CMX 3600 EDL + markers) and CapCut Desktop (JSON draft).

Consumes the same finalized batch item list as premiere_xml.py:
    itens = [{"video": Path, "marcadores": [{"in_seg", "out_seg", "titulo", "comentario", "tipo"}, ...]}]
"""

from __future__ import annotations

import json
import sys
import time
import uuid
from fractions import Fraction
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

from config import MARKER_TYPES
from premiere_xml import probe_video

_EDL_COLOR_MAP: dict[str, str] = {
    "corte_forte": "ResolveColorRed",
    "climax": "ResolveColorPink",
    "possivel_corte": "ResolveColorCyan",
    "momento_visual": "ResolveColorYellow",
    "manual": "ResolveColorBlue",
    "continuacao": "ResolveColorPurple",
    "destaque": "ResolveColorGreen",
}


def _seconds_to_tc(seconds: float, fps_int: int) -> str:
    """Formats seconds as HH:MM:SS:FF non-drop-frame timecode."""
    fps = max(1, int(fps_int))
    total_frames = max(0, int(round(float(seconds) * fps)))
    ff = total_frames % fps
    total_secs = total_frames // fps
    ss = total_secs % 60
    total_mins = total_secs // 60
    mm = total_mins % 60
    hh = total_mins // 60
    return f"{hh:02d}:{mm:02d}:{ss:02d}:{ff:02d}"


def _edl_reel_name(idx: int, stem: str) -> str:
    clean = "".join(ch for ch in stem if ch.isalnum()).upper()
    return (clean[:8] or f"CLIP{idx:04d}").ljust(8)


def gerar_edl_davinci(
    nome_sequencia: str,
    itens: list[dict[str, Any]],
    destino_edl: Path,
) -> tuple[Path, int]:
    """Generates a CMX 3600 EDL with DaVinci Resolve marker lines (* LOC:)."""
    if not itens:
        raise ValueError("Lista de videos vazia ao gerar EDL.")

    first_info = probe_video(Path(itens[0]["video"]))
    seq_tb = int(first_info.get("timebase") or 30)
    seq_ntsc = str(first_info.get("ntsc") or "FALSE")
    seq_fps: Fraction = first_info["fps"]
    fps_int = max(1, int(round(float(seq_fps))))

    lines: list[str] = [
        f"TITLE: {nome_sequencia}",
        f"FCM: {'DROP FRAME' if seq_ntsc == 'TRUE' and seq_tb == 30 else 'NON-DROP FRAME'}",
        "",
    ]

    cursor_sec = 0.0
    total_markers = 0

    for idx, entry in enumerate(itens, start=1):
        video_path = Path(entry["video"]).resolve()
        info = first_info if idx == 1 else probe_video(video_path)
        dur_sec = max(0.1, float(info["duration"]))
        rec_start = cursor_sec
        rec_end = cursor_sec + dur_sec

        reel = _edl_reel_name(idx, video_path.stem)
        src_in_tc = _seconds_to_tc(0.0, fps_int)
        src_out_tc = _seconds_to_tc(dur_sec, fps_int)
        rec_in_tc = _seconds_to_tc(rec_start, fps_int)
        rec_out_tc = _seconds_to_tc(rec_end, fps_int)

        has_audio = bool(info.get("audios"))
        channels = "AA/V" if has_audio else "V   "
        lines.append(f"{idx:03d}  {reel} {channels}  C        {src_in_tc} {src_out_tc} {rec_in_tc} {rec_out_tc}")
        lines.append(f"* FROM CLIP NAME: {video_path.name}")
        lines.append(f"* SOURCE FILE: {video_path}")

        for marca in entry.get("marcadores") or []:
            in_seg = float(marca.get("in_seg", 0.0))
            if in_seg < 0 or in_seg > dur_sec:
                continue
            out_raw = marca.get("out_seg")
            out_seg = float(out_raw) if out_raw is not None else None
            dur_m_frames = 1
            if out_seg is not None and out_seg > in_seg:
                dur_m_frames = max(1, int(round((min(out_seg, dur_sec) - in_seg) * fps_int)))

            tipo_key = str(marca.get("tipo") or "corte_forte")
            label_default, _ = MARKER_TYPES.get(tipo_key, ("Destaque", None))
            titulo = str(marca.get("titulo") or label_default).replace("\n", " ").strip()
            comentario = str(marca.get("comentario") or "").replace("\n", " ").strip()
            color_tag = _EDL_COLOR_MAP.get(tipo_key, "ResolveColorGreen")

            loc_tc = _seconds_to_tc(rec_start + in_seg, fps_int)
            note = f"{titulo} | {comentario}" if comentario else titulo
            lines.append(f"* LOC: {loc_tc} {color_tag}    {note} |M:{titulo} |D:{dur_m_frames}")
            total_markers += 1

        lines.append("")
        cursor_sec = rec_end

    destino_edl.parent.mkdir(parents=True, exist_ok=True)
    destino_edl.write_text("\n".join(lines), encoding="utf-8")
    return destino_edl, total_markers


def _us(seconds: float) -> int:
    return max(0, int(round(float(seconds) * 1_000_000)))


def gerar_capcut_draft(
    nome_projeto: str,
    itens: list[dict[str, Any]],
    destino_dir: Path,
) -> tuple[Path, int]:
    """Generates a CapCut Desktop draft directory (draft_content.json + draft_meta_info.json)."""
    if not itens:
        raise ValueError("Lista de videos vazia ao gerar projeto CapCut.")

    first_info = probe_video(Path(itens[0]["video"]))
    width = int(first_info.get("width") or 1920)
    height = int(first_info.get("height") or 1080)
    fps_val = round(float(first_info["fps"]), 3)

    materials_videos: list[dict[str, Any]] = []
    materials_texts: list[dict[str, Any]] = []
    video_segments: list[dict[str, Any]] = []
    text_segments: list[dict[str, Any]] = []
    meta_materials: list[dict[str, Any]] = []

    cursor_us = 0
    total_markers = 0
    now_us = int(time.time() * 1_000_000)

    for entry in itens:
        video_path = Path(entry["video"]).resolve()
        info = probe_video(video_path)
        dur_sec = max(0.1, float(info["duration"]))
        dur_us = _us(dur_sec)
        mat_id = str(uuid.uuid4()).upper()
        posix_path = str(video_path)

        materials_videos.append(
            {
                "id": mat_id,
                "path": posix_path,
                "material_name": video_path.name,
                "type": "video",
                "duration": dur_us,
                "width": int(info.get("width") or width),
                "height": int(info.get("height") or height),
                "has_audio": bool(info.get("audios")),
                "category_name": "local",
            }
        )
        meta_materials.append(
            {
                "id": mat_id,
                "file_Path": posix_path,
                "duration": dur_us,
                "width": int(info.get("width") or width),
                "height": int(info.get("height") or height),
                "extra_info": video_path.name,
                "metetype": "video",
                "create_time": int(time.time()),
            }
        )
        video_segments.append(
            {
                "id": str(uuid.uuid4()).upper(),
                "material_id": mat_id,
                "source_timerange": {"start": 0, "duration": dur_us},
                "target_timerange": {"start": cursor_us, "duration": dur_us},
                "speed": 1.0,
                "volume": 1.0,
                "visible": True,
            }
        )

        for marca in entry.get("marcadores") or []:
            in_seg = float(marca.get("in_seg", 0.0))
            if in_seg < 0 or in_seg > dur_sec:
                continue
            out_raw = marca.get("out_seg")
            out_seg = float(out_raw) if out_raw is not None else min(dur_sec, in_seg + 4.0)
            seg_dur_sec = max(1.0, min(dur_sec - in_seg, out_seg - in_seg))
            text_id = str(uuid.uuid4()).upper()
            titulo = str(marca.get("titulo") or "Destaque").strip()
            comentario = str(marca.get("comentario") or "").strip()
            label = f"{titulo} ({comentario})" if comentario else titulo

            materials_texts.append(
                {
                    "id": text_id,
                    "type": "text",
                    "content": json.dumps({"text": label, "styles": [{"fill": {"content": {"solid": {"color": [1.0, 0.85, 0.0]}}}}]}, ensure_ascii=False),
                    "font_size": 8.0,
                    "alignment": 1,
                }
            )
            text_segments.append(
                {
                    "id": str(uuid.uuid4()).upper(),
                    "material_id": text_id,
                    "target_timerange": {"start": cursor_us + _us(in_seg), "duration": _us(seg_dur_sec)},
                    "visible": True,
                }
            )
            total_markers += 1

        cursor_us += dur_us

    draft_id = str(uuid.uuid4()).upper()
    tracks = [
        {
            "id": str(uuid.uuid4()).upper(),
            "type": "video",
            "attribute": 0,
            "flag": 0,
            "segments": video_segments,
        }
    ]
    if text_segments:
        tracks.append(
            {
                "id": str(uuid.uuid4()).upper(),
                "type": "text",
                "attribute": 0,
                "flag": 0,
                "segments": text_segments,
            }
        )

    draft_content = {
        "id": draft_id,
        "name": nome_projeto,
        "duration": cursor_us,
        "fps": fps_val,
        "version": 360000,
        "canvas_config": {"width": width, "height": height, "ratio": "original"},
        "materials": {
            "videos": materials_videos,
            "texts": materials_texts,
            "audios": [],
            "effects": [],
        },
        "tracks": tracks,
    }

    draft_meta = {
        "draft_id": draft_id,
        "draft_name": nome_projeto,
        "draft_fold_path": str(destino_dir.resolve()),
        "draft_removable_storage_device": "",
        "tm_draft_create": now_us,
        "tm_draft_modified": now_us,
        "tm_duration": cursor_us,
        "draft_materials": [{"type": 0, "value": meta_materials}],
    }

    destino_dir.mkdir(parents=True, exist_ok=True)
    (destino_dir / "draft_content.json").write_text(
        json.dumps(draft_content, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (destino_dir / "draft_meta_info.json").write_text(
        json.dumps(draft_meta, indent=2, ensure_ascii=False), encoding="utf-8"
    )
    (destino_dir / "COMO_IMPORTAR_CAPCUT.txt").write_text(
        "Para abrir este projeto no CapCut Desktop (Windows):\n"
        "1. Feche o CapCut Desktop se estiver aberto.\n"
        f"2. Copie esta pasta ('{destino_dir.name}') para:\n"
        "   %LOCALAPPDATA%\\CapCut\\User Data\\Projects\\com.lveditor.draft\\\n"
        "3. Abra o CapCut Desktop — o projeto aparecera na lista inicial com a timeline e os marcadores.\n",
        encoding="utf-8",
    )
    return destino_dir, total_markers
