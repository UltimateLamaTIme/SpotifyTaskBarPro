"""
Spotify Mini Bar
Sleek, compact, floating Spotify mini player for Windows.
Features:
- Global Hotkey: Alt + N to toggle visibility (show / hide)
- Draggable anywhere on screen with position memory
- Transparency toggle button (normal glass mode / ghost mode with hover reveal)
- Album artwork display (live thumbnail from Spotify)
- Track info with smooth marquee for long titles
- Native media controls: Previous, Play/Pause, Next, Seek on progress bar
- System tray icon with quick actions
"""

import sys
import os
import json
import time
import math
import queue
from collections import deque
import ctypes
import asyncio
import threading
import gc
import subprocess

from PyQt6.QtWidgets import (
    QApplication, QWidget, QLabel, QHBoxLayout, QVBoxLayout,
    QSystemTrayIcon, QMenu, QToolTip, QLineEdit, QScrollArea, QFrame,
    QPushButton, QGraphicsDropShadowEffect, QInputDialog, QSlider
)
from PyQt6.QtCore import (
    Qt, QThread, pyqtSignal, QPoint, QPointF, QRect, QRectF,
    QPropertyAnimation, QVariantAnimation, QEasingCurve, QTimer, QSize, QSharedMemory,
    QObject, QEvent
)
from PyQt6.QtGui import (
    QPainter, QColor, QPen, QBrush, QPixmap, QPainterPath,
    QFont, QFontMetrics, QIcon, QPolygonF, QCursor
)

IS_WINDOWS = sys.platform == "win32"

if IS_WINDOWS:
    from ctypes import wintypes

    # Windows Media Transport Controls (Native winrt with winsdk fallback)
    try:
        import winrt.windows.media.control as _wmc
        import winrt.windows.storage.streams as _wss
        GlobalSystemMediaTransportControlsSessionManager = _wmc.GlobalSystemMediaTransportControlsSessionManager
        GlobalSystemMediaTransportControlsSessionPlaybackStatus = _wmc.GlobalSystemMediaTransportControlsSessionPlaybackStatus
        DataReader = _wss.DataReader
    except ImportError:
        from winsdk.windows.media.control import (
            GlobalSystemMediaTransportControlsSessionManager,
            GlobalSystemMediaTransportControlsSessionPlaybackStatus
        )
        from winsdk.windows.storage.streams import DataReader

# Windows API constants for Global Hotkey
user32 = ctypes.windll.user32 if IS_WINDOWS else None
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
MOD_ALT = 0x0001
VK_N = ord('N')
HOTKEY_ID = 4242

# Ensure SetWindowPos 64-bit safe signature
try:
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        ctypes.c_uint
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
except Exception:
    pass

CONFIG_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "config.json")


# ---- Physical-pixel window positioning (mixed-DPI safe) ----
# Qt's logical coordinates have gaps and different scales when monitors use different scaling
# (e.g. a 175% laptop next to a 100% monitor). Dragging with Qt's move() across them made the bar
# jump ahead of the mouse, fight itself and even land off-screen. Dragging and throwing therefore
# work in physical pixels through Win32, the same way Windows drags normal windows; Windows then
# tells Qt about the monitor change and Qt rescales the bar by itself.
if IS_WINDOWS:
    class _MONITORINFO(ctypes.Structure):
        _fields_ = [("cbSize", wintypes.DWORD), ("rcMonitor", wintypes.RECT),
                    ("rcWork", wintypes.RECT), ("dwFlags", wintypes.DWORD)]


    try:
        user32.MonitorFromPoint.argtypes = [wintypes.POINT, wintypes.DWORD]
        user32.MonitorFromPoint.restype = wintypes.HMONITOR
        user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(_MONITORINFO)]
        user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    except Exception:
        pass


def phys_cursor():
    if not IS_WINDOWS:
        pos = QCursor.pos()
        return pos.x(), pos.y()
    pt = wintypes.POINT()
    user32.GetCursorPos(ctypes.byref(pt))
    return pt.x, pt.y


def phys_window_rect(hwnd):
    if not IS_WINDOWS:
        rect = QWidget.find(hwnd).frameGeometry()
        return rect.x(), rect.y(), rect.x() + rect.width(), rect.y() + rect.height()
    r = wintypes.RECT()
    user32.GetWindowRect(hwnd, ctypes.byref(r))
    return r.left, r.top, r.right, r.bottom


def phys_work_area(x, y):
    """Work area (excluding taskbar) of the monitor nearest to physical point (x, y)."""
    if not IS_WINDOWS:
        screen = QApplication.screenAt(QPoint(round(x), round(y))) or QApplication.primaryScreen()
        rect = screen.availableGeometry()
        return rect.x(), rect.y(), rect.x() + rect.width(), rect.y() + rect.height()
    mon = user32.MonitorFromPoint(wintypes.POINT(int(x), int(y)), 2)  # MONITOR_DEFAULTTONEAREST
    mi = _MONITORINFO()
    mi.cbSize = ctypes.sizeof(_MONITORINFO)
    user32.GetMonitorInfoW(mon, ctypes.byref(mi))
    w = mi.rcWork
    return w.left, w.top, w.right, w.bottom


def make_topmost(hwnd):
    if not IS_WINDOWS:
        return
    HWND_TOPMOST, SWP_NOMOVE, SWP_NOSIZE, SWP_NOACTIVATE = -1, 0x0002, 0x0001, 0x0010
    user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)


def visible_tooltips():
    return [w for w in QApplication.topLevelWidgets()
            if w.isVisible() and w.metaObject().className() == "QTipLabel"]


class TooltipOnTopFilter(QObject):
    """Button tooltips are ordinary pop-ups, but the bar is forced topmost every second, so they
    could appear behind it. Make every tooltip topmost as it is shown."""
    def eventFilter(self, obj, event):
        if event.type() == QEvent.Type.Show and obj.isWidgetType() and obj.metaObject().className() == "QTipLabel":
            try:
                make_topmost(int(obj.winId()))
            except Exception:
                pass
        return False


def phys_move(hwnd, x, y):
    if not IS_WINDOWS:
        QWidget.find(hwnd).move(round(x), round(y))
        return
    SWP_NOSIZE, SWP_NOZORDER, SWP_NOACTIVATE = 0x0001, 0x0004, 0x0010
    user32.SetWindowPos(hwnd, None, int(round(x)), int(round(y)), 0, 0, SWP_NOSIZE | SWP_NOZORDER | SWP_NOACTIVATE)


def change_volume(delta=0, absolute=None, read_only=False):
    """
    Adjusts Spotify volume by delta (e.g. +0.05 or -0.05) via pycaw (imported on-demand).
    Falls back to system master volume if Spotify session isn't available.
    Returns (percentage_int, target_name_str).
    """
    try:
        import comtypes
        from pycaw.pycaw import AudioUtilities, ISimpleAudioVolume, IAudioEndpointVolume
        comtypes.CoInitialize()
        try:
            sessions = AudioUtilities.GetAllSessions()
            for s in sessions:
                if s.Process and 'spotify' in s.Process.name().lower():
                    vol = s._ctl.QueryInterface(ISimpleAudioVolume)
                    current = vol.GetMasterVolume()
                    new_vol = max(0.0, min(1.0, current + delta if absolute is None else absolute))
                    if not read_only:
                        vol.SetMasterVolume(new_vol, None)
                    return int(round(new_vol * 100)), 'Spotify'
            # Fallback to system endpoint
            devices = AudioUtilities.GetSpeakers()
            endpoint = devices.Activate(IAudioEndpointVolume._iid_, comtypes.CLSCTX_ALL, None)
            vol = endpoint.QueryInterface(IAudioEndpointVolume)
            current = vol.GetMasterVolumeLevelScalar()
            new_vol = max(0.0, min(1.0, current + delta if absolute is None else absolute))
            if not read_only:
                vol.SetMasterVolumeLevelScalar(new_vol, None)
            return int(round(new_vol * 100)), 'System'
        finally:
            comtypes.CoUninitialize()
    except Exception:
        return None, None


class PlaylistWorker(QThread):
    """
    Runs playlist_helper.py (Spotify Web API) in an isolated subprocess, on demand.
    The bar process never loads the API code or keeps any HTTP connections open.
    """
    result_ready = pyqtSignal(str, dict)  # (command, result)

    def __init__(self, command, args=None, timeout=25):
        super().__init__()
        self.command = command
        self.args = [str(a) for a in (args or [])]
        self.timeout = timeout
        self.proc = None
        self.cancelled = False

    def cancel(self):
        """Stops the helper (e.g. a sign-in still waiting in the browser) without reporting a result."""
        self.cancelled = True
        proc = self.proc
        if proc and proc.poll() is None:
            try:
                proc.kill()
            except Exception:
                pass
        self.wait(2000)

    def run(self):
        data = None
        try:
            helper_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "playlist_helper.py")
            startupinfo = None
            if sys.platform == 'win32':
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = 0
            env = os.environ.copy()
            env['PYTHONIOENCODING'] = 'utf-8'
            self.proc = subprocess.Popen(
                [sys.executable, "-S", helper_path, self.command] + self.args,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                startupinfo=startupinfo,
                env=env
            )
            try:
                stdout, _ = self.proc.communicate(timeout=self.timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.communicate()
                raise
            if self.cancelled:
                return
            text = stdout.decode('utf-8', errors='replace').strip()
            for line in text.splitlines():
                line = line.strip()
                if line.startswith('{') and line.endswith('}'):
                    try:
                        data = json.loads(line)
                        break
                    except Exception:
                        pass
        except subprocess.TimeoutExpired:
            data = {'success': False, 'message': 'Spotify took too long'}
        except Exception as e:
            data = {'success': False, 'message': str(e)[:40]}
        if self.cancelled:
            return
        self.result_ready.emit(self.command, data or {'success': False, 'message': 'No response from helper'})


class MobileModeWorker(QThread):
    """
    Phone mode: keeps one playlist_helper.py "watch" subprocess alive while the toggle is on.
    The helper polls the Spotify account (any device, e.g. a phone) and streams JSON lines back;
    control commands are written to its stdin. When phone mode is off, nothing runs.
    """
    state_received = pyqtSignal(dict)

    def __init__(self):
        super().__init__()
        self.proc = None
        self._lock = threading.Lock()

    def run(self):
        try:
            helper_path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "playlist_helper.py")
            startupinfo = None
            if sys.platform == 'win32':
                startupinfo = subprocess.STARTUPINFO()
                startupinfo.dwFlags |= subprocess.STARTF_USESHOWWINDOW
                startupinfo.wShowWindow = 0
            env = os.environ.copy()
            env['PYTHONIOENCODING'] = 'utf-8'
            with self._lock:
                self.proc = subprocess.Popen(
                    # -S: stdlib only, skip site-packages scan; below-normal priority so it never competes with games
                    [sys.executable, "-S", helper_path, "watch"],
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    startupinfo=startupinfo,
                    creationflags=getattr(subprocess, 'BELOW_NORMAL_PRIORITY_CLASS', 0),
                    env=env
                )
            for raw in self.proc.stdout:
                line = raw.decode('utf-8', errors='replace').strip()
                if line.startswith('{') and line.endswith('}'):
                    try:
                        self.state_received.emit(json.loads(line))
                    except Exception:
                        pass
        except Exception as e:
            self.state_received.emit({"type": "error", "message": str(e)[:40]})
        finally:
            self.state_received.emit({"type": "stopped"})

    def send(self, cmd, arg=None):
        with self._lock:
            proc = self.proc
        if proc and proc.poll() is None and proc.stdin:
            try:
                line = cmd if arg is None else f"{cmd} {arg}"
                proc.stdin.write((line + "\n").encode('utf-8'))
                proc.stdin.flush()
            except Exception:
                pass

    def stop(self):
        with self._lock:
            proc = self.proc
        if proc and proc.poll() is None:
            try:
                proc.stdin.close()  # Helper sees EOF and exits on its own
                proc.wait(timeout=2)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
        self.wait(2000)


PLAYLIST_MENU_STYLE = """
    QMenu {
        background-color: rgba(18, 18, 22, 250);
        border: 1px solid rgba(255, 255, 255, 26);
        border-radius: 10px;
        padding: 6px 4px;
        color: #FFFFFF;
        font-family: 'Segoe UI';
        font-size: 12px;
    }
    QMenu::item {
        padding: 6px 18px 6px 12px;
        border-radius: 6px;
        margin: 1px 2px;
    }
    QMenu::item:selected {
        background-color: rgba(29, 185, 84, 60);
        color: #FFFFFF;
    }
    QMenu::item:disabled {
        color: #8E8E93;
    }
    QMenu::separator {
        height: 1px;
        background: rgba(255, 255, 255, 22);
        margin: 4px 8px;
    }
"""


def load_config():
    defaults = {
        "x": -1,
        "y": -1,
        "is_transparent": False,
        "opacity_normal": 0.96,
        "opacity_transparent": 0.35,
        "spotify_client_id": "",
        "mobile_mode": False
    }
    if os.path.exists(CONFIG_FILE):
        try:
            with open(CONFIG_FILE, "r", encoding="utf-8") as f:
                data = json.load(f)
                defaults.update(data)
        except Exception:
            pass
    return defaults


def save_config(cfg):
    try:
        with open(CONFIG_FILE, "w", encoding="utf-8") as f:
            json.dump(cfg, f, indent=2)
    except Exception:
        pass


class LyricsWorker(QThread):
    """Fetches song lyrics asynchronously from LRCLIB without blocking the UI."""
    lyrics_loaded = pyqtSignal(dict)  # {"title": ..., "artist": ..., "plain": ..., "synced": ...}

    def __init__(self, title, artist):
        super().__init__()
        self.title = title
        self.artist = artist

    def run(self):
        import urllib.request
        import urllib.parse
        cleaned_title = self.title
        for cut in [" - ", " (", " [", " feat.", " ft."]:
            if cut in cleaned_title:
                cleaned_title = cleaned_title.split(cut)[0]
        cleaned_title = cleaned_title.strip()

        cleaned_artist = self.artist.split(",")[0].split("&")[0].strip()

        # 1. Try exact get
        result = None
        try:
            url = f"https://lrclib.net/api/get?track_name={urllib.parse.quote(cleaned_title)}&artist_name={urllib.parse.quote(cleaned_artist)}"
            req = urllib.request.Request(url, headers={"User-Agent": "SpotifyMiniBar/1.0"})
            with urllib.request.urlopen(req, timeout=4.5) as resp:
                data = json.loads(resp.read().decode("utf-8"))
                if data.get("plainLyrics") or data.get("syncedLyrics"):
                    result = {
                        "title": self.title,
                        "artist": self.artist,
                        "plain": data.get("plainLyrics", ""),
                        "synced": data.get("syncedLyrics", "")
                    }
        except Exception:
            pass

        # 2. If not found, try search
        if self.isInterruptionRequested():
            return
        if not result:
            try:
                query = f"{cleaned_title} {cleaned_artist}".strip()
                url = f"https://lrclib.net/api/search?q={urllib.parse.quote(query)}"
                req = urllib.request.Request(url, headers={"User-Agent": "SpotifyMiniBar/1.0"})
                with urllib.request.urlopen(req, timeout=4.5) as resp:
                    items = json.loads(resp.read().decode("utf-8"))
                    for item in items:
                        if item.get("plainLyrics") or item.get("syncedLyrics"):
                            result = {
                                "title": self.title,
                                "artist": self.artist,
                                "plain": item.get("plainLyrics", ""),
                                "synced": item.get("syncedLyrics", "")
                            }
                            break
            except Exception:
                pass

        if not result:
            result = {
                "title": self.title,
                "artist": self.artist,
                "plain": "Lyrics could not be found for this track.\nEnjoy the music!",
                "synced": ""
            }

        self.lyrics_loaded.emit(result)


