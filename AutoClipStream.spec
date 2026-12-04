# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller specification for AutoClipStream (--onedir Windows distribution)."""

from pathlib import Path
from PyInstaller.utils.hooks import collect_all, collect_data_files, collect_submodules

ROOT = Path(SPECPATH).resolve()

datas = [
    (str(ROOT / "scripts" / "app_ui.html"), "scripts"),
    (str(ROOT / "scripts" / "assets"), "scripts/assets"),
    (str(ROOT / "scripts" / "plugins"), "scripts/plugins"),
    (str(ROOT / "marketing"), "marketing"),
    (str(ROOT / "canais.example.json"), "."),
    (str(ROOT / "LICENSE"), "."),
]

# Apps das redes (credenciais OAuth) para a aba Publicar: ficam fora do git.
# Se existirem na raiz do projeto, vão junto no build e os usuários só precisam fazer login.
for _rede in ("youtube", "tiktok", "instagram"):
    if (ROOT / f"{_rede}_client.json").exists():
        datas.append((str(ROOT / f"{_rede}_client.json"), "."))

binaries = []

hiddenimports = [
    "config",
    "version",
    "env_manager",
    "update_manager",
    "tray_manager",
    "hardware_profile",
    "llama_manager",
    "chat_capture",
    "channel_avatar",
    "publisher",
    "redes_comum",
    "youtube_uploader",
    "tiktok_uploader",
    "instagram_uploader",
    "premiere_xml",
    "timeline_exporters",
    "auto_clip",
    "preparar_lote",
    "finalizar_lote",
    "cortar_marcadores",
    "editar_vertical",
    "gravar_lives",
    "plugins",
    "plugins.base",
    "plugins.scene_detector",
    "plugins.ocr_detector",
    "plugins.vision_gemma",
    "tkinter",
    "tkinter.filedialog",
]

for pkg in ("faster_whisper", "ctranslate2", "onnxruntime", "streamlink", "yt_dlp", "certifi", "PIL"):
    pkg_datas, pkg_bins, pkg_hidden = collect_all(pkg)
    datas += pkg_datas
    binaries += pkg_bins
    hiddenimports += pkg_hidden

for extra_pkg in ("tokenizers", "huggingface_hub"):
    datas += collect_data_files(extra_pkg)

hiddenimports += collect_submodules("av")
hiddenimports = sorted(set(hiddenimports))

a = Analysis(
    [str(ROOT / "scripts" / "stream_app.py")],
    pathex=[str(ROOT / "scripts")],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=["pytest", "IPython", "notebook", "matplotlib", "scipy", "pandas", "numba", "llvmlite", "librosa"],
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="AutoClipStream",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(ROOT / "scripts" / "assets" / "favicon.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="AutoClipStream",
)
