"""Native Windows System Tray icon manager using Win32 Shell_NotifyIconW via ctypes.

Avoids external GUI tray dependencies (such as pystray), keeps the background server
accessible from the taskbar notification area, and works in both source and frozen builds.
"""

from __future__ import annotations

import ctypes
import sys
import threading
import time
from ctypes import wintypes
from pathlib import Path
from typing import Callable

from config import BUNDLE_DIR, PROJECT_ROOT, SCRIPTS_DIR

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    user32 = ctypes.windll.user32
    shell32 = ctypes.windll.shell32
    kernel32 = ctypes.windll.kernel32

    LRESULT = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)

    WM_NULL = 0x0000
    WM_DESTROY = 0x0002
    WM_CLOSE = 0x0010
    WM_USER = 0x0400
    WM_TRAY_CALLBACK = WM_USER + 201
    WM_TRAY_REFRESH = WM_USER + 202
    WM_TRAY_BALLOON = WM_USER + 203

    SM_CXSMICON = 49
    SM_CYSMICON = 50

    WM_LBUTTONUP = 0x0202
    WM_LBUTTONDBLCLK = 0x0203
    WM_RBUTTONUP = 0x0205

    NIM_ADD = 0x00000000
    NIM_MODIFY = 0x00000001
    NIM_DELETE = 0x00000002

    NIF_MESSAGE = 0x00000001
    NIF_ICON = 0x00000002
    NIF_TIP = 0x00000004
    NIF_INFO = 0x00000010

    NIIF_INFO = 0x00000001

    IMAGE_ICON = 1
    LR_LOADFROMFILE = 0x00000010
    LR_DEFAULTSIZE = 0x00000040

    MF_STRING = 0x00000000
    MF_GRAYED = 0x00000001
    MF_SEPARATOR = 0x00000800

    TPM_LEFTALIGN = 0x0000
    TPM_RIGHTBUTTON = 0x0002
    TPM_NONOTIFY = 0x0080
    TPM_RETURNCMD = 0x0100

    CMD_OPEN = 1001
    CMD_OPEN_FOLDER = 1002
    CMD_CHECK_UPDATE = 1003
    CMD_STATUS = 1004
    CMD_EXIT = 1005

    class GUID(ctypes.Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", wintypes.BYTE * 8),
        ]

    class WNDCLASSEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.UINT),
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", wintypes.HINSTANCE),
            ("hIcon", wintypes.HICON),
            ("hCursor", wintypes.HANDLE),
            ("hbrBackground", wintypes.HBRUSH),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
            ("hIconSm", wintypes.HICON),
        ]

    class NOTIFYICONDATAW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", wintypes.HWND),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", wintypes.HICON),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uTimeoutOrVersion", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.DWORD),
            ("guidItem", GUID),
            ("hBalloonIcon", wintypes.HICON),
        ]

    user32.DefWindowProcW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.RegisterClassExW.argtypes = [ctypes.POINTER(WNDCLASSEXW)]
    user32.RegisterClassExW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        wintypes.HWND, wintypes.HMENU, wintypes.HINSTANCE, wintypes.LPVOID,
    ]
    user32.CreateWindowExW.restype = wintypes.HWND
    user32.DestroyWindow.argtypes = [wintypes.HWND]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = wintypes.BOOL
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.LoadImageW.argtypes = [
        wintypes.HINSTANCE, wintypes.LPCWSTR, wintypes.UINT,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.LoadImageW.restype = wintypes.HANDLE
    user32.LoadIconW.argtypes = [wintypes.HINSTANCE, wintypes.LPCWSTR]
    user32.LoadIconW.restype = wintypes.HICON
    user32.DestroyIcon.argtypes = [wintypes.HICON]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.CreatePopupMenu.argtypes = []
    user32.CreatePopupMenu.restype = wintypes.HMENU
    user32.AppendMenuW.argtypes = [wintypes.HMENU, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.TrackPopupMenuEx.argtypes = [
        wintypes.HMENU, wintypes.UINT, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.LPVOID
    ]
    user32.TrackPopupMenuEx.restype = wintypes.BOOL
    user32.DestroyMenu.argtypes = [wintypes.HMENU]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    user32.GetSystemMetrics.argtypes = [ctypes.c_int]
    user32.GetSystemMetrics.restype = ctypes.c_int
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wintypes.UINT
    shell32.Shell_NotifyIconW.argtypes = [wintypes.DWORD, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = wintypes.HMODULE


class TrayManager:
    """Manages a taskbar notification icon with context menu for AutoClipStream."""

    def __init__(
        self,
        *,
        on_open: Callable[[], None],
        on_open_folder: Callable[[], None],
        on_check_update: Callable[[], None],
        on_exit: Callable[[], None],
        get_status_text: Callable[[], str],
    ) -> None:
        self._on_open = on_open
        self._on_open_folder = on_open_folder
        self._on_check_update = on_check_update
        self._on_exit = on_exit
        self._get_status_text = get_status_text

        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self._hwnd: int = 0
        self._hicon: int = 0
        self._owns_icon: bool = False
        self._added: bool = False
        self._wndproc_ref: object = None
        self._taskbar_created_msg: int = 0
        self._tooltip: str = "AutoClipStream — Servidor ativo"
        self._pending_balloon: tuple[str, str, bool] | None = None
        self._last_open_ts: float = 0.0

    def start(self) -> None:
        """Starts the tray message loop thread on Windows."""
        if not IS_WINDOWS:
            return
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(
                target=self._run_loop,
                daemon=True,
                name="tray-win32",
            )
            self._thread.start()

    def stop(self) -> None:
        """Removes the tray icon and terminates the Win32 message loop."""
        if not IS_WINDOWS:
            return
        with self._lock:
            hwnd = self._hwnd
        if hwnd:
            try:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
            except Exception:
                pass

    def update_tooltip(self, tooltip: str) -> None:
        """Schedules a safe tooltip update on the tray owner thread."""
        if not IS_WINDOWS:
            return
        clean = (tooltip or "AutoClipStream")[:127]
        with self._lock:
            if clean == self._tooltip:
                return
            self._tooltip = clean
            hwnd = self._hwnd
        if hwnd:
            try:
                user32.PostMessageW(hwnd, WM_TRAY_REFRESH, 0, 0)
            except Exception:
                pass

    def show_balloon(self, title: str, message: str, *, is_error: bool = False) -> None:
        """Schedules a tray toast balloon notification on the tray owner thread."""
        if not IS_WINDOWS:
            return
        with self._lock:
            self._pending_balloon = ((title or "AutoClipStream")[:63], (message or "")[:255], bool(is_error))
            hwnd = self._hwnd
        if hwnd:
            try:
                user32.PostMessageW(hwnd, WM_TRAY_BALLOON, 0, 0)
            except Exception:
                pass

    def _trigger_open(self) -> None:
        now = time.monotonic()
        with self._lock:
            if (now - self._last_open_ts) < 0.8:
                return
            self._last_open_ts = now
        self._run_async(self._on_open)

    def _load_icon_handle(self) -> tuple[int, bool]:
        sm_x = max(16, int(user32.GetSystemMetrics(SM_CXSMICON) or 16))
        sm_y = max(16, int(user32.GetSystemMetrics(SM_CYSMICON) or 16))
        ico_candidates = [
            SCRIPTS_DIR / "assets" / "favicon.ico",
            BUNDLE_DIR / "scripts" / "assets" / "favicon.ico",
            PROJECT_ROOT / "scripts" / "assets" / "favicon.ico",
            Path(sys.executable).resolve().parent / "scripts" / "assets" / "favicon.ico",
        ]
        for cand in ico_candidates:
            if cand.exists():
                hicon = user32.LoadImageW(
                    None,
                    str(cand),
                    IMAGE_ICON,
                    sm_x,
                    sm_y,
                    LR_LOADFROMFILE,
                )
                if hicon:
                    return int(hicon), True
        default_icon = user32.LoadIconW(None, ctypes.cast(32512, wintypes.LPCWSTR))
        return int(default_icon or 0), False

    def _notify_icon(self, action: int, *, include_tip: bool = True) -> bool:
        if not self._hwnd:
            return False
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        flags = 0
        if action == NIM_ADD:
            flags = NIF_MESSAGE | NIF_TIP
            if self._hicon:
                flags |= NIF_ICON
                nid.hIcon = self._hicon
            nid.uCallbackMessage = WM_TRAY_CALLBACK
        elif action == NIM_MODIFY and include_tip:
            flags = NIF_TIP
        nid.uFlags = flags
        nid.szTip = self._tooltip[:127]
        return bool(shell32.Shell_NotifyIconW(action, ctypes.byref(nid)))

    def _notify_balloon(self, title: str, message: str, is_error: bool) -> bool:
        if not self._hwnd or not self._added:
            return False
        nid = NOTIFYICONDATAW()
        nid.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
        nid.hWnd = self._hwnd
        nid.uID = 1
        nid.uFlags = NIF_INFO
        nid.szInfoTitle = title[:63]
        nid.szInfo = message[:255]
        nid.dwInfoFlags = 0x00000003 if is_error else NIIF_INFO
        nid.uTimeoutOrVersion = 4000
        return bool(shell32.Shell_NotifyIconW(NIM_MODIFY, ctypes.byref(nid)))

    def _show_context_menu(self, hwnd: int) -> None:
        menu = user32.CreatePopupMenu()
        if not menu:
            return
        try:
            status_line = (self._get_status_text() or "Servidor ativo")[:80]
            user32.AppendMenuW(menu, MF_STRING | MF_GRAYED, CMD_STATUS, status_line)
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, CMD_OPEN, "Abrir AutoClipStream")
            user32.AppendMenuW(menu, MF_STRING, CMD_OPEN_FOLDER, "Abrir Pasta de Gravações")
            user32.AppendMenuW(menu, MF_STRING, CMD_CHECK_UPDATE, "Verificar Atualizações")
            user32.AppendMenuW(menu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(menu, MF_STRING, CMD_EXIT, "Encerrar Servidor e Gravações")

            pt = wintypes.POINT()
            user32.GetCursorPos(ctypes.byref(pt))
            user32.SetForegroundWindow(hwnd)
            cmd = user32.TrackPopupMenuEx(
                menu,
                TPM_LEFTALIGN | TPM_RIGHTBUTTON | TPM_NONOTIFY | TPM_RETURNCMD,
                pt.x,
                pt.y,
                hwnd,
                None,
            )
            user32.PostMessageW(hwnd, WM_NULL, 0, 0)
        finally:
            user32.DestroyMenu(menu)

        if cmd == CMD_OPEN:
            self._run_async(self._on_open)
        elif cmd == CMD_OPEN_FOLDER:
            self._run_async(self._on_open_folder)
        elif cmd == CMD_CHECK_UPDATE:
            self._run_async(self._on_check_update)
        elif cmd == CMD_EXIT:
            self._run_async(self._on_exit)

    @staticmethod
    def _run_async(fn: Callable[[], None]) -> None:
        threading.Thread(target=fn, daemon=True).start()

    def _run_loop(self) -> None:
        try:
            hinst = kernel32.GetModuleHandleW(None)
            class_name = f"AutoClipStreamTray_{threading.get_ident()}"
            self._taskbar_created_msg = user32.RegisterWindowMessageW("TaskbarCreated")

            def _wnd_proc(hwnd, msg, wparam, lparam):
                if msg == self._taskbar_created_msg and self._taskbar_created_msg:
                    self._added = self._notify_icon(NIM_ADD)
                    return 0
                if msg == WM_TRAY_CALLBACK:
                    event = int(lparam) & 0xFFFF
                    if event in (WM_LBUTTONUP, WM_LBUTTONDBLCLK):
                        self._trigger_open()
                        return 0
                    if event == WM_RBUTTONUP:
                        self._show_context_menu(hwnd)
                        return 0
                elif msg == WM_TRAY_REFRESH:
                    if self._added:
                        self._notify_icon(NIM_MODIFY, include_tip=True)
                    return 0
                elif msg == WM_TRAY_BALLOON:
                    with self._lock:
                        payload = self._pending_balloon
                        self._pending_balloon = None
                    if payload and self._added:
                        self._notify_balloon(*payload)
                    return 0
                elif msg == WM_CLOSE:
                    user32.DestroyWindow(hwnd)
                    return 0
                elif msg == WM_DESTROY:
                    if self._added:
                        self._notify_icon(NIM_DELETE, include_tip=False)
                        self._added = False
                    user32.PostQuitMessage(0)
                    return 0
                return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

            self._wndproc_ref = WNDPROC(_wnd_proc)
            wc = WNDCLASSEXW()
            wc.cbSize = ctypes.sizeof(WNDCLASSEXW)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.lpszClassName = class_name
            if not user32.RegisterClassExW(ctypes.byref(wc)):
                return

            hwnd = user32.CreateWindowExW(
                0,
                class_name,
                "AutoClipStreamTray",
                0,
                0,
                0,
                0,
                0,
                None,
                None,
                hinst,
                None,
            )
            if not hwnd:
                return

            with self._lock:
                self._hwnd = int(hwnd)
            self._hicon, self._owns_icon = self._load_icon_handle()
            self._added = self._notify_icon(NIM_ADD)

            msg = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(ctypes.byref(msg))
                user32.DispatchMessageW(ctypes.byref(msg))
        except Exception:
            pass
        finally:
            if self._added:
                self._notify_icon(NIM_DELETE, include_tip=False)
                self._added = False
            if self._hicon and self._owns_icon:
                try:
                    user32.DestroyIcon(self._hicon)
                except Exception:
                    pass
            with self._lock:
                self._hwnd = 0
                self._hicon = 0
                self._owns_icon = False