class HotkeyWorker(QThread):
    """Listens for global Alt + N hotkey using Windows RegisterHotKey in a background message loop."""
    hotkey_pressed = pyqtSignal()

    def __init__(self):
        super().__init__()
        self.thread_id = None
        self._running = True

    def run(self):
        self.thread_id = ctypes.windll.kernel32.GetCurrentThreadId()
        # Register Alt + N
        user32.RegisterHotKey(0, HOTKEY_ID, MOD_ALT, VK_N)
        msg = wintypes.MSG()
        while self._running:
            ret = user32.GetMessageW(ctypes.byref(msg), 0, 0, 0)
            if ret == 0 or ret == -1:
                break
            if msg.message == WM_HOTKEY and msg.wParam == HOTKEY_ID:
                self.hotkey_pressed.emit()
            elif msg.message == WM_QUIT:
                break
        user32.UnregisterHotKey(0, HOTKEY_ID)

    def stop(self):
        self._running = False
        if self.thread_id:
            user32.PostThreadMessageW(self.thread_id, WM_QUIT, 0, 0)
        self.wait(1000)


class SpotifyWorker(QThread):
    """
    Communicates with Windows GlobalSystemMediaTransportControlsSessionManager
    to monitor Spotify track details, cover art, timeline and execute media commands.
    """
    state_updated = pyqtSignal(dict)

    def __init__(self):
        super().__init__()
        self._running = True
        self.cmd_queue = queue.Queue()
        self.last_track_key = None
        self.cached_thumbnail_bytes = None
        self._last_playing = False
        self.remote_playing = False  # Set by the bar while phone mode shows a playing phone
        self.compact = False         # Set by the bar while it is in compact (Alt + N) mode

    def send_command(self, cmd, arg=None):
        self.cmd_queue.put((cmd, arg))

    def stop(self):
        self._running = False
        self.wait(1000)

    def run(self):
        asyncio.run(self._main_loop())

    async def _main_loop(self):
        manager = None
        while self._running:
            try:
                if manager is None:
                    manager = await GlobalSystemMediaTransportControlsSessionManager.request_async()

                # Process any pending control commands first
                while not self.cmd_queue.empty():
                    cmd, arg = self.cmd_queue.get_nowait()
                    await self._execute_command(manager, cmd, arg)

                # Query Spotify session
                sessions = manager.get_sessions()
                spotify_session = None
                for s in sessions:
                    if 'spotify' in s.source_app_user_model_id.lower():
                        spotify_session = s
                        break

                if not spotify_session:
                    self._last_playing = False
                    self.last_track_key = None
                    self.cached_thumbnail_bytes = None
                    self.state_updated.emit({
                        "is_active": False,
                        "title": "Waiting for Spotify...",
                        "artist": "Open Spotify to play",
                        "album": "",
                        "is_playing": False,
                        "can_play_pause": False,
                        "can_next": False,
                        "can_prev": False,
                        "position_sec": 0.0,
                        "duration_sec": 0.0,
                        "thumbnail_bytes": None
                    })
                else:
                    # Session found, read info
                    pinfo = spotify_session.get_playback_info()
                    is_playing = (pinfo.playback_status == GlobalSystemMediaTransportControlsSessionPlaybackStatus.PLAYING)
                    self._last_playing = is_playing
                    controls = pinfo.controls

                    # Timeline info
                    tinfo = spotify_session.get_timeline_properties()
                    pos_sec = tinfo.position.total_seconds() if tinfo else 0.0
                    dur_sec = tinfo.end_time.total_seconds() if tinfo else 0.0

                    # Media properties (title, artist, thumbnail)
                    media_props = await spotify_session.try_get_media_properties_async()
                    title = media_props.title if media_props else ""
                    artist = media_props.artist if media_props else ""
                    album = media_props.album_title if media_props else ""

                    track_key = f"{title}||{artist}"
                    thumb_bytes = self.cached_thumbnail_bytes
                    if track_key != self.last_track_key:
                        self.last_track_key = track_key
                        if media_props and media_props.thumbnail:
                            try:
                                stream = await media_props.thumbnail.open_read_async()
                                size = stream.size
                                reader = DataReader(stream)
                                await reader.load_async(size)
                                buf = bytearray(size)
                                reader.read_bytes(buf)
                                thumb_bytes = bytes(buf)
                                self.cached_thumbnail_bytes = thumb_bytes
                            except Exception:
                                thumb_bytes = None
                                self.cached_thumbnail_bytes = None
                        else:
                            thumb_bytes = None
                            self.cached_thumbnail_bytes = None

                    self.state_updated.emit({
                        "is_active": True,
                        "title": title or "Unknown Track",
                        "artist": artist or "Unknown Artist",
                        "album": album or "",
                        "is_playing": is_playing,
                        "can_play_pause": controls.is_play_pause_toggle_enabled if controls else True,
                        "can_next": controls.is_next_enabled if controls else True,
                        "can_prev": controls.is_previous_enabled if controls else True,
                        "position_sec": pos_sec,
                        "duration_sec": dur_sec,
                        "thumbnail_bytes": thumb_bytes
                    })

            except Exception:
                manager = None  # Reconnect on next loop if error occurred

            # 0.35 s while playing (smooth progress bar); 1 s when paused or Spotify is closed.
            # Sleep in short steps so button presses are still handled within ~0.1 s.
            # Compact mode hides the progress bar, so 1 s is plenty there too.
            delay = 0.35 if ((self._last_playing or self.remote_playing) and not self.compact) else 1.0
            waited = 0.0
            while waited < delay and self._running and self.cmd_queue.empty():
                await asyncio.sleep(0.1)
                waited += 0.1

    async def _execute_command(self, manager, cmd, arg):
        if not manager:
            return
        sessions = manager.get_sessions()
        spotify_session = None
        for s in sessions:
            if 'spotify' in s.source_app_user_model_id.lower():
                spotify_session = s
                break

        if not spotify_session:
            # Fallback to Windows Media Keys
            if cmd == "toggle_play":
                user32.keybd_event(0xB3, 0, 0, 0)
                user32.keybd_event(0xB3, 0, 2, 0)
            elif cmd == "next":
                user32.keybd_event(0xB0, 0, 0, 0)
                user32.keybd_event(0xB0, 0, 2, 0)
            elif cmd == "prev":
                user32.keybd_event(0xB1, 0, 0, 0)
                user32.keybd_event(0xB1, 0, 2, 0)
            return

        try:
            if cmd == "toggle_play":
                await spotify_session.try_toggle_play_pause_async()
            elif cmd == "next":
                await spotify_session.try_skip_next_async()
            elif cmd == "prev":
                await spotify_session.try_skip_previous_async()
            elif cmd == "seek" and arg is not None:
                # Seek takes time in 100-nanosecond units (1 sec = 10,000,000)
                pos_units = int(arg * 10000000)
                await spotify_session.try_change_playback_position_async(pos_units)
        except Exception:
            pass


class HoverIconButton(QWidget):
    """Crisp vector icon button with clean hover/press animations."""
    clicked = pyqtSignal()

    def __init__(self, icon_type="play", size=24, parent=None):
        super().__init__(parent)
        self.icon_type = icon_type
        self.btn_size = size
        self.setFixedSize(size, size)
        self.is_hovered = False
        self.is_pressed = False
        self.is_active = False  # Used for toggle state (e.g. transparency on/off)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def enterEvent(self, event):
        self.is_hovered = True
        self.update()
        super().enterEvent(event)

    def leaveEvent(self, event):
        self.is_hovered = False
        self.is_pressed = False
        self.update()
        super().leaveEvent(event)

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            self.is_pressed = True
            self.update()
            event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.is_pressed:
            self.is_pressed = False
            self.update()
            self.clicked.emit()
            event.accept()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()

        # Background rendering
        if self.icon_type in ("play", "pause"):
            # Circular Spotify Green button
            bg_color = QColor("#1ED760") if self.is_hovered else QColor("#1DB954")
            if self.is_pressed:
                bg_color = QColor("#169C46")
            painter.setBrush(QBrush(bg_color))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))

            # Icon color is high-contrast deep obsidian
            icon_color = QColor("#121212")
            painter.setBrush(QBrush(icon_color))
            painter.setPen(Qt.PenStyle.NoPen)

            if self.icon_type == "play":
                # Play triangle
                cx, cy = w / 2.0, h / 2.0
                poly = QPolygonF([
                    QPointF(cx - 3.5, cy - 5.5),
                    QPointF(cx + 5.5, cy),
                    QPointF(cx - 3.5, cy + 5.5)
                ])
                painter.drawPolygon(poly)
            else:
                # Pause two rounded bars
                cx, cy = w / 2.0, h / 2.0
                bar_w, bar_h = 3.0, 10.0
                gap = 2.5
                painter.drawRoundedRect(QRectF(cx - bar_w - gap / 2, cy - bar_h / 2, bar_w, bar_h), 1.0, 1.0)
                painter.drawRoundedRect(QRectF(cx + gap / 2, cy - bar_h / 2, bar_w, bar_h), 1.0, 1.0)

        elif self.icon_type in ("prev", "next"):
            # Subtle dark circular hover background
            if self.is_hovered:
                painter.setBrush(QBrush(QColor(255, 255, 255, 20)))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))

            icon_color = QColor("#FFFFFF") if self.is_hovered else QColor("#B3B3B3")
            if self.is_pressed:
                icon_color = QColor("#888888")
            painter.setBrush(QBrush(icon_color))
            painter.setPen(Qt.PenStyle.NoPen)

            cx, cy = w / 2.0, h / 2.0
            if self.icon_type == "prev":
                # Vertical bar + left triangle
                bar_rect = QRectF(cx - 5.5, cy - 4.5, 1.8, 9.0)
                painter.drawRoundedRect(bar_rect, 0.5, 0.5)
                poly = QPolygonF([
                    QPointF(cx + 4.5, cy - 5.0),
                    QPointF(cx - 2.5, cy),
                    QPointF(cx + 4.5, cy + 5.0)
                ])
                painter.drawPolygon(poly)
            else:
                # Right triangle + vertical bar
                poly = QPolygonF([
                    QPointF(cx - 4.5, cy - 5.0),
                    QPointF(cx + 2.5, cy),
                    QPointF(cx - 4.5, cy + 5.0)
                ])
                painter.drawPolygon(poly)
                bar_rect = QRectF(cx + 3.7, cy - 4.5, 1.8, 9.0)
                painter.drawRoundedRect(bar_rect, 0.5, 0.5)

        elif self.icon_type == "transparency":
            # Glass / Opacity icon: half-filled circle with sleek rim
            if self.is_hovered or self.is_active:
                bg_col = QColor(29, 185, 84, 30) if self.is_active else QColor(255, 255, 255, 20)
                painter.setBrush(QBrush(bg_col))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))

            stroke_color = QColor("#1DB954") if self.is_active else (QColor("#FFFFFF") if self.is_hovered else QColor("#A0A0A5"))
            cx, cy = w / 2.0, h / 2.0
            radius = 5.5

            # Circle outline
            painter.setPen(QPen(stroke_color, 1.4))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawEllipse(QPointF(cx, cy), radius, radius)

            # Filled right half
            path = QPainterPath()
            path.moveTo(cx, cy - radius)
            path.arcTo(QRectF(cx - radius, cy - radius, radius * 2, radius * 2), 90, -180)
            path.closeSubpath()
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(stroke_color))
            painter.drawPath(path)

        elif self.icon_type == "vol_down":
            if self.is_hovered:
                painter.setBrush(QBrush(QColor(255, 255, 255, 20)))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))

            icon_col = QColor("#FFFFFF") if self.is_hovered else QColor("#8E8E93")
            if self.is_pressed:
                icon_col = QColor("#555555")
            painter.setPen(QPen(icon_col, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            cx, cy = w / 2.0, h / 2.0
            painter.drawLine(QPointF(cx - 4.0, cy), QPointF(cx + 4.0, cy))

        elif self.icon_type == "vol_up":
            if self.is_hovered:
                painter.setBrush(QBrush(QColor(255, 255, 255, 20)))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))

            icon_col = QColor("#FFFFFF") if self.is_hovered else QColor("#8E8E93")
            if self.is_pressed:
                icon_col = QColor("#555555")
            painter.setPen(QPen(icon_col, 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            cx, cy = w / 2.0, h / 2.0
            painter.drawLine(QPointF(cx - 4.0, cy), QPointF(cx + 4.0, cy))
            painter.drawLine(QPointF(cx, cy - 4.0), QPointF(cx, cy + 4.0))

        elif self.icon_type == "add_playlist":
            # Playlist-add icon: three list lines with a plus, green while busy
            if self.is_hovered or self.is_active:
                bg_col = QColor(29, 185, 84, 30) if self.is_active else QColor(255, 255, 255, 20)
                painter.setBrush(QBrush(bg_col))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))

            icon_col = QColor("#1DB954") if self.is_active else (QColor("#FFFFFF") if self.is_hovered else QColor("#A0A0A5"))
            if self.is_pressed:
                icon_col = QColor("#555555")
            painter.setPen(QPen(icon_col, 1.5, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            cx, cy = w / 2.0, h / 2.0
            painter.drawLine(QPointF(cx - 5.5, cy - 4.0), QPointF(cx + 2.5, cy - 4.0))
            painter.drawLine(QPointF(cx - 5.5, cy), QPointF(cx + 2.5, cy))
            painter.drawLine(QPointF(cx - 5.5, cy + 4.0), QPointF(cx - 1.0, cy + 4.0))
            painter.drawLine(QPointF(cx + 3.0, cy + 1.5), QPointF(cx + 3.0, cy + 6.5))
            painter.drawLine(QPointF(cx + 0.5, cy + 4.0), QPointF(cx + 5.5, cy + 4.0))

        elif self.icon_type == "hide":
            # Minimize / Hide minus icon
            if self.is_hovered:
                painter.setBrush(QBrush(QColor(255, 255, 255, 25)))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))

            line_color = QColor("#FFFFFF") if self.is_hovered else QColor("#8E8E93")
            painter.setPen(QPen(line_color, 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            cx, cy = w / 2.0, h / 2.0
            d = 3.5
            painter.drawLine(QPointF(cx - d, cy), QPointF(cx + d, cy))

        elif self.icon_type == "menu":
            # 3-dot or hamburger menu icon
            if self.is_hovered or self.is_active:
                bg_col = QColor(29, 185, 84, 30) if self.is_active else QColor(255, 255, 255, 20)
                painter.setBrush(QBrush(bg_col))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))

            dot_color = QColor("#1DB954") if self.is_active else (QColor("#FFFFFF") if self.is_hovered else QColor("#A0A0A5"))
            painter.setBrush(QBrush(dot_color))
            painter.setPen(Qt.PenStyle.NoPen)
            cx, cy = w / 2.0, h / 2.0
            r = 1.6
            painter.drawEllipse(QPointF(cx - 5.0, cy), r, r)
            painter.drawEllipse(QPointF(cx, cy), r, r)
            painter.drawEllipse(QPointF(cx + 5.0, cy), r, r)

        elif self.icon_type in ("chevron_left", "chevron_right"):
            # Sleek small arrow chevron for toggling controls
            if self.is_hovered:
                painter.setBrush(QBrush(QColor(255, 255, 255, 30)))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(QRectF(0.5, 0.5, w - 1, h - 1))

            arr_color = QColor("#1DB954") if self.is_hovered else QColor("#FFFFFF")
            painter.setPen(QPen(arr_color, 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            cx, cy = w / 2.0, h / 2.0
            if self.icon_type == "chevron_left":
                p = QPainterPath()
                p.moveTo(cx + 2.0, cy - 3.5)
                p.lineTo(cx - 2.0, cy)
                p.lineTo(cx + 2.0, cy + 3.5)
                painter.drawPath(p)
            else:
                p = QPainterPath()
                p.moveTo(cx - 2.0, cy - 3.5)
                p.lineTo(cx + 2.0, cy)
                p.lineTo(cx - 2.0, cy + 3.5)
                painter.drawPath(p)

        elif self.icon_type == "close":
            # Distinct 'X' close/quit icon with subtle red hover glow
            if self.is_hovered:
                painter.setBrush(QBrush(QColor(255, 69, 58, 45)))
                painter.setPen(Qt.PenStyle.NoPen)
                painter.drawEllipse(QRectF(1, 1, w - 2, h - 2))

            line_color = QColor("#FF453A") if self.is_hovered else QColor("#8E8E93")
            painter.setPen(QPen(line_color, 1.4, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            cx, cy = w / 2.0, h / 2.0
            d = 3.0
            painter.drawLine(QPointF(cx - d, cy - d), QPointF(cx + d, cy + d))
            painter.drawLine(QPointF(cx + d, cy - d), QPointF(cx - d, cy + d))

        painter.end()


class CoverArtWidget(QWidget):
    """Album artwork with rounded corners and elegant fallback graphics."""
    def __init__(self, size=42, parent=None):
        super().__init__(parent)
        self.art_size = size
        self.setFixedSize(size, size)
        self.pixmap = None
        self.smart_badge = False
        self.rotation = 0.0
        self.spin_timer = QTimer(self)
        self.spin_timer.setInterval(40)
        self.spin_timer.timeout.connect(self._spin)

    def _spin(self):
        self.rotation = (self.rotation + 1.2) % 360
        self.update()

    def set_spinning(self, spinning):
        if spinning:
            self.spin_timer.start()
        else:
            self.spin_timer.stop()
            self.rotation = 0.0
            self.update()

    def set_smart_badge(self, on):
        on = bool(on)
        if on != self.smart_badge:
            self.smart_badge = on
            self.setToolTip("Smart Shuffle pick (not in this playlist)" if on else "")
            self.update()

    def set_pixmap(self, pm):
        self.pixmap = pm
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(0, 0, self.width(), self.height())
        radius = self.height() / 2.0

        path = QPainterPath()
        path.addRoundedRect(rect, radius, radius)
        painter.setClipPath(path)

        painter.save()
        painter.translate(self.width() / 2, self.height() / 2)
        painter.rotate(self.rotation)
        painter.translate(-self.width() / 2, -self.height() / 2)
        if self.pixmap and not self.pixmap.isNull():
            # Draw album artwork
            scaled_pm = self.pixmap.scaled(
                self.width(), self.height(),
                Qt.AspectRatioMode.KeepAspectRatioByExpanding,
                Qt.TransformationMode.SmoothTransformation
            )
            # Center crop
            x_off = (scaled_pm.width() - self.width()) // 2
            y_off = (scaled_pm.height() - self.height()) // 2
            painter.drawPixmap(0, 0, scaled_pm, x_off, y_off, self.width(), self.height())
        else:
            # Fallback sleek dark gradient with Spotify icon
            painter.fillRect(self.rect(), QColor("#1C1C20"))
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor("#28282E")))
            painter.drawEllipse(QRectF(8, 8, self.width() - 16, self.height() - 16))

            # Music note icon in Spotify green
            painter.setPen(QPen(QColor("#1DB954"), 1.8, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            cx, cy = self.width() / 2.0, self.height() / 2.0
            painter.drawLine(QPointF(cx - 2, cy - 4), QPointF(cx - 2, cy + 4))
            painter.drawLine(QPointF(cx + 4, cy - 6), QPointF(cx + 4, cy + 2))
            painter.drawLine(QPointF(cx - 2, cy - 4), QPointF(cx + 4, cy - 6))
            painter.setBrush(QBrush(QColor("#1DB954")))
            painter.drawEllipse(QPointF(cx - 4, cy + 4), 2.2, 1.8)
            painter.drawEllipse(QPointF(cx + 2, cy + 2), 2.2, 1.8)

        painter.restore()

        # Subtle 1px inner border for polish
        painter.setClipping(False)
        painter.setPen(QPen(QColor(255, 255, 255, 25), 1.0))
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawRoundedRect(QRectF(0.5, 0.5, self.width() - 1, self.height() - 1), radius, radius)

        if self.smart_badge:
            # Small green sparkle badge (like Spotify's Smart Shuffle marker), bottom-right of the art
            d = max(14.0, self.width() * 0.34)
            bx, by = self.width() - d, self.height() - d
            painter.setPen(QPen(QColor(18, 18, 22), 1.5))
            painter.setBrush(QBrush(QColor("#1DB954")))
            painter.drawEllipse(QRectF(bx, by, d, d))
            cx, cy, r, k = bx + d / 2, by + d / 2, d * 0.30, d * 0.08
            star = QPolygonF([
                QPointF(cx, cy - r), QPointF(cx + k, cy - k), QPointF(cx + r, cy), QPointF(cx + k, cy + k),
                QPointF(cx, cy + r), QPointF(cx - k, cy + k), QPointF(cx - r, cy), QPointF(cx - k, cy - k),
            ])
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(QBrush(QColor("#121212")))
            painter.drawPolygon(star)
        painter.end()


class ScrollingTextLabel(QWidget):
    """Text label that smoothly scrolls (marquee) when text exceeds available width."""
    def __init__(self, font_size=10, bold=False, color="#FFFFFF", parent=None):
        super().__init__(parent)
        self.text_content = ""
        self.color = QColor(color)
        self.font = QFont("Segoe UI", font_size)
        self.font.setWeight(QFont.Weight.DemiBold if bold else QFont.Weight.Normal)
        self.offset = 0
        self.scroll_timer = QTimer(self)
        self.scroll_timer.timeout.connect(self._on_scroll_tick)
        self.pause_ticks = 0

    def set_text(self, text):
        if self.text_content != text:
            self.text_content = text
            self.offset = 0
            self.pause_ticks = 20  # Wait a bit before scrolling
            self.setToolTip(text)
            self._check_scroll_needed()
            self.update()

    def resizeEvent(self, event):
        self._check_scroll_needed()
        super().resizeEvent(event)

    def _check_scroll_needed(self):
        fm = QFontMetrics(self.font)
        text_w = fm.horizontalAdvance(self.text_content)
        if text_w > self.width() and not self.scroll_timer.isActive():
            self.scroll_timer.start(50)
        elif text_w <= self.width() and self.scroll_timer.isActive():
            self.scroll_timer.stop()
            self.offset = 0

    def _on_scroll_tick(self):
        fm = QFontMetrics(self.font)
        text_w = fm.horizontalAdvance(self.text_content)
        if text_w <= self.width():
            self.scroll_timer.stop()
            self.offset = 0
            self.update()
            return

        if self.pause_ticks > 0:
            self.pause_ticks -= 1
            return

        self.offset += 1
        if self.offset > text_w + 30:
            self.offset = 0
            self.pause_ticks = 30  # Pause at beginning
        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setFont(self.font)
        painter.setPen(self.color)
        painter.setClipRect(self.rect())

        fm = QFontMetrics(self.font)
        text_w = fm.horizontalAdvance(self.text_content)
        avail_w = self.width()
        baseline = (self.height() + fm.ascent() - fm.descent()) // 2

        if text_w <= avail_w:
            painter.drawText(0, baseline, self.text_content)
        else:
            # Draw primary and trailing instance for seamless marquee loop within clipped bounds
            x1 = -self.offset
            painter.drawText(x1, baseline, self.text_content)
            x2 = x1 + text_w + 30
            painter.drawText(x2, baseline, self.text_content)

        painter.end()


def parse_synced_lyrics(synced_text):
    """Parses LRC format like [00:14.28] Lyric text into a structured list of dicts."""
    import re
    lines = []
    pattern = re.compile(r'\[(\d+):(\d+(?:\.\d+)?)\]\s*(.*)')
    for raw in synced_text.splitlines():
        raw = raw.strip()
        m = pattern.match(raw)
        if m:
            mins = int(m.group(1))
            secs = float(m.group(2))
            total_sec = mins * 60.0 + secs
            text = m.group(3).strip()
            if text:
                lines.append({'sec': total_sec, 'text': text})
    return lines


class MusicMenuOverlay(QWidget):
    """
    Sleek Spotify-style dark glass menu overlay featuring:
    - Spotify mobile/desktop style live synchronized lyrics with deep navy Spotify background
    - Dynamic active line glowing highlights and smooth autoscroll
    - Full-fidelity album cover preview beside song info
    """
    closed = pyqtSignal()

    def __init__(self, parent_window):
        super().__init__()
        self.parent_bar = parent_window
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(390, 480)

        self.current_track_key = ""
        self.current_pixmap = None
        self.lyrics_worker = None

        # Synced lyrics state
        self.synced_lines = []  # list of {'sec': float, 'text': str}
        self.lyric_labels = []  # list of QLabel widgets
        self.current_active_idx = -1

        # Smooth Opacity Transition
        self.anim = QPropertyAnimation(self, b"windowOpacity")
        self.anim.setDuration(220)
        self.anim.setEasingCurve(QEasingCurve.Type.OutCubic)

        self._setup_ui()

    def _setup_ui(self):
        main_layout = QVBoxLayout(self)
        main_layout.setContentsMargins(14, 14, 14, 14)
        main_layout.setSpacing(10)

        # Header: Title & Close button
        header_layout = QHBoxLayout()
        header_layout.setContentsMargins(4, 2, 4, 2)
        header_layout.setSpacing(8)

        self.title_lbl = QLabel("♪ Lyrics", self)
        self.title_lbl.setStyleSheet("""
            color: #FFFFFF;
            font-size: 13px;
            font-weight: 700;
            background: transparent;
            border: none;
            padding-left: 2px;
        """)
        header_layout.addWidget(self.title_lbl)
        header_layout.addStretch()

        # Small, low-key Phone mode switch (bar follows Spotify playing on any device)
        self.btn_mobile = QPushButton(self)
        self.btn_mobile.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_mobile.setToolTip("Follow the active device on your Spotify account")
        self.btn_mobile.clicked.connect(lambda: self.parent_bar.toggle_mobile_mode())
        header_layout.addWidget(self.btn_mobile)
        self.set_mobile_label(getattr(self.parent_bar, 'mobile_mode', False))

        self.btn_close = HoverIconButton(icon_type="close", size=20, parent=self)
        self.btn_close.clicked.connect(self.hide_animated)
        header_layout.addWidget(self.btn_close)

        main_layout.addLayout(header_layout)

        # Spotify Track Header (Cover photo + Title + Artist)
        track_box = QWidget(self)
        track_box.setFixedHeight(68)
        track_box.setStyleSheet("""
            QWidget {
                background-color: rgba(22, 33, 49, 210);
                border: 1px solid rgba(255, 255, 255, 22);
                border-radius: 12px;
            }
        """)
        track_layout = QHBoxLayout(track_box)
        track_layout.setContentsMargins(10, 8, 12, 8)
        track_layout.setSpacing(12)

        self.preview_cover = CoverArtWidget(size=52, parent=track_box)
        track_layout.addWidget(self.preview_cover)

        track_info_layout = QVBoxLayout()
        track_info_layout.setSpacing(3)
        track_info_layout.setContentsMargins(0, 4, 0, 4)

        self.lbl_track_title = QLabel("No Track Playing", track_box)
        self.lbl_track_title.setStyleSheet("color: #FFFFFF; font-weight: bold; font-size: 13px; border: none; background: transparent;")
        self.lbl_track_artist = QLabel("Open Spotify", track_box)
        self.lbl_track_artist.setStyleSheet("color: #1DB954; font-weight: 600; font-size: 11px; border: none; background: transparent;")

        track_info_layout.addWidget(self.lbl_track_title)
        track_info_layout.addWidget(self.lbl_track_artist)
        track_layout.addLayout(track_info_layout, 1)

        main_layout.addWidget(track_box)

        # Spotify Authentic Dark Blue/Navy Lyrics Box
        self.lyrics_scroll = QScrollArea(self)
        self.lyrics_scroll.setWidgetResizable(True)
        self.lyrics_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.lyrics_scroll.setStyleSheet("""
            QScrollArea {
                background-color: #112233;
                border: 1px solid rgba(255, 255, 255, 24);
                border-radius: 14px;
            }
            QScrollBar:vertical {
                border: none;
                background: rgba(255, 255, 255, 10);
                width: 6px;
                border-radius: 3px;
                margin: 6px 3px 6px 0px;
            }
            QScrollBar::handle:vertical {
                background: rgba(255, 255, 255, 40);
                min-height: 28px;
                border-radius: 3px;
            }
            QScrollBar::handle:vertical:hover {
                background: #1DB954;
            }
            QScrollBar::add-line:vertical, QScrollBar::sub-line:vertical {
                height: 0px;
            }
        """)

        self.lyrics_inner_widget = QWidget()
        self.lyrics_inner_widget.setStyleSheet("background: transparent;")
        self.lyrics_layout = QVBoxLayout(self.lyrics_inner_widget)
        self.lyrics_layout.setContentsMargins(18, 18, 18, 18)
        self.lyrics_layout.setSpacing(14)

        self.lbl_placeholder = QLabel("Waiting for Spotify playback...", self.lyrics_inner_widget)
        self.lbl_placeholder.setWordWrap(True)
        self.lbl_placeholder.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.lbl_placeholder.setStyleSheet("""
            color: rgba(145, 175, 205, 210);
            font-size: 13px;
            font-weight: 600;
            background: transparent;
            padding: 30px;
        """)
        self.lyrics_layout.addWidget(self.lbl_placeholder)
        self.lyrics_layout.addStretch()

        self.lyrics_scroll.setWidget(self.lyrics_inner_widget)
        main_layout.addWidget(self.lyrics_scroll, 1)

    def switch_tab(self, tab="lyrics"):
        pass

    def set_mobile_label(self, on):
        label = "Phone mode: On" if on else "Phone mode: Off"
        self.btn_mobile.setText(label if IS_WINDOWS else "Spotify sign-in")
        color = "#1DB954" if on else "#8E8E93"
        self.btn_mobile.setStyleSheet(f"""
            QPushButton {{
                color: {color};
                background: transparent;
                border: 1px solid rgba(255, 255, 255, 22);
                border-radius: 9px;
                padding: 2px 9px;
                font-size: 10px;
                font-weight: 600;
            }}
            QPushButton:hover {{
                color: #FFFFFF;
                background: rgba(255, 255, 255, 18);
            }}
        """)

    def update_track_info(self, title, artist, pixmap=None):
        if not title:
            title = "No Track Playing"
        if not artist:
            artist = "Open Spotify"

        self.lbl_track_title.setText(title)
        self.lbl_track_artist.setText(artist)
        if pixmap and not pixmap.isNull():
            self.current_pixmap = pixmap
            self.preview_cover.set_pixmap(pixmap)

        track_key = f"{title} - {artist}"
        # Don't look up lyrics for the "Waiting for Spotify..." placeholder
        is_placeholder = title in ("No Track Playing", "Waiting for Spotify...")
        if is_placeholder and track_key != self.current_track_key:
            self.current_track_key = track_key
            self.synced_lines.clear()
            self.preview_cover.set_pixmap(None)
            self._display_status("Play something on Spotify to see lyrics.")
        if track_key != self.current_track_key and not is_placeholder:
            self.current_track_key = track_key
            self.synced_lines.clear()
            self._display_status("🔍 Searching Spotify lyrics...")
            if self.lyrics_worker is None:
                self._start_lyrics_lookup(title, artist)

    def _start_lyrics_lookup(self, title, artist):
        self.lyrics_worker = LyricsWorker(title, artist)
        self.lyrics_worker.lyrics_loaded.connect(self._on_lyrics_loaded)
        self.lyrics_worker.finished.connect(self._lyrics_finished)
        self.lyrics_worker.start()

    def _lyrics_finished(self):
        worker = self.lyrics_worker
        self.lyrics_worker = None
        worker.deleteLater()
        title = self.lbl_track_title.text()
        artist = self.lbl_track_artist.text()
        if title not in ("Waiting for Spotify...", "No Track Playing") and (worker.title, worker.artist) != (title, artist):
            self._start_lyrics_lookup(title, artist)

    def update_position(self, pos_sec):
        """Called whenever Spotify timeline updates position in seconds for real-time lyrics syncing."""
        if not self.synced_lines or not self.lyric_labels:
            return

        # Find which line is active based on pos_sec
        active_idx = -1
        for i, item in enumerate(self.synced_lines):
            if pos_sec >= item['sec']:
                active_idx = i
            else:
                break

        if active_idx != self.current_active_idx and active_idx >= 0:
            self.current_active_idx = active_idx
            for i, lbl in enumerate(self.lyric_labels):
                if i == active_idx:
                    lbl.setStyleSheet("""
                        color: #FFFFFF;
                        font-size: 15px;
                        font-weight: bold;
                        font-family: 'Segoe UI', sans-serif;
                        line-height: 1.5;
                        background: transparent;
                        padding: 4px 6px;
                    """)
                else:
                    lbl.setStyleSheet("""
                        color: rgba(145, 175, 205, 190);
                        font-size: 13px;
                        font-weight: bold;
                        font-family: 'Segoe UI', sans-serif;
                        line-height: 1.5;
                        background: transparent;
                        padding: 4px 6px;
                    """)

            # Smoothly scroll so active line is near the upper third
            if active_idx < len(self.lyric_labels):
                target_widget = self.lyric_labels[active_idx]
                target_y = target_widget.pos().y()
                scroll_bar = self.lyrics_scroll.verticalScrollBar()
                if scroll_bar:
                    scroll_bar.setValue(max(0, target_y - 120))

    def _display_status(self, msg):
        self._clear_lyrics_layout()
        lbl = QLabel(msg, self.lyrics_inner_widget)
        lbl.setWordWrap(True)
        lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lbl.setStyleSheet("color: rgba(145, 175, 205, 220); font-size: 13px; font-weight: 600; padding: 30px;")
        self.lyrics_layout.addWidget(lbl)
        self.lyrics_layout.addStretch()

    def _clear_lyrics_layout(self):
        self.lyric_labels.clear()
        self.current_active_idx = -1
        while self.lyrics_layout.count() > 0:
            item = self.lyrics_layout.takeAt(0)
            if item.widget():
                item.widget().deleteLater()

    def _on_lyrics_loaded(self, res):
        if (res.get("title"), res.get("artist")) != (self.lbl_track_title.text(), self.lbl_track_artist.text()):
            return
        synced_raw = res.get("synced", "")
        plain_raw = res.get("plain", "")

        self._clear_lyrics_layout()

        if synced_raw:
            self.synced_lines = parse_synced_lyrics(synced_raw)
        else:
            self.synced_lines = []

        if self.synced_lines:
            for item in self.synced_lines:
                lbl = QLabel(item['text'], self.lyrics_inner_widget)
                lbl.setWordWrap(True)
                lbl.setStyleSheet("""
                    color: rgba(145, 175, 205, 190);
                    font-size: 13px;
                    font-weight: bold;
                    font-family: 'Segoe UI', sans-serif;
                    line-height: 1.5;
                    background: transparent;
                    padding: 4px 6px;
                """)
                self.lyrics_layout.addWidget(lbl)
                self.lyric_labels.append(lbl)
            self.lyrics_layout.addStretch()
            # Initial highlight if song is already playing
            if hasattr(self.parent_bar, 'track_pos'):
                self.update_position(self.parent_bar.track_pos)
        elif plain_raw:
            lines = [l.strip() for l in plain_raw.splitlines() if l.strip()]
            for line in lines:
                lbl = QLabel(line, self.lyrics_inner_widget)
                lbl.setWordWrap(True)
                lbl.setStyleSheet("""
                    color: #FFFFFF;
                    font-size: 13px;
                    font-weight: bold;
                    font-family: 'Segoe UI', sans-serif;
                    line-height: 1.5;
                    background: transparent;
                    padding: 4px 6px;
                """)
                self.lyrics_layout.addWidget(lbl)
                self.lyric_labels.append(lbl)
            self.lyrics_layout.addStretch()
        else:
            self._display_status("Couldn't find lyrics for this song on Spotify.")

    def show_animated(self, target_pos):
        screen = self.parent_bar._get_active_screen()
        w, h = self.width(), self.height()
        target_x = max(screen.x() + 8, min(target_pos.x(), screen.x() + screen.width() - w - 8))
        target_y = max(screen.y() + 8, min(target_pos.y(), screen.y() + screen.height() - h - 8))

        self.move(target_x, target_y)
        self.setWindowOpacity(0.0)
        self.show()
        self.raise_()
        self.activateWindow()

        self.anim.stop()
        self.anim.setStartValue(0.0)
        target_op = self.parent_bar.opacity_transparent if self.parent_bar.is_transparent else 0.98
        self.anim.setEndValue(max(0.85, target_op))
        self.anim.start()

    def hide_animated(self):
        self.anim.stop()
        self.anim.setStartValue(self.windowOpacity())
        self.anim.setEndValue(0.0)
        self.anim.finished.connect(self._finish_hide)
        self.anim.start()

    def _finish_hide(self):
        try:
            self.anim.finished.disconnect(self._finish_hide)
        except Exception:
            pass
        self.hide()
        self.closed.emit()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        rect = QRectF(0.5, 0.5, self.width() - 1.0, self.height() - 1.0)
        path = QPainterPath()
        path.addRoundedRect(rect, 20.0, 20.0)

        # Deep obsidian Spotify container background
        alpha = 248 if not self.parent_bar.is_transparent else 225
        painter.fillPath(path, QBrush(QColor(18, 18, 22, alpha)))

        # Crisp subtle Spotify border
        painter.setPen(QPen(QColor(255, 255, 255, 26), 1.0))
        painter.drawPath(path)
        painter.end()


def extract_accent_color(pixmap):
    """Extracts a smooth dominant accent color from artwork thumbnail with 0ms overhead."""
    if not pixmap or pixmap.isNull():
        return QColor("#1DB954")
    try:
        img = pixmap.toImage().scaled(16, 16)
        r_total, g_total, b_total = 0, 0, 0
        weight_total = 0
        for y in range(img.height()):
            for x in range(img.width()):
                c = QColor(img.pixel(x, y))
                h, s, v, _ = c.getHsv()
                if v > 45 and v < 245 and s > 35:
                    weight = s * v
                    r_total += c.red() * weight
                    g_total += c.green() * weight
                    b_total += c.blue() * weight
                    weight_total += weight
        if weight_total > 0:
            return QColor(
                int(r_total // weight_total),
                int(g_total // weight_total),
                int(b_total // weight_total)
            )
    except Exception:
        pass
    return QColor("#1DB954")


class SpotifyBarWindow(QWidget):
    """Main floating pill mini player."""
    def __init__(self):
        super().__init__()
        self.cfg = load_config()
        self.is_transparent = self.cfg.get("is_transparent", False)
        self.opacity_normal = float(self.cfg.get("opacity_normal", 0.96))
        self.opacity_transparent = float(self.cfg.get("opacity_transparent", 0.35))

        # Phone mode (follow Spotify on other devices via the Web API helper)
        self.mobile_mode = not IS_WINDOWS or bool(self.cfg.get("mobile_mode", False))
        self._local_state = {}
        self.mobile_worker = None
        self._remote_state = None
        self._remote_received_at = 0.0
        self._remote_art_bytes = None
        self._remote_controls = False
        self._last_thumb_bytes = None
        self._last_thumb_pm = None
        self._source_key = None      # Track the Smart Shuffle check was done for
        self._source_worker = None
        self._source_timer = None

        # Window properties
        self.setWindowFlags(
            Qt.WindowType.FramelessWindowHint |
            Qt.WindowType.WindowStaysOnTopHint |
            Qt.WindowType.Tool
        )
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self.setFixedSize(550, 58)

        # Debounce for hotkey toggle
        self._last_toggle_time = 0.0

        # Compact / Mini Mode (Alt + N animation state)
        self.is_compact = False
        self.view_mode = "full"
        self.previous_view_mode = "full"
        self.width_normal = 550
        self.width_compact = 280
        self.width_artwork = 58
        self.size_anim = QVariantAnimation(self)
        self.size_anim.setDuration(260)
        self.size_anim.setEasingCurve(QEasingCurve.Type.InOutCubic)
        self.size_anim.valueChanged.connect(self._on_size_anim_tick)
        self.size_anim.finished.connect(self._on_size_anim_finished)

        # Music Menu Overlay (Lyrics)
        self.menu_overlay = MusicMenuOverlay(self)
        self.menu_overlay.closed.connect(self._on_menu_closed)

        # Dedicated Topmost Enforcement for Fullscreen Games / Apps
        self._topmost_timer = QTimer(self)
        self._topmost_timer.setInterval(1000)
        self._topmost_timer.timeout.connect(self._ensure_topmost)
        self._topmost_timer.start()

        # Volume notification toast timer
        self._vol_toast_timer = QTimer(self)
        self._vol_toast_timer.setSingleShot(True)
        self._vol_toast_timer.timeout.connect(self._restore_labels_after_toast)
        self._is_showing_toast = False
        self._saved_title = ""
        self._saved_artist = ""


        # Add-to-playlist worker reference (helper subprocess, spawned on demand)
        self.playlist_worker = None
        self._playlist_track = None

        # Smooth Opacity Transition Animation
        self.opacity_anim = QPropertyAnimation(self, b"windowOpacity")
        self.opacity_anim.setDuration(180)
        self.opacity_anim.setEasingCurve(QEasingCurve.Type.InOutQuad)

        # Smooth Drag with Inertia & Throw / Glide physics
        self.is_dragging = False
        self.drag_offset = QPoint()
        self.mouse_history = deque(maxlen=32)
        self.inertia_timer = QTimer(self)
        self.inertia_timer.setInterval(16)  # 60 FPS
        self.inertia_timer.timeout.connect(self._on_inertia_tick)
        self.inertia_vx = 0.0
        self.inertia_vy = 0.0
        self.cur_phys_x = 0.0
        self.cur_phys_y = 0.0

        # 60 FPS Mouse Tracking & Seek Tooltip state
        self.setMouseTracking(True)
        self.seek_hover_x = -1.0
        self.seek_hover_active = False

        # Failsafe timer: continuously validates global mouse position so seek tooltip NEVER gets stuck
        self._seek_check_timer = QTimer(self)
        self._seek_check_timer.setInterval(40)  # 25 FPS watchdog
        self._seek_check_timer.timeout.connect(self._verify_seek_hover_state)
        self._seek_check_timer.start()

        # Dynamic Album Accent Color
        self.accent_color = QColor("#1DB954")

        # Smooth Fade Animation for Seek Tooltip (0.0 to 1.0)
        self.seek_tip_opacity = 0.0
        self.seek_tip_anim = QVariantAnimation(self)
        self.seek_tip_anim.setDuration(150)
        self.seek_tip_anim.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.seek_tip_anim.valueChanged.connect(self._on_seek_tip_anim_tick)

        self._setup_ui()
        self._setup_tray()
        self._volume_timer = QTimer(self)
        self._volume_timer.setSingleShot(True)
        self._volume_timer.timeout.connect(self._apply_slider_volume)
        self._volume_refresh_timer = QTimer(self)
        self._volume_refresh_timer.timeout.connect(self._refresh_volume)
        self._volume_refresh_timer.start(3000)
        self._refresh_volume()
        self._apply_transparency_controls()
        self._apply_initial_position()
        self._apply_opacity(immediate=True)
        QTimer.singleShot(0, self._restore_physical_position)

        # Hook screen resolution change events safely
        app = QApplication.instance()
        if app:
            app.primaryScreenChanged.connect(self._on_screen_changed)
            app.screenAdded.connect(self._on_screen_changed)
            app.screenRemoved.connect(self._on_screen_changed)
            screen = app.primaryScreen()
            if screen:
                screen.geometryChanged.connect(self._on_screen_changed)
                screen.availableGeometryChanged.connect(self._on_screen_changed)

        # Start Workers
        self.spotify_worker = None
        self.hotkey_worker = None
        if IS_WINDOWS:
            self.spotify_worker = SpotifyWorker()
            self.spotify_worker.state_updated.connect(self._on_spotify_update)
            self.spotify_worker.start()

            self.hotkey_worker = HotkeyWorker()
            self.hotkey_worker.hotkey_pressed.connect(self.toggle_visibility)
            self.hotkey_worker.start()

        else:
            self.playback_timer = QTimer(self)
            self.playback_timer.timeout.connect(lambda: self._on_spotify_update({}))
            self.playback_timer.start(500)

        if self.mobile_mode and (self.cfg.get("spotify_client_id") or "").strip():
            self._start_mobile_worker()

        # Seek tracking state
        self.track_pos = 0.0
        self.track_dur = 0.0

        # Periodic RAM optimization timer (garbage collection & working set trim every 30s)
        self._ram_cleaner_timer = QTimer(self)
        self._ram_cleaner_timer.setInterval(30000)
        self._ram_cleaner_timer.timeout.connect(self._optimize_memory)
        self._ram_cleaner_timer.start()

        # Initial memory trim after startup
        QTimer.singleShot(1500, self._optimize_memory)

        # Standalone Internal Audio Player (Plays directly in the bar WITHOUT needing Spotify open!)
        try:
            from PyQt6.QtMultimedia import QMediaPlayer, QAudioOutput
            self.internal_player = QMediaPlayer(self)
            self.internal_audio = QAudioOutput(self)
            self.internal_player.setAudioOutput(self.internal_audio)
            self.internal_audio.setVolume(0.85)
            self.internal_player.positionChanged.connect(self._on_internal_pos_changed)
            self.internal_player.durationChanged.connect(self._on_internal_dur_changed)
            self.internal_player.playbackStateChanged.connect(self._on_internal_state_changed)
        except Exception:
            self.internal_player = None
            self.internal_audio = None
        self.is_playing_internal = False

    def _setup_ui(self):
        main_layout = QHBoxLayout(self)
        main_layout.setContentsMargins(7, 7, 7, 7)
        main_layout.setSpacing(6)

        self.cover_art = CoverArtWidget(size=44, parent=self)
        self.cover_art.setCursor(Qt.CursorShape.PointingHandCursor)
        self.cover_art.setToolTip("Show artwork only or restore player")
        self.cover_art.mouseReleaseEvent = self._cover_clicked
        main_layout.addWidget(self.cover_art)

        self.compact_container = QWidget(self)
        compact_layout = QHBoxLayout(self.compact_container)
        compact_layout.setContentsMargins(0, 0, 0, 0)
        compact_layout.setSpacing(3)

        compact_text = QWidget(self.compact_container)
        compact_text.setFixedWidth(112)
        text_layout = QVBoxLayout(compact_text)
        text_layout.setContentsMargins(0, 0, 0, 0)
        text_layout.setSpacing(0)
        self.compact_title = ScrollingTextLabel(font_size=10, bold=True, parent=compact_text)
        self.compact_title.setFixedSize(112, 18)
        self.compact_title.set_text("Waiting for Spotify...")
        self.compact_artist = ScrollingTextLabel(font_size=8, color="#A0A0A5", parent=compact_text)
        self.compact_artist.setFixedSize(112, 16)
        text_layout.addWidget(self.compact_title)
        text_layout.addWidget(self.compact_artist)
        compact_layout.addWidget(compact_text)

        self.btn_c_prev = HoverIconButton(icon_type="prev", size=22, parent=self.compact_container)
        self.btn_c_prev.setToolTip("Previous Track")
        self.btn_c_prev.clicked.connect(lambda: self._media_command("prev"))
        compact_layout.addWidget(self.btn_c_prev)

        self.btn_c_play = HoverIconButton(icon_type="play", size=26, parent=self.compact_container)
        self.btn_c_play.setToolTip("Play / Pause")
        self.btn_c_play.clicked.connect(self._on_play_pause_clicked)
        compact_layout.addWidget(self.btn_c_play)

        self.btn_c_next = HoverIconButton(icon_type="next", size=22, parent=self.compact_container)
        self.btn_c_next.setToolTip("Next Track")
        self.btn_c_next.clicked.connect(lambda: self._media_command("next"))
        compact_layout.addWidget(self.btn_c_next)

        self.btn_c_expand = HoverIconButton(icon_type="chevron_right", size=16, parent=self.compact_container)
        self.btn_c_expand.setToolTip("Expand widget")
        self.btn_c_expand.clicked.connect(self.toggle_compact)
        compact_layout.addWidget(self.btn_c_expand)

        main_layout.addWidget(self.compact_container)
        self.compact_container.hide()

        # Content container (contains text, playback controls, volume, action buttons)
        # When collapsed into compact mode, this entire container smoothly hides/shows
        self.content_container = QWidget(self)
        content_layout = QHBoxLayout(self.content_container)
        content_layout.setContentsMargins(0, 0, 7, 0)
        content_layout.setSpacing(8)

        text_container = QWidget(self.content_container)
        text_container.setFixedWidth(118)
        text_layout = QVBoxLayout(text_container)
        text_layout.setContentsMargins(0, 2, 0, 2)
        text_layout.setSpacing(2)

        self.title_label = ScrollingTextLabel(font_size=10, bold=True, color="#FFFFFF", parent=text_container)
        self.title_label.setFixedHeight(18)
        self.title_label.setFixedWidth(118)
        self.title_label.set_text("Waiting for Spotify...")

        self.artist_label = ScrollingTextLabel(font_size=8, bold=False, color="#A0A0A5", parent=text_container)
        self.artist_label.setFixedHeight(16)
        self.artist_label.setFixedWidth(118)
        self.artist_label.set_text("Open Spotify to play")

        text_layout.addWidget(self.title_label)
        text_layout.addWidget(self.artist_label)
        content_layout.addWidget(text_container)

        # Generous gap between text and controls to guarantee no overlap
        content_layout.addSpacing(10)

        # Media Controls Layout
        ctrl_layout = QHBoxLayout()
        ctrl_layout.setContentsMargins(0, 0, 0, 0)
        ctrl_layout.setSpacing(3)

        self.btn_prev = HoverIconButton(icon_type="prev", size=24, parent=self)
        self.btn_prev.setToolTip("Previous Track")
        self.btn_prev.clicked.connect(lambda: self._media_command("prev"))

        self.btn_play = HoverIconButton(icon_type="play", size=30, parent=self)
        self.btn_play.setToolTip("Play / Pause")
        self.btn_play.clicked.connect(self._on_play_pause_clicked)

        self.btn_next = HoverIconButton(icon_type="next", size=24, parent=self)
        self.btn_next.setToolTip("Next Track")
        self.btn_next.clicked.connect(lambda: self._media_command("next"))

        ctrl_layout.addWidget(self.btn_prev)
        ctrl_layout.addWidget(self.btn_play)
        ctrl_layout.addWidget(self.btn_next)
        content_layout.addLayout(ctrl_layout)

        # Volume Controls Layout
        self.volume_slider = QSlider(Qt.Orientation.Horizontal, self)
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setFixedWidth(70)
        self.volume_slider.setToolTip("Playback volume")
        self.volume_slider.setStyleSheet("""
            QSlider::groove:horizontal { height: 4px; background: #55555c; border-radius: 2px; }
            QSlider::sub-page:horizontal { background: #1DB954; border-radius: 2px; }
            QSlider::handle:horizontal { background: white; width: 10px; margin: -4px 0; border-radius: 5px; }
        """)
        self.volume_slider.valueChanged.connect(self._volume_slider_changed)
        content_layout.addWidget(self.volume_slider)

        # Right Actions: Menu, Transparency, Hide & Quit
        action_layout = QHBoxLayout()
        action_layout.setContentsMargins(2, 0, 0, 0)
        action_layout.setSpacing(4)

        self.btn_playlist = HoverIconButton(icon_type="add_playlist", size=22, parent=self)
        self.btn_playlist.setToolTip("Add Current Song to a Playlist")
        self.btn_playlist.clicked.connect(self._trigger_playlist_add)

        self.btn_menu = HoverIconButton(icon_type="menu", size=22, parent=self)
        self.btn_menu.setToolTip("Lyrics (•••)")
        self.btn_menu.clicked.connect(self.toggle_menu)


        self.btn_trans = HoverIconButton(icon_type="transparency", size=22, parent=self)
        self.btn_trans.is_active = self.is_transparent
        self.btn_trans.setToolTip("Transparency Mode (Toggle)")
        self.btn_trans.clicked.connect(self.toggle_transparency)

        self.btn_hide = HoverIconButton(icon_type="chevron_left", size=18, parent=self)
        self.btn_hide.setToolTip("Shrink / Mini Mode (Alt + N)" if IS_WINDOWS else "Shrink / Mini Mode")
        self.btn_hide.clicked.connect(self.toggle_compact)

        self.btn_bluetooth = QPushButton("BT", self)
        self.btn_bluetooth.setFixedSize(26, 22)
        self.btn_bluetooth.setToolTip("Open Bluetooth settings to pair your phone or audio device")
        self.btn_bluetooth.clicked.connect(self._open_bluetooth_settings)

        self.btn_minimize = HoverIconButton(icon_type="hide", size=18, parent=self)
        self.btn_minimize.setToolTip("Minimize to system tray")
        self.btn_minimize.clicked.connect(self._minimize_to_tray)

        self.btn_close = HoverIconButton(icon_type="close", size=18, parent=self)
        self.btn_close.setToolTip("Quit Completely")
        self.btn_close.clicked.connect(self._on_quit)

        action_layout.addWidget(self.btn_playlist)
        action_layout.addWidget(self.btn_menu)
        action_layout.addWidget(self.btn_trans)
        action_layout.addWidget(self.btn_hide)
        action_layout.addWidget(self.btn_bluetooth)
        action_layout.addWidget(self.btn_minimize)
        action_layout.addWidget(self.btn_close)
        content_layout.addLayout(action_layout)

        main_layout.addWidget(self.content_container)

    def _setup_tray(self):
        self.tray_icon = QSystemTrayIcon(self)
        
        # Draw a mini Spotify green circle icon for system tray
        tray_pm = QPixmap(32, 32)
        tray_pm.fill(Qt.GlobalColor.transparent)
        p = QPainter(tray_pm)
        p.setRenderHint(QPainter.RenderHint.Antialiasing)
        p.setBrush(QBrush(QColor("#1DB954")))
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QRectF(2, 2, 28, 28))
        p.setPen(QPen(QColor("#121212"), 2.2, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
        # Sound waves
        p.drawArc(QRectF(8, 8, 16, 16), 40 * 16, 100 * 16)
        p.drawArc(QRectF(10, 12, 12, 12), 40 * 16, 100 * 16)
        p.drawArc(QRectF(12, 16, 8, 8), 40 * 16, 100 * 16)
        p.end()

        self.tray_icon.setIcon(QIcon(tray_pm))
        self.tray_icon.setToolTip("Spotify Mini Bar (Alt + N)" if IS_WINDOWS else "Spotify Mini Bar")

        menu = QMenu()
        self.tray_title_action = menu.addAction("Spotify Mini Bar")
        self.tray_title_action.setEnabled(False)
        menu.addSeparator()

        action_toggle = menu.addAction("Shrink / Expand (Alt + N)" if IS_WINDOWS else "Shrink / Expand")
        action_toggle.triggered.connect(self.toggle_compact)

        action_trans = menu.addAction("Toggle Transparency Mode")
        action_trans.triggered.connect(self.toggle_transparency)

        action_reset = menu.addAction("Reset Position (Bottom Right)")
        action_reset.triggered.connect(self._reset_position_to_default)

        menu.addSeparator()
        action_client = menu.addAction("Set Spotify Client ID...")
        # Open after the tray menu has fully closed, not from inside it
        action_client.triggered.connect(lambda: QTimer.singleShot(150, self._prompt_client_id))

        action_login = menu.addAction("Sign in to Spotify (Phone & Playlists)")
        action_login.triggered.connect(lambda: QTimer.singleShot(150, self._start_spotify_login))

        menu.addSeparator()
        action_quit = menu.addAction("Quit")
        action_quit.triggered.connect(self._on_quit)

        self.tray_icon.setContextMenu(menu)
        self.tray_icon.activated.connect(self._on_tray_activated)
        self.tray_icon.show()

    def _on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.ActivationReason.Trigger, QSystemTrayIcon.ActivationReason.DoubleClick):
            if not self.isVisible():
                self.show()
                self.raise_()
                self.activateWindow()
            else:
                self.toggle_visibility()

    def _minimize_to_tray(self):
        if self.menu_overlay.isVisible():
            self.menu_overlay.hide()
        self.hide()

    def _open_bluetooth_settings(self):
        try:
            if IS_WINDOWS:
                os.startfile("ms-settings:bluetooth")
            elif sys.platform == "darwin":
                subprocess.Popen(["open", "x-apple.systempreferences:com.apple.BluetoothSettings"])
        except OSError:
            self._show_status_toast("Bluetooth settings unavailable", "Open system settings", 4000)

    def _get_active_screen(self):
        """Returns the available geometry of the monitor the bar is on (nearest one if it's between
        monitors), falling back to the primary screen. Previously this always used the primary
        screen, so dragging or throwing the bar onto a second monitor snapped it back."""
        try:
            center = self.frameGeometry().center()
            best, best_d = None, None
            for s in QApplication.screens():
                geom = s.geometry()
                if not geom.isValid() or geom.width() <= 0:
                    continue
                if geom.contains(center):
                    best = s
                    break
                dx = max(geom.left() - center.x(), 0, center.x() - geom.right())
                dy = max(geom.top() - center.y(), 0, center.y() - geom.bottom())
                d = dx * dx + dy * dy
                if best_d is None or d < best_d:
                    best, best_d = s, d
            if best:
                geom = best.availableGeometry()
                if geom.isValid() and geom.width() > 0 and geom.height() > 0:
                    return geom
        except Exception:
            pass
        screen = QApplication.primaryScreen()
        if screen:
            geom = screen.availableGeometry()
            if geom and geom.isValid() and geom.width() > 0 and geom.height() > 0:
                return geom
        screens = QApplication.screens()
        for s in screens:
            if s:
                geom = s.availableGeometry()
                if geom and geom.isValid() and geom.width() > 0 and geom.height() > 0:
                    return geom
        return QRect(0, 0, 1920, 1080)

    def _apply_initial_position(self):
        screen = self._get_active_screen()
        saved_x = self.cfg.get("x", -1)
        saved_y = self.cfg.get("y", -1)

        # Check if saved position is within any monitor's bounds
        on_screen = any(
            s.availableGeometry().contains(QPoint(saved_x + 25, saved_y + 15))
            for s in QApplication.screens()
        )
        if saved_x != -1 and on_screen:
            self.move(saved_x, saved_y)
        else:
            self._reset_position_to_default()

    def _reset_position_to_default(self):
        screen = self._get_active_screen()
        default_x = screen.x() + screen.width() - self.width() - 28
        default_y = screen.y() + screen.height() - self.height() - 28
        self.move(default_x, default_y)
        self._save_position()

    def _on_screen_changed(self):
        """Clamp bar within visible boundaries when screen resolution or monitor changes."""
        screen = self._get_active_screen()
        cur_x = self.x()
        cur_y = self.y()
        max_x = screen.x() + screen.width() - self.width() - 8
        min_x = screen.x() + 8
        max_y = screen.y() + screen.height() - self.height() - 8
        min_y = screen.y() + 8

        new_x = max(min_x, min(cur_x, max_x))
        new_y = max(min_y, min(cur_y, max_y))

        if new_x != cur_x or new_y != cur_y:
            self.move(new_x, new_y)
            self._save_position()
        if self.menu_overlay and self.menu_overlay.isVisible():
            # Adjust menu position on screen change
            menu_w = self.menu_overlay.width()
            menu_h = self.menu_overlay.height()
            pos_x = self.x() + self.width() - menu_w
            if self.y() - menu_h - 10 >= screen.y():
                pos_y = self.y() - menu_h - 10
            else:
                pos_y = self.y() + self.height() + 10
            self.menu_overlay.move(pos_x, pos_y)
        self.update()

    def _restore_physical_position(self):
        """After the window exists, put it back at its saved physical spot if that is on a monitor."""
        if not IS_WINDOWS:
            return
        MONITOR_DEFAULTTONULL = 0
        try:
            hwnd = int(self.winId())
            px, py = self.cfg.get("phys_x"), self.cfg.get("phys_y")
            if px is not None and py is not None and                     user32.MonitorFromPoint(wintypes.POINT(int(px) + 20, int(py) + 20), MONITOR_DEFAULTTONULL):
                phys_move(hwnd, px, py)
            # Safety net: if the bar ended up off every monitor, park it bottom-right of the nearest one
            left, top, right, bottom = phys_window_rect(hwnd)
            cx, cy = (left + right) // 2, (top + bottom) // 2
            if not user32.MonitorFromPoint(wintypes.POINT(cx, cy), MONITOR_DEFAULTTONULL):
                wl, wt, wr, wb = phys_work_area(cx, cy)
                pad = int(28 * (self.devicePixelRatioF() or 1.0))
                phys_move(hwnd, wr - (right - left) - pad, wb - (bottom - top) - pad)
                QTimer.singleShot(200, self._save_position)
        except Exception:
            pass

    def _save_position(self):
        self.cfg["x"] = self.x()
        self.cfg["y"] = self.y()
        try:
            # Physical position too: restoring logical coordinates on a second monitor with
            # different scaling can place the bar off-screen at startup.
            left, top, _, _ = phys_window_rect(int(self.winId()))
            self.cfg["phys_x"], self.cfg["phys_y"] = left, top
        except Exception:
            pass
        self.cfg["is_transparent"] = self.is_transparent
        save_config(self.cfg)

    def _apply_opacity(self, immediate=False, custom_val=None):
        if custom_val is not None:
            target = custom_val
        else:
            target = self.opacity_transparent if self.is_transparent else self.opacity_normal

        if immediate:
            self.setWindowOpacity(target)
        else:
            self.opacity_anim.stop()
            self.opacity_anim.setStartValue(self.windowOpacity())
            self.opacity_anim.setEndValue(target)
            self.opacity_anim.start()

    def _sync_menu_position(self):
        """Glues the menu overlay directly to the floating bar as it moves or glides."""
        if hasattr(self, 'menu_overlay') and self.menu_overlay and self.menu_overlay.isVisible():
            screen = self._get_active_screen()
            menu_w = self.menu_overlay.width()
            menu_h = self.menu_overlay.height()
            pos_x = self.x() + self.width() - menu_w
            pos_x = max(screen.x() + 8, min(pos_x, screen.x() + screen.width() - menu_w - 8))
            if self.y() - menu_h - 10 >= screen.y():
                pos_y = self.y() - menu_h - 10
            else:
                pos_y = self.y() + self.height() + 10
            self.menu_overlay.move(pos_x, pos_y)

    def toggle_menu(self):
        """Toggles the dark glass lyrics popup."""
        if self.menu_overlay.isVisible():
            self.btn_menu.is_active = False
            self.btn_menu.update()
            self.menu_overlay.hide_animated()
        else:
            self.btn_menu.is_active = True
            self.btn_menu.update()
            # Position menu directly above or below the bar
            screen = self._get_active_screen()
            menu_w = self.menu_overlay.width()
            menu_h = self.menu_overlay.height()

            # Align menu right edge with bar right edge
            pos_x = self.x() + self.width() - menu_w
            # Position above bar if enough space, else below
            if self.y() - menu_h - 10 >= screen.y():
                pos_y = self.y() - menu_h - 10
            else:
                pos_y = self.y() + self.height() + 10

            self.menu_overlay.show_animated(QPoint(pos_x, pos_y))

    def _on_menu_closed(self):
        self.btn_menu.is_active = False
        self.btn_menu.update()

    def toggle_transparency(self):
        self.is_transparent = not self.is_transparent
        self.btn_trans.is_active = self.is_transparent
        self.btn_trans.update()
        self._apply_transparency_controls()
        self._apply_opacity(immediate=False)
        if self.menu_overlay.isVisible():
            target_op = self.opacity_transparent if self.is_transparent else 0.98
            self.menu_overlay.setWindowOpacity(max(0.85, target_op))
            self.menu_overlay.update()
        self._save_position()

    def _apply_transparency_controls(self):
        locked = self.is_transparent
        if locked and self.menu_overlay.isVisible():
            self.menu_overlay.hide()
        for widget in (self.cover_art, self.compact_container, self.btn_prev, self.btn_play,
                       self.btn_next, self.volume_slider, self.btn_playlist, self.btn_menu,
                       self.btn_hide, self.btn_bluetooth, self.btn_minimize, self.btn_close):
            widget.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, locked)
        if locked:
            self.inertia_timer.stop()
            self.is_dragging = False

    def toggle_visibility(self):
        """Alt + N now smoothly animates between full bar and compact mini-player mode."""
        self.toggle_compact()

    def _cover_clicked(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            if self.view_mode == "artwork":
                self._set_view_mode(self.previous_view_mode)
            else:
                self.previous_view_mode = self.view_mode
                self._set_view_mode("artwork")
            event.accept()

    def toggle_compact(self):
        if self.is_transparent:
            return
        if self.view_mode == "artwork":
            self._set_view_mode("compact")
        else:
            self._set_view_mode("full" if self.view_mode == "compact" else "compact")

    def _set_view_mode(self, mode):
        if not self.isVisible():
            self.show()
            self.raise_()
            self.activateWindow()
        self.size_anim.stop()
        self.view_mode = mode
        self.is_compact = mode != "full"
        self.cover_art.set_spinning(mode == "artwork")
        if self.menu_overlay.isVisible() and mode != "full":
            self.menu_overlay.hide_animated()
        self.content_container.hide()
        self.compact_container.hide()
        target_w = {"full": self.width_normal, "compact": self.width_compact,
                    "artwork": self.width_artwork}[mode]
        start_w = self.width()
        self._anim_start_x = self.x()
        self._anim_start_w = start_w
        self._anim_target_w = target_w
        self._target_x = max(self._get_active_screen().left(), self.x() + start_w - target_w)
        self.size_anim.setStartValue(0.0)
        self.size_anim.setEndValue(1.0)
        self.size_anim.start()

    def _on_size_anim_tick(self, progress):
        # Smooth interpolation of width and right-anchored X position
        cur_w = int(round(self._anim_start_w + (self._anim_target_w - self._anim_start_w) * progress))
        cur_x = int(round(self._anim_start_x + (self._target_x - self._anim_start_x) * progress))
        self.setFixedWidth(cur_w)
        self.move(cur_x, self.y())
        self.update()

    def _on_size_anim_finished(self):
        if self.spotify_worker:
            self.spotify_worker.compact = self.is_compact
        self.setFixedWidth(self._anim_target_w)
        self.content_container.setVisible(self.view_mode == "full")
        self.compact_container.setVisible(self.view_mode == "compact")
        self._save_position()
        self.update()
        # Immediately optimize working set RAM after transition
        QTimer.singleShot(100, self._optimize_memory)

    def moveEvent(self, event):
        super().moveEvent(event)
        self._sync_menu_position()

    def showEvent(self, event):
        super().showEvent(event)
        self._on_screen_changed()

    def enterEvent(self, event):
        # In transparent mode, smoothly reveal on hover for easy clicking
        if self.is_transparent:
            self._apply_opacity(immediate=False, custom_val=0.88)
        super().enterEvent(event)

    def leaveEvent(self, event):
        self._set_seek_hover(False)
        # In transparent mode, return to ghost opacity on mouse leave
        if self.is_transparent:
            self._apply_opacity(immediate=False, custom_val=self.opacity_transparent)
        super().leaveEvent(event)

    def mouseDoubleClickEvent(self, event):
        if self.is_transparent:
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            self.toggle_compact()
            event.accept()
            return
        super().mouseDoubleClickEvent(event)

    def mousePressEvent(self, event):
        if self.is_transparent:
            event.accept()
            return
        if event.button() == Qt.MouseButton.LeftButton:
            # Check if click was on the bottom progress bar area (height - 8 to height)
            if event.position().y() >= self.height() - 8 and self.track_dur > 0:
                self._handle_seek(event.position().x())
                event.accept()
                return

            self.inertia_timer.stop()
            self.is_dragging = True
            hwnd = int(self.winId())
            cx, cy = phys_cursor()
            left, top, _, _ = phys_window_rect(hwnd)
            self.drag_offset = QPoint(cx - left, cy - top)  # physical pixels
            self.mouse_history.clear()
            now = time.time()
            self.mouse_history.append((cx, cy, now))
            event.accept()

    def _on_seek_tip_anim_tick(self, val):
        self.seek_tip_opacity = float(val)
        self.update()

    def _set_seek_hover(self, active, x_pos=None):
        if x_pos is not None:
            self.seek_hover_x = x_pos
        if self.seek_hover_active != active:
            self.seek_hover_active = active
            self.seek_tip_anim.stop()
            self.seek_tip_anim.setStartValue(self.seek_tip_opacity)
            self.seek_tip_anim.setEndValue(1.0 if active else 0.0)
            self.seek_tip_anim.start()
        elif active:
            self.update()

    def _verify_seek_hover_state(self):
        """Watchdog to guarantee seek hover tooltip immediately fades out whenever mouse leaves seek region."""
        if not self.seek_hover_active and self.seek_tip_opacity <= 0.01:
            return
        if not self.isVisible() or self.is_compact or self.track_dur <= 0:
            self._set_seek_hover(False)
            return
        # Check global cursor position relative to this widget
        cursor_pos = self.mapFromGlobal(self.cursor().pos())
        cx = cursor_pos.x()
        cy = cursor_pos.y()
        bar_x1 = 66.0
        bar_x2 = self.width() - 24.0
        if cy < self.height() - 9 or cy > self.height() or cx < bar_x1 or cx > bar_x2:
            self._set_seek_hover(False)

    def mouseMoveEvent(self, event):
        # Track 60 FPS hover on seek bar with precision bounds (only the bottom 8px strip)
        px = event.position().x()
        py = event.position().y()
        bar_x1 = 66.0
        bar_x2 = self.width() - 24.0
        if not self.is_compact and self.track_dur > 0 and py >= self.height() - 8 and px >= bar_x1 and px <= bar_x2:
            self._set_seek_hover(True, px)
        elif self.seek_hover_active:
            self._set_seek_hover(False)

        if self.is_dragging and event.buttons() == Qt.MouseButton.LeftButton:
            cx, cy = phys_cursor()
            phys_move(int(self.winId()), cx - self.drag_offset.x(), cy - self.drag_offset.y())
            self._sync_menu_position()
            now = time.time()
            self.mouse_history.append((cx, cy, now))
            event.accept()

    def mouseReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton and self.is_dragging:
            self.is_dragging = False
            now = time.time()
            cx, cy = phys_cursor()
            self.mouse_history.append((cx, cy, now))
            event.accept()

            # Multi-window velocity sampling to reliably capture both long sweeps and fast flick releases
            candidates = []
            for window_sec in (0.04, 0.08, 0.12, 0.18):
                recent = [p for p in self.mouse_history if (now - p[2]) <= window_sec]
                if len(recent) >= 2:
                    dt = recent[-1][2] - recent[0][2]
                    if dt >= 0.005:
                        vx = (recent[-1][0] - recent[0][0]) / dt
                        vy = (recent[-1][1] - recent[0][1]) / dt
                        spd = math.hypot(vx, vy)
                        candidates.append((vx, vy, spd))

            if candidates:
                best_vx, best_vy, best_spd = max(candidates, key=lambda c: c[2])
                dpr = self.devicePixelRatioF() or 1.0  # Thresholds were tuned in logical pixels
                if best_spd > 90.0 * dpr:  # Natural fling threshold
                    max_speed = 4500.0 * dpr
                    if best_spd > max_speed:
                        scale = max_speed / best_spd
                        best_vx *= scale
                        best_vy *= scale
                    self.inertia_vx = best_vx
                    self.inertia_vy = best_vy
                    left, top, _, _ = phys_window_rect(int(self.winId()))
                    self.cur_phys_x = float(left)
                    self.cur_phys_y = float(top)
                    self.inertia_timer.start()
                    return

            self._save_position()

    def _on_inertia_tick(self):
        fps_dt = 1.0 / 60.0
        self.cur_phys_x += self.inertia_vx * fps_dt
        self.cur_phys_y += self.inertia_vy * fps_dt

        # Exponential decay friction for a butter-smooth glide (0.91 decay factor for longer, satisfying throw)
        self.inertia_vx *= 0.91
        self.inertia_vy *= 0.91

        # Screen boundaries (physical pixels, monitor under the bar) with gentle rubber bounce
        hwnd = int(self.winId())
        left, top, right, bottom = phys_window_rect(hwnd)
        win_w, win_h = right - left, bottom - top
        wl, wt, wr, wb = phys_work_area(self.cur_phys_x + win_w / 2, self.cur_phys_y + win_h / 2)
        pad = 8 * (self.devicePixelRatioF() or 1.0)
        min_x = float(wl + pad)
        max_x = float(wr - win_w - pad)
        min_y = float(wt + pad)
        max_y = float(wb - win_h - pad)

        if self.cur_phys_x < min_x:
            self.cur_phys_x = min_x
            self.inertia_vx = -self.inertia_vx * 0.35
        elif self.cur_phys_x > max_x:
            self.cur_phys_x = max_x
            self.inertia_vx = -self.inertia_vx * 0.35

        if self.cur_phys_y < min_y:
            self.cur_phys_y = min_y
            self.inertia_vy = -self.inertia_vy * 0.35
        elif self.cur_phys_y > max_y:
            self.cur_phys_y = max_y
            self.inertia_vy = -self.inertia_vy * 0.35

        phys_move(hwnd, self.cur_phys_x, self.cur_phys_y)
        self._sync_menu_position()

        # Stop when velocity drops below perceptible threshold
        if math.hypot(self.inertia_vx, self.inertia_vy) < 18.0 * (self.devicePixelRatioF() or 1.0):
            self.inertia_timer.stop()
            self._save_position()

    def _handle_seek(self, click_x):
        bar_left = 60.0
        bar_right = self.width() - 16.0
        bar_w = bar_right - bar_left
        ratio = max(0.0, min(1.0, (click_x - bar_left) / bar_w))
        target_sec = ratio * self.track_dur
        self.track_pos = target_sec
        self.update()
        self._media_command("seek", target_sec)

    def _on_play_pause_clicked(self):
        if getattr(self, 'is_playing_internal', False) and getattr(self, 'internal_player', None):
            from PyQt6.QtMultimedia import QMediaPlayer
            if self.internal_player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
                self.internal_player.pause()
                self.btn_play.icon_type = "play"
                self.btn_c_play.icon_type = "play"
            else:
                self.internal_player.play()
                self.btn_play.icon_type = "pause"
                self.btn_c_play.icon_type = "pause"
            self.btn_play.update()
            self.btn_c_play.update()
            return

        # Optimistic UI update for Spotify session
        curr = self.btn_play.icon_type
        self.btn_play.icon_type = "play" if curr == "pause" else "pause"
        self.btn_play.update()
        self._media_command("toggle_play")

    def wheelEvent(self, event):
        if self.is_transparent:
            event.accept()
            return
        # Mouse wheel over bar controls volume: Up = +5%, Down = -5%
        delta = event.angleDelta().y()
        if delta > 0:
            self._adjust_volume(0.05)
        elif delta < 0:
            self._adjust_volume(-0.05)
        event.accept()

    def _set_selected_track(self, title, artist, pixmap=None, audio_url="", duration_sec=30.0):
        # Lock in-bar labels to user's selected track
        self._is_showing_toast = True
        self.title_label.set_text(title)
        self.artist_label.set_text(artist)
        self._vol_toast_timer.start(10000)
        self.btn_play.icon_type = "pause"
        self.btn_play.update()
        self.btn_c_play.icon_type = "pause"
        self.btn_c_play.update()

        if pixmap and not pixmap.isNull():
            self.cover_art.set_pixmap(pixmap)
            self.accent_color = extract_accent_color(pixmap)

        if self.menu_overlay:
            self.menu_overlay.update_track_info(title, artist, pixmap)
            self.menu_overlay.switch_tab("lyrics")

        # Play audio immediately inside the bar without needing Spotify open!
        if audio_url:
            self.play_standalone_audio(audio_url, duration_sec)
        self.update()

    def _on_internal_pos_changed(self, pos_ms):
        if self.is_playing_internal:
            self.track_pos = pos_ms / 1000.0
            self.update()
            if hasattr(self, 'menu_overlay') and self.menu_overlay and self.menu_overlay.isVisible():
                self.menu_overlay.update_position(self.track_pos)

    def _on_internal_dur_changed(self, dur_ms):
        if self.is_playing_internal and dur_ms > 0:
            self.track_dur = dur_ms / 1000.0
            self.update()

    def _on_internal_state_changed(self, state):
        if self.is_playing_internal:
            from PyQt6.QtMultimedia import QMediaPlayer
            is_play = (state == QMediaPlayer.PlaybackState.PlayingState)
            self.btn_play.icon_type = "pause" if is_play else "play"
            self.btn_play.update()
            self.btn_c_play.icon_type = "pause" if is_play else "play"
            self.btn_c_play.update()

    def stop_standalone_audio(self):
        """Stops standalone audio playback and returns control to native Spotify."""
        if getattr(self, 'internal_player', None):
            self.internal_player.stop()
        self.is_playing_internal = False
        self._is_showing_toast = False

    def play_standalone_audio(self, audio_url, duration_sec=30.0):
        """Plays audio preview immediately inside the bar without needing Spotify open!"""
        if getattr(self, 'internal_player', None) and audio_url:
            from PyQt6.QtCore import QUrl
            self.is_playing_internal = True
            self.track_pos = 0.0
            self.track_dur = duration_sec if duration_sec > 0 else 30.0
            self.internal_player.setSource(QUrl(audio_url))
            self.internal_player.play()
            self.btn_play.icon_type = "pause"
            self.btn_play.update()
            self.btn_c_play.icon_type = "pause"
            self.btn_c_play.update()
            self.update()

    def _refresh_volume(self):
        if self.volume_slider.isSliderDown() or self._volume_timer.isActive():
            return
        if self._remote_controls:
            state = self._remote_state or {}
            value = state.get("volume_percent")
            available = state.get("supports_volume", False) and value is not None
        else:
            value, _ = change_volume(read_only=True)
            available = value is not None
        self.volume_slider.setEnabled(available)
        if available:
            self.volume_slider.blockSignals(True)
            self.volume_slider.setValue(value)
            self.volume_slider.blockSignals(False)

    def _volume_slider_changed(self, value):
        self._volume_timer.start(200)

    def _apply_slider_volume(self):
        value = self.volume_slider.value()
        if self._remote_controls and self._mobile_running():
            self._remote_state["volume_percent"] = value
            self.mobile_worker.send("volume", value)
        else:
            change_volume(absolute=value / 100)

    def _adjust_volume(self, delta):
        if self._remote_controls and self._mobile_running():
            volume = self._remote_state.get("volume_percent")
            if volume is None or not self._remote_state.get("supports_volume"):
                self._show_status_toast("Volume unavailable", "Use the playback device or Bluetooth controls", 2500)
                return
            volume = max(0, min(100, volume + round(delta * 100)))
            self._remote_state["volume_percent"] = volume
            self.mobile_worker.send("volume", volume)
            self._refresh_volume()
            self._show_volume_toast(f"Volume: {volume}%", "Spotify device")
            return
        pct, target = change_volume(delta)
        if pct is not None:
            self._refresh_volume()
            self._show_volume_toast(f"Volume: {pct}%", f"{target} Volume")

    def _show_volume_toast(self, title_text, artist_text):
        if not self._is_showing_toast:
            self._saved_title = self.title_label.text_content
            self._saved_artist = self.artist_label.text_content
            self._is_showing_toast = True

        self.title_label.set_text(title_text)
        self.artist_label.set_text(artist_text)
        self._vol_toast_timer.start(1400)

    def _restore_labels_after_toast(self):
        self._is_showing_toast = False
        self.title_label.set_text(self._saved_title)
        self.artist_label.set_text(self._saved_artist)

    def _show_status_toast(self, title_text, artist_text, duration_ms=3000):
        """Temporarily shows a status message in the title/artist labels (like the volume toast)."""
        if not self._is_showing_toast:
            self._saved_title = self.title_label.text_content
            self._saved_artist = self.artist_label.text_content
            self._is_showing_toast = True
        self.title_label.set_text(title_text)
        self.artist_label.set_text(artist_text)
        self._vol_toast_timer.start(duration_ms)
        if self.is_compact:
            # Title/artist are hidden in compact mode: show the message next to the playlist button
            anchor = self.cover_art
            QToolTip.showText(anchor.mapToGlobal(QPoint(0, -36)), title_text + "\n" + artist_text,
                              anchor, QRect(), min(duration_ms, 6000))

    def _playlist_busy(self):
        return self.playlist_worker is not None and self.playlist_worker.isRunning()

    def _run_playlist_helper(self, command, args=None, timeout=25):
        for b in (self.btn_playlist,):
            b.is_active = True
            b.update()
        self.playlist_worker = PlaylistWorker(command, args, timeout)
        self.playlist_worker.result_ready.connect(self._on_playlist_helper_result)
        self.playlist_worker.start()

    def _trigger_playlist_add(self):
        if self._playlist_busy():
            return
        if not (self.cfg.get("spotify_client_id") or "").strip():
            if not self._prompt_client_id():
                return
        title = self._saved_title if self._is_showing_toast else self.title_label.text_content
        artist = self._saved_artist if self._is_showing_toast else self.artist_label.text_content
        self._show_status_toast("Loading playlists...", "Asking Spotify", 25000)
        self._run_playlist_helper("list", [title or "", artist or ""])

    def _prompt_client_id(self):
        current = self.cfg.get("spotify_client_id", "") or ""
        # The bar and lyrics panel are forced topmost every second, so a plain pop-up opened
        # behind them and its modal loop made the bar look frozen. Keep this one on top, on the
        # bar's monitor, and pause the topmost enforcement while it is open.
        dlg = QInputDialog(None)
        dlg.setWindowFlags(Qt.WindowType.Dialog | Qt.WindowType.WindowStaysOnTopHint)
        dlg.setWindowTitle("Spotify Client ID")
        dlg.setLabelText(
            "Enter your Spotify app Client ID to connect your account.\n"
            "Register http://127.0.0.1:8888/callback as its redirect URI."
        )
        dlg.setTextValue(current)
        dlg.resize(420, dlg.sizeHint().height())
        screen = self._get_active_screen()
        dlg.move(screen.x() + (screen.width() - 420) // 2, screen.y() + screen.height() // 3)
        self._topmost_timer.stop()
        try:
            dlg.show()
            dlg.raise_()
            dlg.activateWindow()
            edit = dlg.findChild(QLineEdit)
            if edit:
                # Select the old ID so pasting replaces it instead of appending to it
                QTimer.singleShot(0, lambda: (edit.setFocus(), edit.selectAll()))
            # Seen live: when opened from the tray menu, Windows sometimes hid the pop-up's window
            # while it was still waiting for input, so nothing showed and the bar was blocked.
            # While it is open, show it again if its window has been hidden.
            hwnd = int(dlg.winId())
            def keep_shown():
                if IS_WINDOWS and dlg.isVisible() and not user32.IsWindowVisible(hwnd):
                    user32.ShowWindow(hwnd, 5)  # SW_SHOW
                    user32.SetForegroundWindow(hwnd)
            watchdog = QTimer(dlg)
            watchdog.timeout.connect(keep_shown)
            watchdog.start(300)
            ok = dlg.exec() == 1
            watchdog.stop()
            text = dlg.textValue()
        finally:
            self._topmost_timer.start()
            dlg.deleteLater()
        if not ok:
            return False
        new_id = "".join(text.split())
        import re
        if not re.fullmatch(r"[0-9a-fA-F]{32}", new_id):
            self._show_status_toast("That isn't a Client ID", "It's 32 letters/numbers from the app's Settings", 6000)
            return False
        if new_id != current:
            # The saved sign-in belongs to the old developer app: drop it and sign in with the new one
            self.cfg["spotify_client_id"] = new_id
            save_config(self.cfg)
            for name in ("spotify_token.json", "playlist_cache.json"):
                try:
                    os.remove(os.path.join(os.path.dirname(os.path.abspath(__file__)), name))
                except OSError:
                    pass
            if self._mobile_running():
                self._stop_mobile_worker()
            if current:
                # Switching apps (first-time setup signs in on its own when needed)
                QTimer.singleShot(0, self._start_spotify_login)
        return True

    def _start_spotify_login(self):
        if self._playlist_busy():
            if self.playlist_worker.command != "login":
                return
            # A previous sign-in is still waiting in the browser (it holds the callback port for
            # up to 3 minutes): cancel it and start over, e.g. after changing the Client ID.
            self.playlist_worker.cancel()
        if not (self.cfg.get("spotify_client_id") or "").strip():
            if not self._prompt_client_id():
                return
        self._show_status_toast("Sign in to Spotify", "Finish in your browser...", 200000)
        self._run_playlist_helper("login", timeout=200)

    def _on_playlist_helper_result(self, command, result):
        for b in (self.btn_playlist,):
            b.is_active = False
            b.update()

        if result.get("need_client_id"):
            self._show_status_toast("Spotify Client ID needed", "Tray menu > Set Spotify Client ID", 5000)
            return
        if result.get("need_login"):
            self._start_spotify_login()
            return

        if command == "login":
            if result.get("success"):
                self._show_status_toast("Signed in to Spotify", "Playlists and phone mode are ready", 4000)
                self.mobile_mode = True
                self.cfg["mobile_mode"] = True
                save_config(self.cfg)
                self.menu_overlay.set_mobile_label(True)
                if not self._mobile_running():
                    self._start_mobile_worker()
            else:
                self._show_status_toast("Spotify sign-in failed", result.get("message", ""), 5000)
        elif command == "list":
            if result.get("success"):
                self._vol_toast_timer.stop()
                self._restore_labels_after_toast()
                self._show_playlist_menu(result.get("track") or {}, result.get("playlists") or [])
            else:
                self._show_status_toast("Couldn't load playlists", result.get("message", ""), 5000)
        elif command == "add":
            track = self._playlist_track or {}
            if result.get("success"):
                self._show_status_toast(f"Added: {track.get('name', 'Song')}", f"to {track.get('playlist', 'playlist')}", 3500)
            else:
                self._show_status_toast("Couldn't add song", result.get("message", ""), 5000)

        QTimer.singleShot(500, self._optimize_memory)

    def _show_playlist_menu(self, track, playlists):
        menu = QMenu(self)
        menu.setWindowFlags(menu.windowFlags() | Qt.WindowType.WindowStaysOnTopHint)
        menu.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        menu.setStyleSheet(PLAYLIST_MENU_STYLE)

        song = track.get("name", "Current song")
        header = menu.addAction(f"Add \"{song[:32]}\" to...")
        header.setEnabled(False)
        menu.addSeparator()

        if not playlists:
            empty = menu.addAction("No playlists you can edit")
            empty.setEnabled(False)
        for pl in playlists:
            name = pl.get("name", "Untitled")
            act = menu.addAction(name if len(name) <= 40 else name[:39] + "…")
            act.triggered.connect(lambda _=False, p=pl: self._add_to_playlist(track, p))

        # Open above the bar if there is room, otherwise below
        hint = menu.sizeHint()
        anchor = self.cover_art if self.is_compact else self.btn_playlist
        btn_global = anchor.mapToGlobal(QPoint(0, 0))
        screen = self._get_active_screen()
        x = max(screen.x() + 8, min(btn_global.x() - hint.width() // 2, screen.x() + screen.width() - hint.width() - 8))
        if self.y() - hint.height() - 8 >= screen.y():
            y = self.y() - hint.height() - 8
        else:
            y = self.y() + self.height() + 8
        menu.exec(QPoint(x, y))
        menu.deleteLater()

    def _add_to_playlist(self, track, playlist):
        if self._playlist_busy() or not track.get("uri"):
            return
        self._playlist_track = {"name": track.get("name", "Song"), "playlist": playlist.get("name", "playlist")}
        self._show_status_toast("Adding...", playlist.get("name", ""), 25000)
        self._run_playlist_helper("add", [playlist["id"], track["uri"]])

    # ---------------------------------------------------------- Phone mode

    def _mobile_running(self):
        return self.mobile_worker is not None and self.mobile_worker.isRunning()

    def toggle_mobile_mode(self):
        if not IS_WINDOWS:
            self._start_spotify_login()
            return
        if not self.mobile_mode and not (self.cfg.get("spotify_client_id") or "").strip():
            if not self._prompt_client_id():
                return
        self.mobile_mode = not self.mobile_mode
        self.cfg["mobile_mode"] = self.mobile_mode
        save_config(self.cfg)
        self.menu_overlay.set_mobile_label(self.mobile_mode)
        if self.mobile_mode:
            self._start_mobile_worker()
            self._show_status_toast("Phone mode on", "Following Spotify on any device", 2500)
        else:
            self._stop_mobile_worker()
            self._show_status_toast("Phone mode off", "Showing this PC only", 2500)

    def _start_mobile_worker(self):
        if self._mobile_running():
            return
        self.mobile_worker = MobileModeWorker()
        self.mobile_worker.state_received.connect(self._on_mobile_state)
        self.mobile_worker.start()

    def _stop_mobile_worker(self):
        if self.mobile_worker:
            try:
                self.mobile_worker.state_received.disconnect(self._on_mobile_state)
            except Exception:
                pass
            self.mobile_worker.stop()
            self.mobile_worker = None
        self._remote_state = None
        self._remote_controls = False
        self._remote_art_bytes = None
        QTimer.singleShot(300, self._optimize_memory)

    def _on_mobile_state(self, msg):
        mtype = msg.get("type")
        if mtype == "state":
            self._remote_state = msg
            self._remote_received_at = time.monotonic()
            if not msg.get("active"):
                self._remote_art_bytes = None
            elif "art_b64" in msg:  # Helper only sends cover art when it changes
                b64 = msg.get("art_b64")
                try:
                    import base64
                    self._remote_art_bytes = base64.b64decode(b64) if b64 else None
                except Exception:
                    self._remote_art_bytes = None
            self._on_spotify_update(self._local_state)
            self._refresh_volume()
        elif mtype == "error":
            if msg.get("need_login") and self.mobile_mode:
                self._start_spotify_login()
            else:
                self._show_status_toast("Spotify Connect", msg.get("message", "Connection failed"), 4000)
        elif mtype == "stopped":
            self._remote_state = None
            self._remote_controls = False

    def _apply_remote_state(self, data):
        """In phone mode, swap in the account's playback when this PC's Spotify isn't playing."""
        rs = self._remote_state
        if self.mobile_mode and rs is not None and not rs.get("active") and not self.is_playing_internal:
            self._remote_controls = False
            if self.spotify_worker:
                self.spotify_worker.remote_playing = False
            return {"title": "Waiting for Spotify...", "artist": "Start playback on your phone"}
        if not self.mobile_mode or not rs or getattr(self, 'is_playing_internal', False):
            self._remote_controls = False
            if self.spotify_worker:
                self.spotify_worker.remote_playing = False
            if not data.get("is_active") and (self.mobile_mode or not data):
                return dict(data, title="Waiting for Spotify...", artist="Play on your phone" if self._mobile_running() else "Sign in from the widget menu")
            return data
        if self.spotify_worker:
            self.spotify_worker.remote_playing = bool(rs.get("is_playing"))
        pos = rs.get("position_sec", 0.0)
        if rs.get("is_playing"):
            pos += time.monotonic() - self._remote_received_at
        dur = rs.get("duration_sec", 0.0)
        self._remote_controls = True
        return {
            "is_active": True,
            "title": rs.get("title") or "Unknown Track",
            "artist": rs.get("artist") or "Unknown Artist",
            "album": rs.get("album", ""),
            "is_playing": rs.get("is_playing", False),
            "can_play_pause": True,
            "can_next": True,
            "can_prev": True,
            "position_sec": min(pos, dur) if dur > 0 else pos,
            "duration_sec": dur,
            "thumbnail_bytes": self._remote_art_bytes,
            "source": rs.get("source"),
        }

    # ---------------------------------------------------------- Smart Shuffle indicator

    def _update_track_source(self, data):
        """Shows the sparkle badge when the song is a Smart Shuffle pick rather than from the playlist."""
        if self._remote_controls:
            # Phone mode: the watch helper already worked it out
            self._source_key = None
            self.cover_art.set_smart_badge(data.get("source") == "smart")
            return
        key = f"{data.get('title', '')}||{data.get('artist', '')}" if data.get("is_active") else None
        if key == self._source_key:
            return
        self._source_key = key
        self.cover_art.set_smart_badge(False)
        if not key or not self._signed_in():
            return
        # Ask Spotify shortly after the song changes (its player info lags a little behind Windows)
        if self._source_timer is None:
            self._source_timer = QTimer(self)
            self._source_timer.setSingleShot(True)
            self._source_timer.timeout.connect(self._check_track_source)
        self._source_timer.start(1500)

    def _signed_in(self):
        token_file = os.path.join(os.path.dirname(os.path.abspath(__file__)), "spotify_token.json")
        return bool((self.cfg.get("spotify_client_id") or "").strip()) and os.path.exists(token_file)

    def _check_track_source(self):
        if self._source_worker is not None and self._source_worker.isRunning():
            self._source_timer.start(1000)
            return
        self._source_worker = PlaylistWorker("source", timeout=20)
        self._source_worker.result_ready.connect(self._on_track_source)
        self._source_worker.start()

    def _on_track_source(self, _command, result):
        if not result.get("success"):
            return  # Signed out / offline: just no badge, never prompt from a background check
        current_title = (self._source_key or "").split("||")[0]
        a, b = (result.get("title") or "").casefold(), current_title.casefold()
        if a and b and not (a.startswith(b) or b.startswith(a)):
            return  # Answer is about a different song than the one showing now
        self.cover_art.set_smart_badge(result.get("source") == "smart")

    def _media_command(self, cmd, arg=None):
        """Routes media buttons to the phone (Web API) or to this PC (Windows media controls)."""
        if self._remote_controls and self._mobile_running():
            self.mobile_worker.send(cmd, arg)
        elif self.mobile_mode and self._remote_state is not None:
            self._show_status_toast("No active Spotify device", "Start playback on your phone", 2500)
        elif self.spotify_worker:
            self.spotify_worker.send_command(cmd, arg)

    def _ensure_topmost(self):
        # Keeps bar and open menu floating over fullscreen games and apps
        if IS_WINDOWS and self.isVisible():
            try:
                hwnd = int(self.winId())
                if hwnd:
                    HWND_TOPMOST = -1
                    SWP_NOMOVE = 0x0002
                    SWP_NOSIZE = 0x0001
                    SWP_NOACTIVATE = 0x0010
                    user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
                if self.menu_overlay and self.menu_overlay.isVisible():
                    m_hwnd = int(self.menu_overlay.winId())
                    if m_hwnd:
                        user32.SetWindowPos(m_hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE)
                # Re-raising the bar puts it above an open tooltip, so lift the tooltip back on top
                for tip in visible_tooltips():
                    make_topmost(int(tip.winId()))
            except Exception:
                pass

    def _on_spotify_update(self, data):
        self._local_state = data
        data = self._apply_remote_state(data)
        self.track_pos = data.get("position_sec", 0.0)
        self.track_dur = data.get("duration_sec", 0.0)

        title = data.get("title", "")
        self.compact_title.set_text(title)
        artist = data.get("artist", "")
        self.compact_artist.set_text(artist)
        is_playing = data.get("is_playing", False)
        thumb_bytes = data.get("thumbnail_bytes")

        # If Spotify itself is actively playing or active, ensure internal standalone player is stopped
        if is_playing and getattr(self, 'is_playing_internal', False):
            self.stop_standalone_audio()

        # Do not overwrite label if displaying volume toast
        if not self._is_showing_toast:
            self.title_label.set_text(title)
            self.artist_label.set_text(artist)
        else:
            self._saved_title = title
            self._saved_artist = artist

        # Update Play/Pause button icon
        expected_icon = "pause" if is_playing else "play"
        if self.btn_play.icon_type != expected_icon:
            self.btn_play.icon_type = expected_icon
            self.btn_play.update()
        if self.btn_c_play.icon_type != expected_icon:
            self.btn_c_play.icon_type = expected_icon
            self.btn_c_play.update()

        # Update cover art & dynamic accent color
        # Decode the cover and sample its accent color only when the image actually changes
        # (this used to run on every 0.35 s update)
        if thumb_bytes is not self._last_thumb_bytes and thumb_bytes != self._last_thumb_bytes:
            self._last_thumb_bytes = thumb_bytes
            self._last_thumb_pm = None
            if thumb_bytes:
                pm = QPixmap()
                if pm.loadFromData(thumb_bytes):
                    self._last_thumb_pm = pm
            if self._last_thumb_pm is not None:
                self.cover_art.set_pixmap(self._last_thumb_pm)
                self.accent_color = extract_accent_color(self._last_thumb_pm)
            else:
                self.cover_art.set_pixmap(None)
                self.accent_color = QColor("#1DB954")
        loaded_pm = self._last_thumb_pm

        self._update_track_source(data)

        # Update menu overlay track info & lyrics if track changed, and sync real-time position
        if self.menu_overlay:
            self.menu_overlay.update_track_info(title, artist, loaded_pm)
            if self.menu_overlay.isVisible():
                self.menu_overlay.update_position(self.track_pos)

        # Update tray tooltip
        if title and artist:
            device = (self._remote_state or {}).get("device_name") if self._remote_controls else None
            suffix = f" ({device})" if device else ""
            self.tray_icon.setToolTip(f"Spotify: {title} - {artist}{suffix}")
            self.tray_title_action.setText(f"♪ {title[:28]}")

        self.update()

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        w, h = self.width(), self.height()
        radius = h / 2.0  # Fully rounded pill (29px radius for 58px height)

        # Background capsule / pill
        bg_rect = QRectF(0.5, 0.5, w - 1.0, h - 1.0)
        bg_path = QPainterPath()
        bg_path.addRoundedRect(bg_rect, radius, radius)

        # Deep obsidian glass fill (adjusts opacity cleanly)
        bg_alpha = 246 if not self.is_transparent else 215
        painter.fillPath(bg_path, QBrush(QColor(18, 18, 22, bg_alpha)))

        # Crisp subtle 1px border
        painter.setPen(QPen(QColor(255, 255, 255, 22), 1.0))
        painter.drawPath(bg_path)

        # Dynamic subtle ambient glow using album accent color (tasteful & elegant)
        if hasattr(self, 'accent_color') and self.accent_color:
            glow_col = QColor(self.accent_color.red(), self.accent_color.green(), self.accent_color.blue(), 18)
            painter.setPen(QPen(glow_col, 2.0))
            painter.drawPath(bg_path)

        # Bottom sleek progress bar line (2px height), aligned under info and controls
        if self.track_dur > 0 and not self.is_compact:
            painter.save()
            painter.setClipPath(bg_path)
            bar_y = h - 3.5
            bar_x1 = 66.0
            bar_x2 = w - 24.0
            total_w = bar_x2 - bar_x1

            # Background track line
            painter.setPen(QPen(QColor(255, 255, 255, 20), 1.6, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
            painter.drawLine(QPointF(bar_x1, bar_y), QPointF(bar_x2, bar_y))

            # Active progress line with dynamic accent color
            progress_ratio = max(0.0, min(1.0, self.track_pos / self.track_dur))
            fill_w = total_w * progress_ratio
            active_color = getattr(self, 'accent_color', QColor("#1DB954"))
            if fill_w > 0:
                painter.setPen(QPen(active_color, 2.0, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap))
                painter.drawLine(QPointF(bar_x1, bar_y), QPointF(bar_x1 + fill_w, bar_y))
            painter.restore()

            # Seek Hover Tooltip with Live Time Preview & Smooth Fade Animation
            tip_alpha = getattr(self, 'seek_tip_opacity', 0.0)
            if tip_alpha > 0.02 and self.seek_hover_x >= bar_x1 and self.seek_hover_x <= bar_x2:
                hover_ratio = max(0.0, min(1.0, (self.seek_hover_x - bar_x1) / total_w))
                hover_sec = hover_ratio * self.track_dur
                
                # Format time cleanly as mm:ss
                h_min = int(hover_sec // 60)
                h_sec = int(hover_sec % 60)
                time_str = f"{h_min}:{h_sec:02d}"

                # Draw ultra-compact floating micro-capsule (does not collide with text or buttons)
                tip_font = QFont("Segoe UI", 7, QFont.Weight.Bold)
                painter.setFont(tip_font)
                fm = QFontMetrics(tip_font)
                str_w = fm.horizontalAdvance(time_str)
                tip_w = str_w + 8
                tip_h = 12
                tip_x = max(bar_x1, min(self.seek_hover_x - (tip_w / 2.0), bar_x2 - tip_w))
                # Slight vertical float animation linked with opacity
                tip_y = bar_y - tip_h - 1.0 - (1.5 * tip_alpha)

                tip_rect = QRectF(tip_x, tip_y, tip_w, tip_h)
                tip_path = QPainterPath()
                tip_path.addRoundedRect(tip_rect, 3.5, 3.5)

                bg_a = int(245 * tip_alpha)
                border_a = int(60 * tip_alpha)
                text_a = int(255 * tip_alpha)

                painter.fillPath(tip_path, QBrush(QColor(10, 10, 14, bg_a)))
                painter.setPen(QPen(QColor(255, 255, 255, border_a), 0.7))
                painter.drawPath(tip_path)

                act_r = active_color.red()
                act_g = active_color.green()
                act_b = active_color.blue()
                painter.setPen(QColor(act_r, act_g, act_b, text_a))
                painter.drawText(tip_rect, Qt.AlignmentFlag.AlignCenter, time_str)

        painter.end()

    def _optimize_memory(self):
        try:
            gc.collect()
            h_process = ctypes.windll.kernel32.OpenProcess(0x1F0FFF, False, os.getpid())
            if h_process:
                ctypes.windll.psapi.EmptyWorkingSet(h_process)
                ctypes.windll.kernel32.CloseHandle(h_process)
        except Exception:
            pass

    def _on_quit(self):
        if self.mobile_worker:
            self.mobile_worker.stop()
        if self.hotkey_worker:
            self.hotkey_worker.stop()
        if self.spotify_worker:
            self.spotify_worker.stop()
        if self.menu_overlay:
            worker = self.menu_overlay.lyrics_worker
            if worker:
                worker.finished.disconnect(self.menu_overlay._lyrics_finished)
                worker.requestInterruption()
                worker.wait()
            self.menu_overlay.close()
        self.tray_icon.hide()
        QApplication.quit()


def main():
    # Robust Windows Mutex for single instance: does not get stuck if process terminates abruptly
    mutex = None
    if IS_WINDOWS:
        mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "SpotifyMiniBar_Global_Mutex")
        ERROR_ALREADY_EXISTS = 183
        if ctypes.windll.kernel32.GetLastError() == ERROR_ALREADY_EXISTS:
            # Another instance is already running
            sys.exit(0)

    app = QApplication(sys.argv)
    app.setApplicationName("SpotifyMiniBar")
    app.setQuitOnLastWindowClosed(False)
    tooltip_filter = TooltipOnTopFilter(app)
    app.installEventFilter(tooltip_filter)

    window = SpotifyBarWindow()
    window.show()

    ret = app.exec()
    if mutex:
        ctypes.windll.kernel32.CloseHandle(mutex)
    sys.exit(ret)


if __name__ == "__main__":
    main()
