#!/usr/bin/env python3
"""LiveCap — interface graphique.

Surveille la chaine YouTube configuree dans watch_live.py et telecharge
ses lives en MP3 des leur lancement. Tous les telechargements passent
par le conteneur Distrobox « tools » (yt-dlp + ffmpeg dedans).
Fermer cette fenetre n'arrete pas la surveillance : seul le bouton
« STOP » / « Arreter » le fait.
"""
import json
import math
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

from PySide6.QtCore import Qt, QSettings, QTimer, QThread, Signal, QUrl
from PySide6.QtGui import QAction, QColor, QDesktopServices, QFont, QIcon, QPainter, QPainterPath, QPalette, QPixmap
from PySide6.QtNetwork import QNetworkAccessManager, QNetworkRequest
from PySide6.QtWidgets import (
    QApplication, QCheckBox, QComboBox, QFileDialog, QFrame, QHBoxLayout, QLabel,
    QLineEdit, QListWidget, QListWidgetItem, QMainWindow, QMenu, QMessageBox,
    QPlainTextEdit, QProgressBar, QPushButton, QScrollArea, QSizePolicy, QStyle, QSystemTrayIcon,
    QTabWidget, QVBoxLayout, QWidget,
)

# ---------------------------------------------------------------------------
# Localisation du projet (watch_live.py + dossiers de telechargement)
# ---------------------------------------------------------------------------

def find_project_dir() -> Path:
    env = os.environ.get("LIVE_RECORDER_DIR")
    candidates = []
    if env:
        candidates.append(Path(env))
    candidates += list(Path.cwd().parents)
    candidates += [p.parent for p in Path.home().glob("Documents/*/watch_live.py")]
    here = Path(__file__).resolve()
    candidates += list(here.parents)
    exe = Path(sys.executable).resolve()
    candidates += list(exe.parents)
    for c in candidates:
        if (c / "watch_live.py").exists():
            return c
    return Path.cwd()


def resource_path(name: str) -> Path:
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return Path(base) / "assets" / name
    return Path(__file__).resolve().parent / "assets" / name


BASE = find_project_dir()
WATCHER = "watch_live.py"
WATCHER_LOG = BASE / "watcher.log"
DEFAULT_DOWNLOAD_DIR = Path.home() / "Téléchargements"
DOWNLOAD_DIR = DEFAULT_DOWNLOAD_DIR  # remplace par le choix sauvegarde au demarrage
SETTINGS_FILE = BASE / "live_settings.json"  # partage avec watch_live.py
HISTORY_FILE = BASE / "history.jsonl"
HEIGHTS = [144, 240, 360, 480, 720, 1080]
BITRATE_LABELS = ["128 kbps", "192 kbps", "320 kbps", "Qualité max (VBR)"]
BITRATE_VALUES = ["128K", "192K", "320K", "0"]
CHECK_LABELS = ["30 secondes", "1 minute", "5 minutes", "10 minutes"]
CHECK_VALUES = [30, 60, 300, 600]
# Aucune chaine configuree par defaut dans le code publie :
# les chaines sont choisies par l'utilisateur dans l'app (reglages locaux). 


def fmt_duration(seconds):
    seconds = max(0, int(seconds or 0))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def is_our_file(name):
    return name.startswith("live_") or bool(re.match(r"\d{4}-\d{2}-\d{2}_.*_live_", name))


def _crop_center(source, w, h):
    scaled = source.scaled(w, h, Qt.KeepAspectRatioByExpanding, Qt.SmoothTransformation)
    x = (scaled.width() - w) // 2
    y = (scaled.height() - h) // 2
    return scaled.copy(x, y, w, h)


def rounded_pixmap(source, w, h, radius=10):
    if source.isNull():
        return source
    cropped = _crop_center(source, w, h)
    out = QPixmap(w, h)
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    path = QPainterPath()
    path.addRoundedRect(0, 0, w, h, radius, radius)
    p.setClipPath(path)
    p.drawPixmap(0, 0, cropped)
    p.end()
    return out


def circular_pixmap(source, size):
    if source.isNull():
        return source
    cropped = _crop_center(source, size, size)
    out = QPixmap(size, size)
    out.fill(Qt.transparent)
    p = QPainter(out)
    p.setRenderHint(QPainter.Antialiasing)
    path = QPainterPath()
    path.addEllipse(0, 0, size, size)
    p.setClipPath(path)
    p.drawPixmap(0, 0, cropped)
    p.end()
    return out


def gui_channel_url(raw):
    raw = str(raw or "").strip()
    if raw.startswith("http"):
        return raw if raw.rstrip("/").endswith("/live") else raw.rstrip("/") + "/live"
    if raw.startswith("@"):
        return f"https://www.youtube.com/{raw}/live"
    if raw.startswith("UC"):
        return f"https://www.youtube.com/channel/{raw}/live"
    return f"https://www.youtube.com/@{raw}/live"


def clean_env():
    """Env pour les sous-processus Distrobox : sans les bibliotheques et
    chemins parasites de l'environnement parent (sinon le Python du
    conteneur peut charger les mauvaises libs / le mauvais interpreteur)."""
    env = dict(os.environ)
    env.pop("LD_LIBRARY_PATH", None)
    parts = [p for p in env.get("PATH", "").split(":")
             if p and "/tmp/.mount_" not in p and "linuxbrew" not in p]
    env["PATH"] = ":".join(["/usr/local/bin", "/usr/bin", "/bin"] + parts)
    return env


def find_download_pids(extra_pattern=None):
    """PID des telechargements yt-dlp lances par LiveCap uniquement :
    option --live-from-start, repertoire de travail dans DOWNLOAD_DIR (et
    motif supplementaire optionnel, ex. un telechargement manuel precis).
    Evite de tuer un yt-dlp lance dans un terminal ou par une autre app."""
    try:
        target = DOWNLOAD_DIR.resolve()
    except Exception:
        target = DOWNLOAD_DIR
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            cmdline = (entry / "cmdline").read_bytes().replace(
                b"\0", b" ").decode("utf-8", "replace")
            if "--live-from-start" not in cmdline or "yt-dlp" not in cmdline:
                continue
            if extra_pattern and extra_pattern not in cmdline:
                continue
            cwd = (entry / "cwd").resolve()
            if cwd == target or target in cwd.parents:
                pids.append(pid)
        except (OSError, PermissionError):
            continue
    return pids


def find_watcher_pids():
    """PID du watcher LiveCap uniquement : interpreteur Python executant le
    watch_live.py du projet (cwd = BASE ou chemin absolu), pas n'importe quel
    processus dont la ligne de commande contient "watch_live.py" (editeur,
    shell, autre script)."""
    try:
        base = BASE.resolve()
        expected = (base / WATCHER).resolve()
    except Exception:
        base = BASE
        expected = BASE / WATCHER
    pids = []
    for entry in Path("/proc").iterdir():
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == os.getpid():
            continue
        try:
            raw = (entry / "cmdline").read_bytes().split(b"\0")
            args = [a.decode("utf-8", "replace") for a in raw if a]
            if len(args) < 2:
                continue
            has_python = any(
                Path(a).name.startswith("python") for a in args[:-1]
            )
            if not has_python:
                continue
            script = args[-1]
            if Path(script).name != WATCHER:
                continue
            script_path = Path(script)
            if not script_path.is_absolute():
                script_path = (entry / "cwd").resolve() / script_path
            if script_path.resolve() != expected:
                continue
            pids.append(pid)
        except (OSError, PermissionError):
            continue
    return pids


def watcher_alive():
    return bool(find_watcher_pids())


# ---------------------------------------------------------------------------
# Onde sonore animee (panneaux d'activite)
# ---------------------------------------------------------------------------

class Waveform(QWidget):
    def __init__(self):
        super().__init__()
        self.setFixedHeight(34)
        self.dark = False
        self.active = False
        self.hot = False
        self.phase = 0
        t = QTimer(self)
        t.timeout.connect(self.tick)
        t.start(140)

    def tick(self):
        self.phase += 1
        self.update()

    def set_state(self, active, hot):
        self.active = active
        self.hot = hot
        self.update()

    def paintEvent(self, _event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        w, h = self.width(), self.height()
        bw = 7
        gap = 3
        bars = max(24, min(110, w // (bw + gap)))
        total = bars * bw + (bars - 1) * gap
        x0 = (w - total) // 2
        cy = h // 2
        for i in range(bars):
            if self.active:
                v = abs(
                    0.55 * math.sin(self.phase * 0.45 + i * 0.62)
                    + 0.45 * math.sin(self.phase * 0.19 + i * 1.37)
                )
                bh = 6 + v * (h - 14)
                color = QColor("#D92B2B") if self.hot else QColor("#14919B")
            else:
                bh = 5 + 2 * abs(math.sin(i * 0.9))
                color = QColor("#3D546C" if self.dark else "#B9C6D4")
            x = x0 + i * (bw + gap)
            p.setPen(Qt.NoPen)
            p.setBrush(color)
            p.drawRoundedRect(x, int(cy - bh / 2), bw, int(bh), bw / 2, bw / 2)
        p.end()


# ---------------------------------------------------------------------------
# Lecteur de processus (telechargement manuel)
# ---------------------------------------------------------------------------

class ProcReader(QThread):
    line_ready = Signal(str)
    frag_ready = Signal(int, int)
    done = Signal(int)

    def __init__(self, proc, tag):
        super().__init__()
        self.proc = proc
        self.tag = tag

    def run(self):
        buf = ""
        try:
            while True:
                chunk = self.proc.stdout.read1(4096)
                if not chunk:
                    break
                buf += chunk.decode("utf-8", "ignore")
                parts = re.split(r"[\r\n]+", buf)
                buf = parts.pop()
                for line in parts:
                    m = re.search(r"\(frag (\d+)/(\d+)\)", line)
                    if m:
                        self.frag_ready.emit(int(m.group(1)), int(m.group(2)))
                    self.emit_line(line)
        except Exception:
            pass
        if buf.strip():
            self.emit_line(buf)
        rc = self.proc.poll()
        self.done.emit(rc if rc is not None else -1)

    def emit_line(self, line):
        line = line.strip()
        if not line or ("[download]" in line and "Destination" not in line):
            return
        self.line_ready.emit(f"[{self.tag}] {line}")


class LiveTestThread(QThread):
    """Verifie si une chaine est en live (yt-dlp dans le conteneur)."""
    result = Signal(str, int)

    def __init__(self, url):
        super().__init__()
        self.url = url

    def run(self):
        label = "MP3"
        try:
            r = subprocess.run(
                ["distrobox", "enter", "tools", "--", "/usr/bin/yt-dlp", "--ignore-config",
                 "--skip-download", "--no-playlist",
                 "--print", "id=%(id)s", "--print", "status=%(live_status)s",
                 "--print", "channel=%(channel)s",
                 "--print", "release=%(release_timestamp)s",
                 "--print", "title=%(title)s", "--", self.url],
                capture_output=True, text=True, timeout=90, env=clean_env())
            meta = {}
            for line in r.stdout.splitlines():
                if "=" in line:
                    k, _, v = line.partition("=")
                    meta[k.strip()] = v.strip()
            try:
                release = int(meta.get("release") or 0)
            except ValueError:
                release = 0
            if meta.get("status") == "is_live" and meta.get("id"):
                start = ""
                if release:
                    import datetime
                    start = " depuis " + datetime.datetime.fromtimestamp(release).strftime("%H:%M")
                self.result.emit(
                    f"EN LIVE : {meta.get('channel', '')} — {meta.get('title', '')}{start}",
                    release)
            else:
                self.result.emit("Hors ligne pour le moment.", 0)
        except Exception as e:
            self.result.emit(f"Test impossible : {e}", 0)


class LivePollThread(QThread):
    """Surveille les chaines en arriere-plan pour notifier un passage en live."""
    result = Signal(object)

    def __init__(self, channels):
        super().__init__()
        self.channels = channels  # liste de (cle, etiquette, url)

    def run(self):
        states = []
        for key, label, url in self.channels:
            st = {"key": key, "label": label, "is_live": False,
                  "id": "", "channel": label, "release_ts": 0}
            try:
                r = subprocess.run(
                    ["distrobox", "enter", "tools", "--", "/usr/bin/yt-dlp", "--ignore-config",
                     "--skip-download", "--no-playlist",
                     "--print", "id=%(id)s", "--print", "status=%(live_status)s",
                     "--print", "channel=%(channel)s",
                     "--print", "release=%(release_timestamp)s", "--", url],
                    capture_output=True, text=True, timeout=90, env=clean_env())
                meta = {}
                for line in r.stdout.splitlines():
                    if "=" in line:
                        k, _, v = line.partition("=")
                        meta[k.strip()] = v.strip()
                if meta.get("status") == "is_live" and meta.get("id"):
                    st["is_live"] = True
                    st["id"] = meta["id"]
                    st["channel"] = meta.get("channel") or label
                    try:
                        st["release_ts"] = int(meta.get("release") or 0)
                    except ValueError:
                        pass
            except Exception:
                pass
            states.append(st)
        self.result.emit(states)


# ---------------------------------------------------------------------------
# Fenetre principale
# ---------------------------------------------------------------------------

REC_STYLE = """
QPushButton#recBtn {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 #E84545, stop:1 #C81E1E);
    color: white; border: none; border-radius: 60px;
    font-size: 24px; font-weight: 800; letter-spacing: 2px;
}
QPushButton#recBtn:hover { background: #E03131; }
QPushButton#recBtn:pressed { background: #A81A1A; }
"""
STOP_STYLE = """
QPushButton#recBtn {
    background: qlineargradient(x1:0, y1:0, x2:0, y2:1,
                stop:0 #2B4054, stop:1 #16202E);
    color: white; border: none; border-radius: 26px;
    font-size: 24px; font-weight: 800; letter-spacing: 2px;
}
QPushButton#recBtn:hover { background: #22384F; }
QPushButton#recBtn:pressed { background: #0F1822; }
"""

APP_STYLE_TEMPLATE = """
QMainWindow { background: %(window_bg)s; }
QFrame#card {
    background: %(card_bg)s; border: 1px solid %(card_border)s; border-radius: 16px;
}
QLabel#title { color: %(title)s; font-size: 23px; font-weight: 800; }
QLabel#subtitle { color: %(muted)s; font-size: 12.5px; }
QLabel#headline { color: %(title)s; font-size: 20px; font-weight: 800; }
QLabel#body { color: %(body)s; font-size: 13px; }
QLabel#small { color: %(muted)s; font-size: 11.5px; }
QLabel#sectionTitle { color: %(title)s; font-size: 14px; font-weight: 700; }
QPushButton#actionBtn {
    background: %(action_bg)s; color: white; border: none; border-radius: 10px;
    padding: 9px 16px; font-size: 13px; font-weight: 700;
}
QPushButton#actionBtn:hover { background: %(action_hover)s; }
QPushButton#actionBtn:pressed { background: %(action_pressed)s; }
QPushButton#actionBtn:disabled { background: %(action_disabled)s; }
QPushButton#ghostBtn {
    background: %(ghost_bg)s; color: %(title)s; border: 1px solid %(ghost_border)s;
    border-radius: 10px; padding: 8px 14px; font-size: 13px; font-weight: 600;
}
QPushButton#ghostBtn:hover { background: %(ghost_hover)s; }
QPushButton#ghostBtn:pressed { background: %(ghost_pressed)s; }
QProgressBar {
    background: %(input_bg)s; border: 1px solid %(input_border)s; border-radius: 6px;
    height: 12px; text-align: center;
}
QProgressBar::chunk { background: %(input_focus)s; border-radius: 5px; }
QListWidget {
    background: %(input_bg)s; color: %(title)s; border: 1px solid %(input_border)s;
    border-radius: 10px; padding: 6px; font-size: 12px;
}
QListWidget::item:selected { background: %(ghost_hover)s; color: %(title)s; }
QCheckBox { color: %(body)s; font-size: 12px; }
QTabWidget::pane {
    border: 1px solid %(card_border)s; border-radius: 12px; top: -1px;
}
QTabBar::tab {
    background: %(input_bg)s; color: %(muted)s; border: 1px solid %(card_border)s;
    border-bottom: none; border-top-left-radius: 10px; border-top-right-radius: 10px;
    padding: 8px 18px; font-size: 13px; font-weight: 700;
}
QTabBar::tab:selected { background: %(card_bg)s; color: %(title)s; }
QTabBar::tab:hover { color: %(title)s; }
QLabel#thumb {
    background: %(input_bg)s; color: %(muted)s; border: 1px solid %(input_border)s;
    border-radius: 10px; font-size: 11px;
}
QComboBox {
    background: %(input_bg)s; border: 1px solid %(input_border)s; border-radius: 10px;
    padding: 8px 10px; font-size: 13px; color: %(title)s;
}
QComboBox:disabled { color: %(muted)s; }
QComboBox::drop-down { border: none; width: 24px; }
QComboBox QAbstractItemView {
    background: %(card_bg)s; color: %(title)s; border: 1px solid %(card_border)s;
    selection-background-color: %(input_focus)s; selection-color: white;
    outline: none; padding: 4px;
}
QLineEdit {
    background: %(input_bg)s; border: 1px solid %(input_border)s; border-radius: 10px;
    padding: 9px 12px; font-size: 13px; color: %(title)s;
}
QLineEdit:focus { border: 2px solid %(input_focus)s; }
QPlainTextEdit#log {
    background: %(log_bg)s; color: %(log_text)s; border: 1px solid %(log_border)s;
    border-radius: 12px; padding: 10px; font-size: 12px;
}
"""

THEMES = {
    "light": {
        "window_bg": "#EDF1F5", "card_bg": "#FFFFFF", "card_border": "#D5DEE7",
        "title": "#1C2B3A", "muted": "#637386", "body": "#44566B",
        "input_bg": "#F7FAFC", "input_border": "#C4D0DD", "input_focus": "#14919B",
        "ghost_bg": "#FFFFFF", "ghost_border": "#C4D0DD",
        "ghost_hover": "#F2F6FA", "ghost_pressed": "#E1EAF2",
        "action_bg": "#1C2B3A", "action_hover": "#2B4054",
        "action_pressed": "#101A26", "action_disabled": "#A9B7C6",
        "log_bg": "#14212F", "log_text": "#CFE0EE", "log_border": "#0E1822",
    },
    "dark": {
        "window_bg": "#101B27", "card_bg": "#1A2B3D", "card_border": "#2B4054",
        "title": "#F2F6FA", "muted": "#93A8BC", "body": "#C3D2E0",
        "input_bg": "#12212F", "input_border": "#35506B", "input_focus": "#1FB6B2",
        "ghost_bg": "#1E3449", "ghost_border": "#3A5872",
        "ghost_hover": "#27435E", "ghost_pressed": "#162A3E",
        "action_bg": "#C81E1E", "action_hover": "#E03131",
        "action_pressed": "#A81A1A", "action_disabled": "#54687E",
        "log_bg": "#0B141D", "log_text": "#CFE0EE", "log_border": "#2B4054",
    },
}


def theme_style(name):
    return APP_STYLE_TEMPLATE % THEMES[name]


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.setWindowTitle("LiveCap")
        self.resize(820, 760)
        self.setMinimumSize(680, 620)

        logo = resource_path("logo-256.png")
        if logo.exists():
            self.setWindowIcon(QIcon(str(logo)))

        self.watcher_proc = None
        self._watcher_log_fh = None
        self.manual_proc = None
        self._manual_reader = None
        self._rec_state = None
        self._watch_offset = WATCHER_LOG.stat().st_size - 131072 if WATCHER_LOG.exists() else 0
        self._watch_offset = max(0, self._watch_offset)
        self._watch_buffer = ""
        self._settings = QSettings("LiveCap", "LiveCap")
        # migration douce depuis l'ancien nom (theme/format/etc.)
        _old_settings = QSettings("Enregistreur de Lives", "Enregistreur de Lives")
        for _key in ("theme", "format", "height", "bitrate", "cleanup", "download_dir", "live_notify", "auto_watch", "check_interval"):
            if self._settings.value(_key) is None and _old_settings.value(_key) is not None:
                self._settings.setValue(_key, _old_settings.value(_key))
        self.theme_name = self._settings.value("theme", "dark")
        if self.theme_name not in THEMES:
            self.theme_name = "dark"

        # reglages partages avec watch_live.py (priorite au fichier JSON)
        global DOWNLOAD_DIR
        self.fmt = "mp3"
        self.max_height = 1080
        self.bitrate = "192K"
        self.cleanup = True
        self.channels = []
        DOWNLOAD_DIR = DEFAULT_DOWNLOAD_DIR
        saved = {}
        try:
            loaded = json.loads(SETTINGS_FILE.read_text())
            if isinstance(loaded, dict):
                saved = loaded
        except Exception:
            saved = {}
        if saved.get("format") in ("mp3", "mp4"):
            self.fmt = saved["format"]
        else:
            qfmt = self._settings.value("format", "mp3")
            if qfmt in ("mp3", "mp4"):
                self.fmt = qfmt
        try:
            if int(saved.get("height", 1080)) in HEIGHTS:
                self.max_height = int(saved["height"])
            else:
                qh = int(self._settings.value("height", 1080))
                if qh in HEIGHTS:
                    self.max_height = qh
        except Exception:
            pass
        if saved.get("bitrate") in BITRATE_VALUES:
            self.bitrate = saved["bitrate"]
        if isinstance(saved.get("cleanup"), bool):
            self.cleanup = saved["cleanup"]
        self.live_notify = True
        if isinstance(saved.get("live_notify"), bool):
            self.live_notify = saved["live_notify"]
        else:
            qln = self._settings.value("live_notify", True)
            self.live_notify = qln not in (False, "false", "False")
        self.auto_watch = True
        if isinstance(saved.get("auto_watch"), bool):
            self.auto_watch = saved["auto_watch"]
        else:
            qaw = self._settings.value("auto_watch", True)
            self.auto_watch = qaw not in (False, "false", "False")
        self.check_interval = 600
        try:
            if int(saved.get("check_interval", 600)) in CHECK_VALUES:
                self.check_interval = int(saved["check_interval"])
            else:
                qci = int(self._settings.value("check_interval", 600))
                if qci in CHECK_VALUES:
                    self.check_interval = qci
        except Exception:
            pass
        if isinstance(saved.get("download_dir"), str) and saved["download_dir"].strip():
            DOWNLOAD_DIR = Path(saved["download_dir"]).expanduser()
        if isinstance(saved.get("channels"), list) and saved["channels"]:
            chans = []
            for e in saved["channels"]:
                if isinstance(e, dict) and str(e.get("id", "")).strip():
                    chans.append({"id": str(e["id"]).strip(),
                                  "label": str(e.get("label") or e["id"]).strip()})
                elif isinstance(e, str) and e.strip():
                    chans.append({"id": e.strip(), "label": e.strip()})
            if chans:
                self.channels = chans

        self._really_quitting = False
        self._tray = None
        self._tray_hint_shown = False

        # etat pause / suivi de progression
        self.paused = False
        self._frag_done = 0
        self._frag_total = 0
        self._live_start_ts = 0
        self._tracking_name = None
        self._probe_duration = None
        self._last_probe = 0.0
        self._history_sig = None
        self._suivi_id = ""
        self._thumb_id = None
        self._thumb_url = None
        self._avatar_for = None
        self._avatar_url = None
        self._speed = None
        self._speed_size = None
        self._speed_time = None
        self._manual_id = None
        self._test_thread = None
        self._poll_thread = None
        self._notified_ids = {}
        self._net = QNetworkAccessManager(self)

        central = QWidget()
        self.setCentralWidget(central)
        self._scroll = None
        self._central = central
        root = QVBoxLayout(central)
        root.setContentsMargins(22, 18, 22, 16)
        root.setSpacing(12)

        # --- en-tete ---
        header = QHBoxLayout()
        if logo.exists():
            from PySide6.QtGui import QPixmap
            pix = QPixmap(str(logo)).scaled(36, 36, Qt.KeepAspectRatio, Qt.SmoothTransformation)
            logo_lbl = QLabel()
            logo_lbl.setPixmap(pix)
            header.addWidget(logo_lbl)
            header.addSpacing(12)
        t = QLabel("LiveCap")
        t.setObjectName("sectionTitle")
        t.setStyleSheet("font-size:17px;font-weight:800;")
        header.addWidget(t)
        header.addStretch(1)
        self.theme_btn = QPushButton("Mode clair")
        self.theme_btn.setObjectName("ghostBtn")
        self.theme_btn.setFixedHeight(34)
        self.theme_btn.clicked.connect(self.toggle_theme)
        header.addWidget(self.theme_btn)
        header.addSpacing(8)
        self.pill = QLabel("ARRÊTÉ")
        self.pill.setAlignment(Qt.AlignCenter)
        self.pill.setFixedSize(118, 34)
        header.addWidget(self.pill)
        root.addLayout(header)

        # --- onglets ---
        self.tabs = QTabWidget()
        tab_surv = QWidget()
        surv_layout = QVBoxLayout(tab_surv)
        surv_layout.setContentsMargins(0, 8, 0, 0)
        surv_layout.setSpacing(12)
        tab_files = QWidget()
        files_layout = QVBoxLayout(tab_files)
        files_layout.setContentsMargins(0, 8, 0, 0)
        files_layout.setSpacing(12)
        tab_settings = QWidget()
        settings_layout = QVBoxLayout(tab_settings)
        settings_layout.setContentsMargins(0, 8, 0, 0)
        settings_layout.setSpacing(12)
        tab_journal = QWidget()
        journal_layout = QVBoxLayout(tab_journal)
        journal_layout.setContentsMargins(0, 8, 0, 0)
        journal_layout.setSpacing(12)
        self.tabs.addTab(tab_surv, "Surveillance")
        self.tabs.addTab(tab_files, "Téléchargements")
        self.tabs.addTab(tab_settings, "Réglages")
        self.tabs.addTab(tab_journal, "Journal")
        self._journal_tab = tab_journal
        root.addWidget(self.tabs, 1)

        # --- carte principale : bouton REC + statut ---
        hero = QFrame()
        hero.setObjectName("card")
        hero.setMinimumHeight(210)
        hero.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        hero_l = QHBoxLayout(hero)
        hero_l.setContentsMargins(22, 18, 22, 18)
        hero_l.setSpacing(22)

        self.rec_btn = QPushButton("REC")
        self.rec_btn.setObjectName("recBtn")
        self.rec_btn.setFixedSize(120, 120)
        self.rec_btn.clicked.connect(self.toggle_watcher)
        hero_left = QVBoxLayout()
        hero_left.setSpacing(8)
        hero_left.addWidget(self.rec_btn)
        self.pause_btn = QPushButton("Pause")
        self.pause_btn.setObjectName("ghostBtn")
        self.pause_btn.setFixedSize(138, 36)
        self.pause_btn.setEnabled(False)
        self.pause_btn.clicked.connect(self.toggle_pause)
        hero_left.addWidget(self.pause_btn)
        hero_l.addLayout(hero_left)

        hero_r = QVBoxLayout()
        hero_r.setSpacing(4)
        # ligne chaine : avatar + nom + bouton tester + miniature du live
        chan_widget = QWidget()
        chan_widget.setFixedHeight(56)
        chan_top = QHBoxLayout(chan_widget)
        chan_top.setContentsMargins(0, 0, 0, 0)
        chan_top.setSpacing(10)
        self.avatar_label = QLabel("?")
        self.avatar_label.setFixedSize(40, 40)
        self.avatar_label.setAlignment(Qt.AlignCenter)
        self.avatar_label.setStyleSheet(
            "background:#14919B;color:white;border-radius:20px;"
            "font-size:15px;font-weight:800;")
        chan_top.addWidget(self.avatar_label, alignment=Qt.AlignVCenter)
        self.channel_label = QLabel(self.channels[0].get("label", "") if self.channels else "")
        self.channel_label.setObjectName("body")
        self.channel_label.setStyleSheet("font-weight:700;")
        self.channel_label.setWordWrap(True)
        chan_top.addWidget(self.channel_label, 1, Qt.AlignVCenter)
        self.thumb_label = QLabel("Miniature du live")
        self.thumb_label.setObjectName("thumb")
        self.thumb_label.setFixedSize(112, 54)
        self.thumb_label.setAlignment(Qt.AlignCenter)
        self.thumb_label.setScaledContents(False)
        self.thumb_label.setVisible(False)  # affichee seulement pendant un live
        chan_top.addWidget(self.thumb_label, alignment=Qt.AlignVCenter)
        hero_r.addWidget(chan_widget)
        self.headline = QLabel("Surveillance arrêtée")
        self.headline.setObjectName("headline")
        hero_r.addWidget(self.headline)
        self.status_text = QLabel(
            "Appuie sur REC : dès que la chaîne passe en live, "
            "le MP3 est téléchargé automatiquement.")
        self.status_text.setObjectName("body")
        self.status_text.setWordWrap(True)
        self.status_text.setMinimumHeight(38)
        hero_r.addWidget(self.status_text)
        self.wave = Waveform()
        self.wave.setVisible(False)  # onde retiree : trop chargee visuellement
        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        self.progress.setTextVisible(False)
        self.progress.setFixedHeight(12)
        self.progress.setVisible(False)
        hero_r.addWidget(self.progress)
        self.file_label = QLabel("")
        self.file_label.setObjectName("small")
        self.file_label.setWordWrap(True)
        hero_r.addWidget(self.file_label)
        hero_l.addLayout(hero_r, 1)
        surv_layout.addWidget(hero)

        # --- format de telechargement (auto + manuel) ---
        fmt_card = QFrame()
        fmt_card.setObjectName("card")
        fmt_card.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        fmt_l = QHBoxLayout(fmt_card)
        fmt_l.setContentsMargins(16, 12, 16, 12)
        fmt_l.setSpacing(10)
        fmt_lab = QLabel("Format")
        fmt_lab.setObjectName("sectionTitle")
        fmt_l.addWidget(fmt_lab)
        self.fmt_mp3_btn = QPushButton("MP3")
        self.fmt_mp3_btn.setObjectName("ghostBtn")
        self.fmt_mp3_btn.setCheckable(True)
        self.fmt_mp3_btn.setFixedWidth(76)
        self.fmt_mp3_btn.clicked.connect(lambda: self.set_format("mp3"))
        fmt_l.addWidget(self.fmt_mp3_btn)
        self.fmt_mp4_btn = QPushButton("MP4")
        self.fmt_mp4_btn.setObjectName("ghostBtn")
        self.fmt_mp4_btn.setCheckable(True)
        self.fmt_mp4_btn.setFixedWidth(76)
        self.fmt_mp4_btn.clicked.connect(lambda: self.set_format("mp4"))
        fmt_l.addWidget(self.fmt_mp4_btn)
        self.height_label = QLabel("Qualité vidéo max :")
        self.height_label.setObjectName("body")
        fmt_l.addWidget(self.height_label)
        self.height_combo = QComboBox()
        self.height_combo.addItems([f"{h}p" for h in HEIGHTS])
        self.height_combo.setCurrentText(f"{self.max_height}p")
        self.height_combo.setFixedWidth(92)
        self.height_combo.currentTextChanged.connect(self.on_height_changed)
        fmt_l.addWidget(self.height_combo)
        self.bitrate_label = QLabel("MP3 :")
        self.bitrate_label.setObjectName("body")
        fmt_l.addWidget(self.bitrate_label)
        self.bitrate_combo = QComboBox()
        self.bitrate_combo.addItems(BITRATE_LABELS)
        self.bitrate_combo.setCurrentText(BITRATE_LABELS[BITRATE_VALUES.index(self.bitrate)])
        self.bitrate_combo.setFixedWidth(122)
        self.bitrate_combo.currentTextChanged.connect(self.on_bitrate_changed)
        fmt_l.addWidget(self.bitrate_combo)
        self.fmt_hint = QLabel("")
        self.fmt_hint.setObjectName("small")
        self.fmt_hint.setWordWrap(True)
        self.fmt_hint.setVisible(False)
        fmt_l.addWidget(self.fmt_hint, 1)
        surv_layout.addWidget(fmt_card)

        # --- telechargement manuel (onglet Surveillance) ---
        manual_card = QFrame()
        manual_card.setObjectName("card")
        manual_card.setSizePolicy(QSizePolicy.Preferred, QSizePolicy.Maximum)
        ml = QVBoxLayout(manual_card)
        ml.setContentsMargins(16, 14, 16, 14)
        ml.setSpacing(8)
        lab = QLabel("Télécharger un live précis")
        lab.setObjectName("sectionTitle")
        ml.addWidget(lab)
        hint = QLabel("Colle le lien d'un live YouTube (en cours ou déjà commencé).")
        hint.setObjectName("small")
        hint.setWordWrap(True)
        ml.addWidget(hint)
        self.url_entry = QLineEdit()
        self.url_entry.setPlaceholderText("https://www.youtube.com/watch?v=…")
        self.url_entry.returnPressed.connect(self.start_manual)
        self.manual_btn = QPushButton("Télécharger en MP3")
        self.manual_btn.setObjectName("actionBtn")
        self.manual_btn.setFixedHeight(38)
        self.manual_btn.clicked.connect(self.start_manual)
        manual_top = QHBoxLayout()
        manual_top.addWidget(self.url_entry, 1)
        manual_top.addWidget(self.manual_btn)
        ml.addLayout(manual_top)
        self.manual_progress = QProgressBar()
        self.manual_progress.setRange(0, 100)
        self.manual_progress.setValue(0)
        self.manual_progress.setTextVisible(False)
        self.manual_progress.setFixedHeight(12)
        self.manual_progress.setVisible(False)
        ml.addWidget(self.manual_progress)
        manual_row = QHBoxLayout()
        self.manual_status = QLabel("")
        self.manual_status.setObjectName("small")
        manual_row.addWidget(self.manual_status, 1)
        self.cancel_manual_btn = QPushButton("Annuler")
        self.cancel_manual_btn.setObjectName("ghostBtn")
        self.cancel_manual_btn.setFixedHeight(30)
        self.cancel_manual_btn.setVisible(False)
        self.cancel_manual_btn.clicked.connect(self.cancel_manual)
        manual_row.addWidget(self.cancel_manual_btn)
        ml.addLayout(manual_row)
        surv_layout.addWidget(manual_card)
        # apercu du journal en bas de l'onglet Surveillance (remplit l'espace)
        mini_head = QHBoxLayout()
        mini_lab = QLabel("Activité récente")
        mini_lab.setObjectName("sectionTitle")
        mini_head.addWidget(mini_lab)
        mini_head.addStretch(1)
        full_log_btn = QPushButton("Journal complet")
        full_log_btn.setObjectName("ghostBtn")
        full_log_btn.setFixedHeight(28)
        full_log_btn.clicked.connect(
            lambda: self.tabs.setCurrentIndex(self.tabs.indexOf(self._journal_tab)))
        mini_head.addWidget(full_log_btn)
        surv_layout.addLayout(mini_head)
        self.mini_log = QPlainTextEdit()
        self.mini_log.setObjectName("log")
        self.mini_log.setReadOnly(True)
        self.mini_log.setMaximumBlockCount(120)
        self.mini_log.setMinimumHeight(90)
        self.mini_log.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        mini_font = QFont("Noto Sans Mono, DejaVu Sans Mono, monospace")
        mini_font.setPointSize(10)
        self.mini_log.setFont(mini_font)
        surv_layout.addWidget(self.mini_log, 1)

        files_card = QFrame()
        files_card.setObjectName("card")
        fl = QVBoxLayout(files_card)
        fl.setContentsMargins(16, 14, 16, 14)
        fl.setSpacing(8)
        lab2 = QLabel("Fichiers")
        lab2.setObjectName("sectionTitle")
        fl.addWidget(lab2)
        self.history_list = QListWidget()
        self.history_list.setMinimumHeight(180)
        self.history_list.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        self.history_list.itemDoubleClicked.connect(self.open_history_item)
        fl.addWidget(self.history_list)
        self.count_label = QLabel("")
        self.count_label.setObjectName("small")
        fl.addWidget(self.count_label)
        open_btn = QPushButton("Ouvrir Téléchargements")
        open_btn.setObjectName("ghostBtn")
        open_btn.setIcon(self.style().standardIcon(QStyle.SP_DialogOpenButton))
        open_btn.clicked.connect(self.open_folder)
        fl.addWidget(open_btn)
        files_layout.addWidget(files_card, 1)

        # --- reglages regroupes (onglet Reglages) ---
        settings_card = QFrame()
        settings_card.setObjectName("card")
        sl = QVBoxLayout(settings_card)
        sl.setContentsMargins(16, 14, 16, 14)
        sl.setSpacing(8)
        set_lab = QLabel("Réglages")
        set_lab.setObjectName("sectionTitle")
        sl.addWidget(set_lab)
        folder_row = QHBoxLayout()
        folder_caption = QLabel("Dossier des téléchargements :")
        folder_caption.setObjectName("body")
        folder_row.addWidget(folder_caption)
        self.folder_label = QLabel(str(DOWNLOAD_DIR))
        self.folder_label.setObjectName("small")
        self.folder_label.setToolTip(str(DOWNLOAD_DIR))
        folder_row.addWidget(self.folder_label, 1)
        browse_btn = QPushButton("Choisir…")
        browse_btn.setObjectName("ghostBtn")
        browse_btn.setFixedHeight(30)
        browse_btn.clicked.connect(self.choose_folder)
        folder_row.addWidget(browse_btn)
        sl.addLayout(folder_row)
        self.cleanup_check = QCheckBox("Nettoyage auto (supprime les fichiers temporaires après conversion)")
        self.cleanup_check.setToolTip("Supprime les fichiers temporaires après une conversion réussie")
        self.cleanup_check.setChecked(self.cleanup)
        self.cleanup_check.stateChanged.connect(self.on_cleanup_changed)
        sl.addWidget(self.cleanup_check)
        self.live_notify_check = QCheckBox("Notification quand la chaîne passe en live (pour cliquer sur REC)")
        self.live_notify_check.setToolTip("L'app vérifie les chaînes régulièrement, même surveillance arrêtée")
        self.live_notify_check.setChecked(self.live_notify)
        self.live_notify_check.stateChanged.connect(self.on_live_notify_changed)
        sl.addWidget(self.live_notify_check)
        self.auto_watch_check = QCheckBox("Démarrer la surveillance automatiquement au lancement de l'app")
        self.auto_watch_check.setToolTip("La surveillance (et le conteneur) démarrent dès l'ouverture de LiveCap")
        self.auto_watch_check.setChecked(self.auto_watch)
        self.auto_watch_check.stateChanged.connect(self.on_auto_watch_changed)
        sl.addWidget(self.auto_watch_check)
        check_row = QHBoxLayout()
        check_caption = QLabel("Vérification des chaînes toutes les :")
        check_caption.setObjectName("body")
        check_row.addWidget(check_caption)
        self.check_combo = QComboBox()
        self.check_combo.addItems(CHECK_LABELS)
        self.check_combo.setCurrentText(CHECK_LABELS[CHECK_VALUES.index(self.check_interval)])
        self.check_combo.setFixedWidth(150)
        self.check_combo.currentTextChanged.connect(self.on_check_interval_changed)
        check_row.addWidget(self.check_combo)
        check_row.addStretch(1)
        sl.addLayout(check_row)
        shortcuts_label = QLabel(
            "Raccourcis clavier :  Espace = REC/STOP  ·  P = Pause/Reprendre  ·  "
            "Ctrl+O = Ouvrir le dossier   (désactivés pendant la saisie de texte)")
        shortcuts_label.setObjectName("small")
        shortcuts_label.setWordWrap(True)
        sl.addWidget(shortcuts_label)
        settings_layout.addWidget(settings_card)

        # --- chaines surveillees ---
        chan_card = QFrame()
        chan_card.setObjectName("card")
        cl = QVBoxLayout(chan_card)
        cl.setContentsMargins(16, 14, 16, 14)
        cl.setSpacing(8)
        chan_lab = QLabel("Chaînes surveillées")
        chan_lab.setObjectName("sectionTitle")
        cl.addWidget(chan_lab)
        self.channels_list = QListWidget()
        self.channels_list.setFixedHeight(66)
        cl.addWidget(self.channels_list)
        chan_row = QHBoxLayout()
        self.channel_entry = QLineEdit()
        self.channel_entry.setPlaceholderText("Colle un @pseudo, un ID (UC…) ou l'URL d'une chaîne")
        self.channel_entry.returnPressed.connect(self.add_channel)
        chan_row.addWidget(self.channel_entry, 1)
        add_btn = QPushButton("Ajouter")
        add_btn.setObjectName("ghostBtn")
        add_btn.clicked.connect(self.add_channel)
        chan_row.addWidget(add_btn)
        remove_btn = QPushButton("Retirer")
        remove_btn.setObjectName("ghostBtn")
        remove_btn.clicked.connect(self.remove_channel)
        chan_row.addWidget(remove_btn)
        cl.addLayout(chan_row)
        settings_layout.addWidget(chan_card)
        settings_layout.addStretch(1)

        # --- journal ---
        log_head = QHBoxLayout()
        lj = QLabel("Journal")
        lj.setObjectName("sectionTitle")
        log_head.addWidget(lj)
        log_head.addStretch(1)
        clear_btn = QPushButton("Effacer")
        clear_btn.setObjectName("ghostBtn")
        clear_btn.setFixedHeight(28)
        clear_btn.clicked.connect(self.clear_logs)
        log_head.addWidget(clear_btn)
        journal_layout.addLayout(log_head)

        self.log_text = QPlainTextEdit()
        self.log_text.setObjectName("log")
        self.log_text.setReadOnly(True)
        self.log_text.setMaximumBlockCount(400)
        mono = QFont("Noto Sans Mono, DejaVu Sans Mono, monospace")
        mono.setPointSize(11)
        self.log_text.setFont(mono)
        self.log_text.setMinimumHeight(200)
        self.log_text.setSizePolicy(QSizePolicy.Expanding, QSizePolicy.Expanding)
        journal_layout.addWidget(self.log_text, 1)

        self.apply_theme(self.theme_name, save=False)
        self.save_format_settings()
        self.update_format_ui()
        self.update_folder_ui()
        self.update_channels_ui()
        self.add_log(f"Prêt. Les MP3 arrivent dans : {DOWNLOAD_DIR}")
        self.setup_tray()
        self.ensure_container_started()
        if self.auto_watch:
            if watcher_alive():
                self.add_log("Surveillance déjà en cours.")
            else:
                self.start_watcher()
                self.add_log("Surveillance démarrée automatiquement au lancement.")

        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(1000)
        self._poll_timer = QTimer(self)
        self._poll_timer.timeout.connect(self.poll_channels)
        self._poll_timer.start(self.check_interval * 1000)
        QTimer.singleShot(4000, self.poll_channels)
        self.refresh()

    # ------------------------------------------------------------------ log
    def add_log(self, msg):
        if re.match(r"\[\d{4}-\d{2}-\d{2}", msg):
            line = msg
        else:
            from datetime import datetime
            line = f"[{datetime.now():%H:%M:%S}] {msg}"
        self.log_text.appendPlainText(line)
        if hasattr(self, "mini_log"):
            self.mini_log.appendPlainText(line)

    def clear_logs(self):
        self.log_text.clear()
        if hasattr(self, "mini_log"):
            self.mini_log.clear()

    def apply_theme(self, name, save=True):
        if name not in THEMES:
            name = "dark"
        self.theme_name = name
        self.setStyleSheet(theme_style(name))
        bg = THEMES[name]["window_bg"]
        if getattr(self, "_central", None) is not None:
            # palette (pas de stylesheet sur le parent : elle masquerait
            # les fonds des boutons enfants)
            widgets = [self._central]
            if getattr(self, "_scroll", None) is not None:
                widgets.append(self._scroll.viewport())
            for w in widgets:
                pal = w.palette()
                pal.setColor(QPalette.Window, QColor(bg))
                w.setPalette(pal)
                w.setAutoFillBackground(True)
        if hasattr(self, "wave"):
            self.wave.dark = (name == "dark")
            self.wave.update()
        if hasattr(self, "theme_btn"):
            self.theme_btn.setText("Mode clair" if name == "dark" else "Mode sombre")
        if save:
            self._settings.setValue("theme", name)
        self._rec_state = None  # force le rafraichissement du bouton REC

    def toggle_theme(self):
        self.apply_theme("light" if self.theme_name == "dark" else "dark")
        self.refresh()

    def format_label(self):
        return "MP3" if self.fmt == "mp3" else f"MP4 (max {self.max_height}p)"

    def save_format_settings(self):
        self._settings.setValue("format", self.fmt)
        self._settings.setValue("height", self.max_height)
        self._settings.setValue("bitrate", self.bitrate)
        self._settings.setValue("cleanup", self.cleanup)
        self._settings.setValue("live_notify", self.live_notify)
        self._settings.setValue("auto_watch", self.auto_watch)
        self._settings.setValue("check_interval", self.check_interval)
        self._settings.setValue("download_dir", str(DOWNLOAD_DIR))
        try:
            BASE.mkdir(parents=True, exist_ok=True)
            SETTINGS_FILE.write_text(json.dumps({
                "format": self.fmt,
                "height": self.max_height,
                "bitrate": self.bitrate,
                "download_dir": str(DOWNLOAD_DIR),
                "cleanup": self.cleanup,
                "live_notify": self.live_notify,
                "auto_watch": self.auto_watch,
                "check_interval": self.check_interval,
                "channels": self.channels,
            }, ensure_ascii=False, indent=2))
        except Exception:
            pass

    def update_format_ui(self):
        selected_style = ("background:#D92B2B;color:white;border:none;border-radius:10px;"
                          "padding:8px 14px;font-size:13px;font-weight:700;")
        for btn, fmt in ((self.fmt_mp3_btn, "mp3"), (self.fmt_mp4_btn, "mp4")):
            selected = (self.fmt == fmt)
            btn.setChecked(selected)
            btn.setStyleSheet(selected_style if selected else "")
        is_mp4 = (self.fmt == "mp4")
        self.height_combo.setEnabled(is_mp4)
        self.height_label.setEnabled(is_mp4)
        self.bitrate_combo.setEnabled(not is_mp4)
        self.bitrate_label.setEnabled(not is_mp4)
        if self.height_combo.currentText() != f"{self.max_height}p":
            self.height_combo.setCurrentText(f"{self.max_height}p")
        self.fmt_hint.setText("Audio seul" if not is_mp4 else "Vidéo + son")

    def set_format(self, fmt):
        if fmt not in ("mp3", "mp4"):
            return
        changed = (fmt != self.fmt)
        self.fmt = fmt
        self.save_format_settings()
        self.update_format_ui()
        self.refresh()
        if changed:
            self.add_log(f"Format choisi : {self.format_label()} "
                         "(appliqué dès le prochain téléchargement)")

    def on_height_changed(self, text):
        try:
            h = int(text.rstrip("p"))
        except (ValueError, AttributeError):
            return
        if h not in HEIGHTS or h == self.max_height:
            return
        self.max_height = h
        self.save_format_settings()
        self.update_format_ui()
        self.refresh()
        self.add_log(f"Qualité vidéo max : {h}p")

    def on_bitrate_changed(self, text):
        if text not in BITRATE_LABELS:
            return
        value = BITRATE_VALUES[BITRATE_LABELS.index(text)]
        if value == self.bitrate:
            return
        self.bitrate = value
        self.save_format_settings()
        self.add_log(f"Bitrate MP3 : {text}")

    def on_cleanup_changed(self, state):
        self.cleanup = bool(state)
        self.save_format_settings()
        self.add_log("Nettoyage auto : " + ("activé" if self.cleanup else "désactivé"))

    def update_folder_ui(self):
        self.folder_label.setText(str(DOWNLOAD_DIR))
        self.folder_label.setToolTip(str(DOWNLOAD_DIR))

    def choose_folder(self):
        global DOWNLOAD_DIR
        chosen = QFileDialog.getExistingDirectory(
            self, "Choisir le dossier des téléchargements", str(DOWNLOAD_DIR))
        if not chosen:
            return
        DOWNLOAD_DIR = Path(chosen)
        self.save_format_settings()
        self.update_folder_ui()
        self._history_sig = None
        self.refresh()
        self.add_log(f"Dossier des téléchargements : {DOWNLOAD_DIR} "
                     "(appliqué dès le prochain téléchargement)")

    def update_channels_ui(self):
        self.channels_list.clear()
        for ch in self.channels:
            label = ch.get("label") or ch["id"]
            text = label if label == ch["id"] else f"{label}  —  {ch['id']}"
            item = QListWidgetItem(text)
            item.setData(Qt.UserRole, ch["id"])
            item.setToolTip(ch["id"])
            self.channels_list.addItem(item)
        if self.channels:
            first = self.channels[0]
            self.channel_label.setText(first.get("label") or first["id"])
            if self._avatar_for != first["id"]:
                self.avatar_label.setText(self._initials(first.get("label", first["id"])))
                self.avatar_label.setPixmap(QPixmap())
                self.fetch_avatar(first)

    def add_channel(self):
        raw = self.channel_entry.text().strip()
        if not raw:
            return
        if raw.lower() in {c["id"].lower() for c in self.channels}:
            self.add_log("Cette chaîne est déjà surveillée.")
            return
        label = raw
        m = re.search(r"@([\w.-]+)", raw)
        if m:
            label = m.group(1)
        elif raw.startswith("UC"):
            label = raw[:12] + "…"
        self.channels.append({"id": raw, "label": label})
        self.channel_entry.clear()
        self.save_format_settings()
        self.update_channels_ui()
        self.add_log(f"Chaîne ajoutée à la surveillance : {label}")

    def remove_channel(self):
        selected = self.channels_list.selectedItems()
        if not selected:
            return
        if len(self.channels) <= 1:
            self.add_log("Il faut garder au moins une chaîne surveillée.")
            return
        ids = {item.data(Qt.UserRole) for item in selected}
        self.channels = [c for c in self.channels if c["id"] not in ids]
        self.save_format_settings()
        self.update_channels_ui()
        self.add_log("Chaîne retirée de la surveillance.")

    def toggle_pause(self):
        pids = find_download_pids()
        if not pids:
            self.add_log("Rien à mettre en pause pour le moment.")
            return
        try:
            if not self.paused:
                for pid in pids:
                    os.kill(pid, signal.SIGSTOP)
                self.paused = True
                self.add_log("Téléchargement en pause (le fichier partiel est conservé).")
            else:
                for pid in pids:
                    os.kill(pid, signal.SIGCONT)
                self.paused = False
                self.add_log("Téléchargement repris là où il était.")
        except (ProcessLookupError, PermissionError) as e:
            self.add_log(f"Pause/reprise impossible : {e}")
        self.refresh()

    def probe_duration(self, path):
        ffprobe = shutil.which("ffprobe") or "/usr/bin/ffprobe"
        if not Path(ffprobe).exists():
            return None
        try:
            # dans l'AppImage, LD_LIBRARY_PATH pointe vers les libs embarquees
            # et casse ffprobe du systeme : on le retire pour le sous-processus
            env = {k: v for k, v in os.environ.items() if k != "LD_LIBRARY_PATH"}
            r = subprocess.run([ffprobe, "-v", "error", "-show_entries", "format=duration",
                                "-of", "csv=p=0", str(path)],
                               capture_output=True, text=True, timeout=3, env=env)
            return float(r.stdout.strip())
        except Exception:
            return None

    def open_history_item(self, item):
        path = item.data(Qt.UserRole)
        if path:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def open_file_folder(self, path):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(path).parent)))

    def play_file(self, path):
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))

    def delete_history_file(self, path):
        path = Path(path)
        ans = QMessageBox.question(
            self, "Supprimer le fichier ?",
            f"Supprimer définitivement\n{path.name}\n({path.stat().st_size/1e6:.1f} Mo) ?",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if ans != QMessageBox.Yes:
            return
        try:
            path.unlink()
            self.add_log(f"Fichier supprimé : {path.name}")
        except OSError as e:
            self.add_log(f"Suppression impossible : {e}")
            return
        self._history_sig = None
        self.refresh()

    def notify_gui(self, title, message):
        if shutil.which("notify-send"):
            try:
                env = {k: v for k, v in os.environ.items() if k != "LD_LIBRARY_PATH"}
                subprocess.run(["notify-send", "-a", "LiveCap", title, message],
                               timeout=5, capture_output=True, env=env)
            except Exception:
                pass

    def on_manual_done(self, video_id, rc):
        self.add_log(f"Téléchargement manuel terminé (code {rc}).")
        if rc != 0:
            return
        ext = "mp4" if self.fmt == "mp4" else "mp3"
        finals = [p for p in DOWNLOAD_DIR.glob(f"*_live_{video_id}.{ext}")]
        finals += [p for p in DOWNLOAD_DIR.glob(f"live_{video_id}.{ext}")]
        final = finals[0] if finals else None
        if final is not None:
            if self.cleanup:
                for p in DOWNLOAD_DIR.glob(f"*{video_id}*"):
                    if p.is_file() and p.resolve() != final.resolve():
                        try:
                            p.unlink()
                        except OSError:
                            pass
            try:
                with HISTORY_FILE.open("a") as fh:
                    fh.write(json.dumps({
                        "video_id": video_id,
                        "filename": final.name,
                        "format": self.fmt,
                        "duration": self.probe_duration(final),
                        "size": final.stat().st_size,
                    }, ensure_ascii=False) + "\n")
            except Exception:
                pass
            self.notify_gui("Téléchargement prêt", final.name)
            self._history_sig = None
            self.refresh()

    # ------------------------------------------------ zone de notification
    def setup_tray(self):
        if not QSystemTrayIcon.isSystemTrayAvailable():
            self.add_log("Zone de notification indisponible sur ce bureau : "
                         "la croix fermera l'app normalement.")
            return
        logo_path = resource_path("logo-256.png")
        icon = QIcon(str(logo_path)) if logo_path.exists() else self.windowIcon()
        tray = QSystemTrayIcon(icon, self)
        tray.setToolTip("LiveCap")
        menu = QMenu()
        self._act_status = QAction("Surveillance arrêtée", self)
        self._act_status.setEnabled(False)
        self._act_open = QAction("Ouvrir l'application", self)
        self._act_open.triggered.connect(self.show_window)
        self._act_toggle = QAction("Démarrer la surveillance", self)
        self._act_toggle.triggered.connect(self._tray_toggle)
        self._act_pause = QAction("Pause / Reprendre", self)
        self._act_pause.triggered.connect(self.toggle_pause)
        self._act_quit = QAction("Quitter complètement", self)
        self._act_quit.triggered.connect(self.really_quit)
        menu.addAction(self._act_status)
        menu.addSeparator()
        menu.addAction(self._act_open)
        menu.addAction(self._act_toggle)
        menu.addAction(self._act_pause)
        menu.addSeparator()
        menu.addAction(self._act_quit)
        tray.setContextMenu(menu)
        tray.activated.connect(self.on_tray_activated)
        tray.show()
        self._tray = tray
        self._tray_menu = menu
        self.add_log("Zone de notification active : la croix réduit l'app dans la zone de "
                     "notification ; clic droit sur l'icône pour la quitter complètement.")

    def show_window(self):
        self.showNormal()
        self.raise_()
        self.activateWindow()

    def on_tray_activated(self, reason):
        if reason in (QSystemTrayIcon.Trigger, QSystemTrayIcon.DoubleClick):
            self.show_window()

    def _tray_toggle(self):
        self.show_window()
        self.toggle_watcher()

    def ensure_container_started(self):
        """Demarre le conteneur Distrobox 'tools' s'il ne tourne pas deja."""
        try:
            r = subprocess.run(["distrobox", "list"], capture_output=True,
                               text=True, timeout=20)
        except Exception as e:
            self.add_log(f"Verification du conteneur impossible : {e}")
            return
        for line in r.stdout.splitlines():
            parts = [p.strip() for p in line.split("|")]
            if len(parts) >= 3 and parts[1] == "tools":
                if parts[2].startswith("Up"):
                    self.add_log("Conteneur « tools » déjà démarré.")
                    return
                break
        else:
            self.add_log("Conteneur « tools » introuvable (distrobox list).")
            return
        self.add_log("Démarrage du conteneur « tools »…")
        try:
            subprocess.run(["distrobox", "enter", "tools", "--", "true"],
                           capture_output=True, timeout=180)
            self.add_log("Conteneur « tools » démarré.")
        except Exception as e:
            self.add_log(f"Demarrage du conteneur impossible : {e}")

    def really_quit(self):
        """Fermeture complete depuis le menu de la zone de notification :
        arrete a la fois la surveillance et le conteneur."""
        if self.current_in_progress() is not None:
            self.show_window()
            ans = QMessageBox.question(
                self, "Quitter complètement ?",
                "Un téléchargement est en cours.\n\n"
                "Quitter complètement va arrêter la surveillance, le téléchargement "
                "et le conteneur « tools ».\n\nContinuer ?",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if ans != QMessageBox.Yes:
                return
        self._really_quitting = True
        # Degeler puis arreter surveillance et telechargements
        for pid in find_download_pids():
            try:
                os.kill(pid, signal.SIGCONT)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            self.stop_watcher()
        except Exception:
            pass
        if self.manual_proc and self.manual_proc.poll() is None:
            try:
                self.manual_proc.terminate()
            except Exception:
                pass
        for pid in find_download_pids():
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        self.paused = False
        # Arreter le conteneur
        QApplication.setOverrideCursor(Qt.WaitCursor)
        try:
            subprocess.run(["distrobox", "stop", "--yes", "tools"],
                           capture_output=True, timeout=90)
        except Exception:
            pass
        QApplication.restoreOverrideCursor()
        if self._tray is not None:
            self._tray.hide()
        for _th in (getattr(self, "_poll_thread", None), getattr(self, "_test_thread", None)):
            if _th is not None and _th.isRunning():
                _th.wait(3000)
        QApplication.quit()

    # ------------------------------------------------ avatar / miniature
    def _initials(self, text):
        words = [w for w in re.split(r"\s+", str(text or "")) if w]
        letters = "".join(w[0] for w in words[:2])
        return letters.upper() or "?"

    def fetch_avatar(self, entry):
        key = entry.get("id", "")
        if not key or self._avatar_for == key:
            return
        self._avatar_for = key
        self.avatar_label.setText(self._initials(entry.get("label", key)))
        self.avatar_label.setPixmap(QPixmap())
        page_url = gui_channel_url(key)
        if page_url.endswith("/live"):
            page_url = page_url[: -len("/live")]
        req = QNetworkRequest(QUrl(page_url))
        reply = self._net.get(req)
        reply.finished.connect(lambda r=reply, k=key: self._on_avatar_page(r, k))

    def _on_avatar_page(self, reply, key):
        try:
            data = bytes(reply.readAll()).decode("utf-8", "ignore")
            reply.deleteLater()
        except Exception:
            return
        m = re.search(r"https://yt3\.googleusercontent\.com/[A-Za-z0-9_=\-]+", data)
        if not m:
            return
        base = m.group(0)
        sized = re.search(r"https://yt3\.googleusercontent\.com/[A-Za-z0-9_=\-]*=s160[A-Za-z0-9_\-]*", data)
        url = sized.group(0) if sized else base
        if key != self._avatar_for:
            return
        self._avatar_url = url
        req = QNetworkRequest(QUrl(url))
        img_reply = self._net.get(req)
        img_reply.finished.connect(lambda r=img_reply: self._on_avatar_image(r))

    def _on_avatar_image(self, reply):
        try:
            data = bytes(reply.readAll())
            reply.deleteLater()
        except Exception:
            return
        pix = QPixmap()
        if pix.loadFromData(data):
            self.avatar_label.setPixmap(circular_pixmap(pix, 40))
            self.avatar_label.setText("")

    def fetch_thumb(self, video_id):
        if not video_id or self._thumb_id == video_id:
            return
        self._thumb_id = video_id
        self.thumb_label.setVisible(True)
        self.thumb_label.setText("Chargement miniature…")
        self.thumb_label.setPixmap(QPixmap())
        url = f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg"
        self._thumb_url = url
        req = QNetworkRequest(QUrl(url))
        reply = self._net.get(req)
        reply.finished.connect(lambda r=reply, v=video_id: self._on_thumb(r, v, False))

    def _on_thumb(self, reply, video_id, is_fallback):
        try:
            data = bytes(reply.readAll())
            reply.deleteLater()
        except Exception:
            data = b""
        pix = QPixmap()
        ok = bool(data) and pix.loadFromData(data)
        if not ok and not is_fallback:
            url = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
            self._thumb_url = url
            req = QNetworkRequest(QUrl(url))
            reply2 = self._net.get(req)
            reply2.finished.connect(lambda r=reply2, v=video_id: self._on_thumb(r, v, True))
            return
        if ok and video_id == self._thumb_id:
            self.thumb_label.setPixmap(rounded_pixmap(pix, 112, 54, 10))
            self.thumb_label.setText("")

    def test_channel(self):
        if self._test_thread and self._test_thread.isRunning():
            return
        entry = None
        selected = self.channels_list.selectedItems() if hasattr(self, "channels_list") else []
        if selected:
            sel_id = selected[0].data(Qt.UserRole)
            entry = next((c for c in self.channels if c["id"] == sel_id), None)
        if entry is None:
            entry = self.channels[0] if self.channels else None
        if entry is None:
            self.add_log("Aucune chaîne à tester.")
            return
        self.test_btn.setEnabled(False)
        self.add_log(f"Test de la chaîne {entry.get('label', entry['id'])}…")
        self._test_thread = LiveTestThread(gui_channel_url(entry["id"]))
        self._test_thread.result.connect(self._on_test_result)
        self._test_thread.start()

    def _on_test_result(self, message, release):
        if hasattr(self, "test_btn"):
            self.test_btn.setEnabled(True)
        self.add_log(message)
        if release:
            self._live_start_ts = release
        if message.startswith("EN LIVE"):
            self.notify_gui("Chaîne en live", message)

    def cancel_manual(self):
        if not self.manual_proc or self.manual_proc.poll() is not None:
            return
        self.add_log("Annulation du téléchargement manuel…")
        # Degeler puis arreter uniquement le yt-dlp de ce telechargement
        pids = find_download_pids(
            f"manuel_live_{self._manual_id}" if self._manual_id else "manuel_live_")
        for pid in pids:
            try:
                os.kill(pid, signal.SIGCONT)
            except (ProcessLookupError, PermissionError):
                pass
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
            except (ProcessLookupError, PermissionError):
                pass
        try:
            self.manual_proc.terminate()
        except Exception:
            pass

    def keyPressEvent(self, event):
        focus = self.focusWidget()
        if isinstance(focus, (QLineEdit, QComboBox)):
            return super().keyPressEvent(event)
        key = event.key()
        mods = event.modifiers()
        if key == Qt.Key_Space and mods == Qt.NoModifier:
            self.toggle_watcher()
            event.accept()
            return
        if key == Qt.Key_P and mods == Qt.NoModifier:
            self.toggle_pause()
            event.accept()
            return
        if key == Qt.Key_O and mods == Qt.ControlModifier:
            self.open_folder()
            event.accept()
            return
        super().keyPressEvent(event)

    def on_live_notify_changed(self, state):
        self.live_notify = bool(state)
        self.save_format_settings()
        self.add_log("Notification de passage en live : "
                     + ("activée" if self.live_notify else "désactivée"))

    def on_auto_watch_changed(self, state):
        self.auto_watch = bool(state)
        self.save_format_settings()
        self.add_log("Surveillance automatique au lancement : "
                     + ("activée" if self.auto_watch else "désactivée"))

    def on_check_interval_changed(self, text):
        if text not in CHECK_LABELS:
            return
        value = CHECK_VALUES[CHECK_LABELS.index(text)]
        if value == self.check_interval:
            return
        self.check_interval = value
        self.save_format_settings()
        if hasattr(self, "_poll_timer"):
            self._poll_timer.setInterval(value * 1000)
        self.add_log(f"Vérification des chaînes : toutes les {text}")

    def poll_channels(self):
        if self._poll_thread and self._poll_thread.isRunning():
            return
        if not self.channels:
            return
        channels = [(c["id"], c.get("label", c["id"]), gui_channel_url(c["id"]))
                    for c in self.channels]
        self._poll_thread = LivePollThread(channels)
        self._poll_thread.result.connect(self._on_poll_result)
        self._poll_thread.start()

    def _on_poll_result(self, states):
        for st in states:
            key = st.get("key") or st.get("label")
            if st.get("is_live") and st.get("id"):
                if st["release_ts"]:
                    self._live_start_ts = st["release_ts"]
                if self._notified_ids.get(key) == st["id"]:
                    continue
                self._notified_ids[key] = st["id"]
                if not self.live_notify:
                    continue
                if watcher_alive():
                    self.add_log("Live détecté : la surveillance est déjà en cours.")
                    continue
                msg = (f"{st.get('channel') or st.get('label')} est en live ! "
                       "Clique sur REC pour enregistrer.")
                self.add_log(f"Notification envoyée : {msg}")
                self.notify_gui("Live démarré — clique sur REC", msg)
            else:
                self._notified_ids.pop(key, None)

    def tail_watcher_log(self):
        try:
            size = WATCHER_LOG.stat().st_size
        except OSError:
            return
        if size < self._watch_offset:
            self._watch_offset = 0
            self._watch_buffer = ""
        if size == self._watch_offset:
            return
        try:
            with open(WATCHER_LOG, "rb") as f:
                f.seek(self._watch_offset)
                data = f.read()
                self._watch_offset = f.tell()
        except OSError:
            return
        self._watch_buffer += data.decode("utf-8", "ignore")
        parts = re.split(r"[\r\n]+", self._watch_buffer)
        self._watch_buffer = parts.pop()
        for line in parts:
            line = line.strip()
            m = re.search(r"\(frag (\d+)/(\d+)\)", line)
            if m:
                self._frag_done, self._frag_total = int(m.group(1)), int(m.group(2))
                continue  # lignes de progression : suivi seulement, pas d'affichage
            if "SUIVI id=" in line:
                dm = re.search(r"debut=(\d+)", line)
                if dm:
                    self._live_start_ts = int(dm.group(1))
                im = re.search(r"id=(\S+)", line)
                if im:
                    self._suivi_id = im.group(1)
                continue
            if not line or ("[download]" in line and "Destination" not in line):
                continue
            # dumps d'erreurs Python parasites (variables d'env. de l'agent)
            if line.startswith(("Could not find platform", "Python path configuration:",
                                "Fatal Python error", "Python runtime state:",
                                "ModuleNotFoundError:", "Current thread", "<no Python frame>",
                                "'", "]")) or re.match(
                    r"(sys\.|PYTHONHOME|PYTHONPATH|program name|isolated =|environment =|"
                    r"user site|safe_path|import site|is in build tree|stdlib dir)", line):
                continue
            self.add_log(line)

    # -------------------------------------------------------------- actions
    def current_in_progress(self):
        if not DOWNLOAD_DIR.exists():
            return None
        cands = []
        for p in DOWNLOAD_DIR.glob("*"):
            if not p.is_file() or not is_our_file(p.name) or p.name.endswith(".ytdl"):
                continue
            if re.search(r"\.f\d+\.mp4$", p.name) or p.name.endswith(".part") \
                    or p.suffix == ".m4a" \
                    or (p.suffix in (".mp3", ".mp4") and Path(str(p) + ".ytdl").exists()):
                cands.append(p)
        if not cands:
            return None
        return sorted(cands, key=lambda p: p.stat().st_mtime, reverse=True)[0]

    def confirm_stop_if_downloading(self):
        """Demande confirmation si on arrete alors qu'un live est en cours."""
        downloading = self.current_in_progress()
        if downloading is None:
            return True
        dur = self.probe_duration(downloading)
        approx = ""
        if dur is None and downloading.suffix == ".m4a":
            dur = downloading.stat().st_size * 8 / 140000
            approx = "~"
        dur_text = fmt_duration(dur) if dur else "?"
        live_part = ""
        if self._live_start_ts:
            live_part = f" sur {fmt_duration(time.time() - self._live_start_ts)} en live"
        msg = (f"Un live est toujours en cours.\n\n"
               f"Arrêter maintenant produira un fichier partiel de {approx}{dur_text}{live_part}.\n\n"
               "Pour reprendre plus tard sans repartir de zéro, utilise plutôt le bouton Pause.\n\n"
               "Arrêter quand même ?")
        ans = QMessageBox.question(self, "Arrêter pendant le live ?", msg,
                                   QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        return ans == QMessageBox.Yes

    def toggle_watcher(self):
        if (self.watcher_proc and self.watcher_proc.poll() is None) or watcher_alive():
            if not self.confirm_stop_if_downloading():
                self.add_log("Arrêt annulé : le téléchargement continue.")
                return
            self.stop_watcher()
        else:
            self.start_watcher()

    def start_watcher(self):
        if watcher_alive():
            self.add_log("Surveillance déjà en cours.")
            return
        BASE.mkdir(parents=True, exist_ok=True)
        DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        self._watcher_log_fh = open(WATCHER_LOG, "ab", buffering=0)
        cmd = ["distrobox", "enter", "tools", "--", "/usr/bin/python3", WATCHER]
        self.watcher_proc = subprocess.Popen(
            cmd, cwd=BASE, stdout=self._watcher_log_fh,
            stderr=subprocess.STDOUT, start_new_session=True, env=clean_env())
        self.add_log("Surveillance démarrée dans le conteneur « tools ».")

    def stop_watcher(self):
        if self.paused:  # de-geler d'abord, sinon le SIGTERM ne serait pas traite
            for pid in find_download_pids():
                try:
                    os.kill(pid, signal.SIGCONT)
                except (ProcessLookupError, PermissionError):
                    pass
            self.paused = False
        pids = find_watcher_pids()
        manual_running = bool(self.manual_proc and self.manual_proc.poll() is None)
        if pids and not manual_running:
            pids += find_download_pids()
        killed = 0
        for pid in pids:
            try:
                os.kill(pid, signal.SIGTERM)
                killed += 1
            except (ProcessLookupError, PermissionError):
                pass
        if self.watcher_proc and self.watcher_proc.poll() is None:
            try:
                self.watcher_proc.terminate()
            except Exception:
                pass
        self.watcher_proc = None
        if self._watcher_log_fh:
            try:
                self._watcher_log_fh.close()
            except Exception:
                pass
            self._watcher_log_fh = None
        self.add_log(f"Surveillance arrêtée ({killed} processus concernés).")

    def start_manual(self):
        url = self.url_entry.text().strip()
        if not url:
            QMessageBox.warning(self, "Lien manquant",
                                "Colle d'abord le lien du live YouTube.")
            return
        m = re.search(r"[?&]v=([\w-]{6,})", url) or re.search(r"youtu\.be/([\w-]{6,})", url)
        video_id = m.group(1) if m else "manuel"
        final_ext = "mp4" if self.fmt == "mp4" else "mp3"
        if DOWNLOAD_DIR.exists() and (
                list(DOWNLOAD_DIR.glob(f"*_live_{video_id}.{final_ext}"))
                or list(DOWNLOAD_DIR.glob(f"live_{video_id}.{final_ext}"))
                or list(DOWNLOAD_DIR.glob(f"*_live_{video_id}.m4a"))
                or list(DOWNLOAD_DIR.glob(f"live_{video_id}.m4a"))):
            self.add_log(f"{video_id} est déjà téléchargé ou en cours.")
            return
        stem = f"{time.strftime('%Y-%m-%d_%H-%M')}_manuel_live_{video_id}"
        self._manual_id = video_id
        if self.manual_proc and self.manual_proc.poll() is None:
            self.add_log("Un téléchargement manuel est déjà en cours.")
            return
        if self.fmt == "mp4":
            fmt_string = (f"bv*[height<={self.max_height}]+ba"
                          f"/bv*[height<={self.max_height}]"
                          f"/b[height<={self.max_height}]/best[height<={self.max_height}]")
            cmd = ["distrobox", "enter", "tools", "--", "/usr/bin/yt-dlp", "--ignore-config",
                   "--live-from-start",
                   "-f", fmt_string, "--merge-output-format", "mp4",
                   "--no-part", "--restrict-filenames",
                   "-o", f"{stem}.%(ext)s", "--", url]
        else:
            cmd = ["distrobox", "enter", "tools", "--", "/usr/bin/yt-dlp", "--ignore-config",
                   "--live-from-start", "-x",
                   "--audio-format", "mp3", "--audio-quality", self.bitrate,
                   "-f", "234/bestaudio/best", "--no-part", "--restrict-filenames",
                   "-o", f"{stem}.%(ext)s", "--", url]
        DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
        self.manual_proc = subprocess.Popen(
            cmd, cwd=DOWNLOAD_DIR, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
            bufsize=0, env=clean_env())
        self._manual_reader = ProcReader(self.manual_proc, "manuel")
        self._manual_reader.line_ready.connect(self.add_log)
        self._manual_reader.frag_ready.connect(
            lambda d, t: setattr(self, "_frag_done", d) or setattr(self, "_frag_total", t))
        self._manual_reader.done.connect(
            lambda rc, vid=video_id: self.on_manual_done(vid, rc))
        self._manual_reader.start()
        self.add_log(f"Téléchargement lancé pour {video_id} …")

    def open_folder(self):
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(DOWNLOAD_DIR)))

    # ---------------------------------------------------------------- statut
    def set_pill(self, text, bg, fg="#FFFFFF"):
        self.pill.setText(text)
        self.pill.setStyleSheet(
            f"background:{bg}; color:{fg}; border-radius:17px;"
            "font-size:12px; font-weight:800; letter-spacing:1px;")

    def refresh(self):
        self.tail_watcher_log()
        alive = bool((self.watcher_proc and self.watcher_proc.poll() is None)
                     or watcher_alive())
        manual_running = bool(self.manual_proc and self.manual_proc.poll() is None)

        in_progress, finished = [], []
        if DOWNLOAD_DIR.exists():
            for p in DOWNLOAD_DIR.glob("*"):
                if not p.is_file() or not is_our_file(p.name):
                    continue
                if p.name.endswith(".ytdl"):
                    continue
                if re.search(r"\.f\d+\.mp4$", p.name) or p.name.endswith(".part"):
                    in_progress.append(p)
                elif p.suffix == ".m4a":
                    in_progress.append(p)
                elif p.suffix in (".mp3", ".mp4"):
                    if Path(str(p) + ".ytdl").exists():
                        in_progress.append(p)
                    else:
                        finished.append(p)
            in_progress.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            finished.sort(key=lambda p: p.stat().st_mtime, reverse=True)

        downloading = in_progress[0] if in_progress else None
        if downloading is None:
            self.paused = False
            self.progress.setVisible(False)
        elif downloading.name != self._tracking_name:
            self._tracking_name = downloading.name
            # ne pas raz les compteurs de fragments : ils viennent d'etre
            # relus depuis le journal pour ce fichier
            self._probe_duration = None
            self._last_probe = 0.0
            self._speed = None
            self._speed_size = None
            self._speed_time = None

        if downloading is not None:
            size = downloading.stat().st_size / 1e6
            # duree deja telechargee (ffprobe, toutes les 2 s)
            if time.monotonic() - self._last_probe >= 2:
                probed = self.probe_duration(downloading)
                if probed:
                    self._probe_duration = probed
                self._last_probe = time.monotonic()
            downloaded_dur = self._probe_duration
            estimated = False
            if downloaded_dur is None and downloading.suffix == ".m4a":
                # secours : debit audio source ~140 kbit/s pour ce type de live
                downloaded_dur = downloading.stat().st_size * 8 / 140000
                estimated = True
            elapsed = None
            percent = None
            if self._frag_total > 0 and downloaded_dur and self._frag_done > 0:
                seg = downloaded_dur / self._frag_done
                if not (0 < seg < 20):
                    seg = 5.0
                elapsed = self._frag_total * seg
                percent = self._frag_done / self._frag_total * 100
            if self._live_start_ts:
                exact = time.time() - self._live_start_ts
                if exact > 0:
                    elapsed = exact
                    if percent is None and downloaded_dur:
                        percent = min(100.0, downloaded_dur / exact * 100)
            if elapsed is None and downloaded_dur:
                elapsed = downloaded_dur
            # miniature du live en cours
            vid_match = re.search(r"_live_([\w-]{6,})", downloading.name)
            if vid_match:
                self.fetch_thumb(vid_match.group(1))
            elif self._suivi_id:
                self.fetch_thumb(self._suivi_id)
            # vitesse + estimation de rattrapage
            now_mono = time.monotonic()
            size_bytes = downloading.stat().st_size
            if self._speed_time and now_mono > self._speed_time:
                inst = (size_bytes - self._speed_size) / (now_mono - self._speed_time)
                if inst > 0:
                    self._speed = inst if self._speed is None else 0.7 * self._speed + 0.3 * inst
            self._speed_size = size_bytes
            self._speed_time = now_mono
            eta_text = ""
            if elapsed and downloaded_dur and self._speed and downloaded_dur > 0:
                lag = elapsed - downloaded_dur
                gen_rate = size_bytes / downloaded_dur
                if lag <= 20:
                    eta_text = " · à jour avec le direct"
                elif gen_rate > 0 and self._speed / gen_rate > 1.05:
                    eta = lag / (self._speed / gen_rate - 1)
                    eta_text = f" · rattrape le direct dans ~{fmt_duration(eta)}"
            self.headline.setText("Live en pause" if self.paused else "Live en téléchargement")
            self.status_text.setText(
                f"Ton {self.format_label()} sera prêt dès la fin du live "
                "— même si la VOD est supprimée ensuite.")
            suivi = f"{downloading.name} · {size:.1f} Mo"
            if downloaded_dur:
                suivi += f" · {'~' if estimated else ''}{fmt_duration(downloaded_dur)} téléchargées"
            if elapsed:
                suivi += f" / {fmt_duration(elapsed)} en live"
            if percent is not None:
                suivi += f" ({percent:.0f} %)"
            if self._speed:
                suivi += f" · {self._speed / 1e6:.2f} Mo/s{eta_text}"
            self.file_label.setText(suivi)
            self.progress.setVisible(True)
            self.progress.setValue(int(percent) if percent is not None else 0)
            self.set_pill("PAUSE" if self.paused else "EN DIRECT",
                          "#8A6D00" if self.paused else "#D92B2B")
            self.wave.set_state(True, True)
            rec_state = "stop"
        elif alive:
            self.headline.setText("En surveillance")
            self.status_text.setText(
                f"La chaîne est vérifiée toutes les {CHECK_LABELS[CHECK_VALUES.index(self.check_interval)]} : "
                f"le prochain live sera téléchargé en {self.format_label()} dès sa détection.")
            self.file_label.setText("")
            self.set_pill("SURVEILLANCE", "#1E9E57")
            self.wave.set_state(True, False)
            rec_state = "stop"
        else:
            self.headline.setText("Surveillance arrêtée")
            self.status_text.setText(
                "Appuie sur REC : dès que la chaîne passe en live, "
                f"le {self.format_label()} est téléchargé automatiquement.")
            self.file_label.setText("")
            self.set_pill("ARRÊTÉ", "#5F768C" if self.theme_name == "dark" else "#8CA0B5")
            self.wave.set_state(False, False)
            rec_state = "rec"

        if rec_state != self._rec_state:
            self._rec_state = rec_state
            # texte blanc garanti aussi sous le style natif KDE/Breeze
            pal = self.rec_btn.palette()
            pal.setColor(QPalette.ButtonText, QColor("#FFFFFF"))
            pal.setColor(QPalette.Text, QColor("#FFFFFF"))
            self.rec_btn.setPalette(pal)
            if rec_state == "stop":
                self.rec_btn.setStyleSheet(STOP_STYLE)
                self.rec_btn.setText("STOP")
            else:
                self.rec_btn.setStyleSheet(REC_STYLE)
                self.rec_btn.setText("REC")

        # historique enrichi (recharge seulement si la liste change)
        sig = tuple((p.name, p.stat().st_size) for p in finished)
        if sig != self._history_sig:
            self._history_sig = sig
            self.history_list.clear()
            durations = {}
            try:
                for hline in HISTORY_FILE.read_text().splitlines():
                    try:
                        rec = json.loads(hline)
                        if rec.get("filename") and rec.get("duration"):
                            durations[rec["filename"]] = rec["duration"]
                    except Exception:
                        continue
            except Exception:
                pass
            if not finished:
                empty = QListWidgetItem(
                    "Aucun téléchargement terminé pour le moment.\n"
                    "Lance la surveillance (REC) ou colle un lien dans l'onglet "
                    "Surveillance : les fichiers terminés apparaîtront ici.")
                empty.setFlags(Qt.NoItemFlags)
                self.history_list.addItem(empty)
            import datetime
            for p in finished:
                when = datetime.datetime.fromtimestamp(p.stat().st_mtime).strftime("%d/%m %H:%M")
                dur = fmt_duration(durations[p.name]) if durations.get(p.name) else "durée ?"
                kind = p.suffix.lstrip(".").upper()
                row_w = QWidget()
                row_l = QHBoxLayout(row_w)
                row_l.setContentsMargins(2, 2, 2, 2)
                row_l.setSpacing(6)
                info = QLabel(f"{kind} · {dur} · {p.stat().st_size/1e6:.1f} Mo · {when}\n{p.name}")
                info.setObjectName("body")
                info.setWordWrap(True)
                info.setToolTip(str(p))
                row_l.addWidget(info, 1)
                small_style = "padding:4px 8px;font-size:11px;border-radius:7px;"
                for text, handler in (("Ouvrir", self.open_file_folder),
                                      ("Lire", self.play_file),
                                      ("Supprimer", self.delete_history_file)):
                    btn = QPushButton(text)
                    btn.setObjectName("ghostBtn")
                    btn.setStyleSheet(small_style)
                    btn.clicked.connect(lambda _checked=False, h=handler, path=p: h(path))
                    row_l.addWidget(btn)
                item = QListWidgetItem()
                item.setData(Qt.UserRole, str(p))
                item.setToolTip(str(p))
                item.setSizeHint(row_w.sizeHint())
                self.history_list.addItem(item)
                self.history_list.setItemWidget(item, row_w)
        self.count_label.setText(
            f"{len(finished)} fichier(s) terminé(s). Double-clic = lire."
            if finished else "Rien à afficher pour le moment — voir ci-dessus.")

        self.pause_btn.setVisible(downloading is not None)
        self.pause_btn.setText("Reprendre" if self.paused else "Pause")

        if self._tray is not None:
            self._act_status.setText(
                f"Surveillance : {'en cours' if alive else 'arrêtée'}")
            self._act_toggle.setText(
                "Arrêter la surveillance" if alive else "Démarrer la surveillance")
            self._act_pause.setEnabled(downloading is not None)
            self._act_pause.setText("Reprendre" if self.paused else "Pause / Reprendre")
            self._tray.setToolTip(f"LiveCap — {self.pill.text()}")

        self.manual_btn.setEnabled(not manual_running)
        self.manual_progress.setVisible(manual_running)
        self.cancel_manual_btn.setVisible(manual_running)
        if manual_running:
            self.manual_btn.setText("Téléchargement en cours…")
            if self._frag_total > 0:
                self.manual_progress.setRange(0, 100)
                pct = int(self._frag_done / self._frag_total * 100)
                self.manual_progress.setValue(pct)
                self.manual_status.setText(f"Téléchargement manuel en cours… {pct} %")
            else:
                self.manual_progress.setRange(0, 0)
                self.manual_status.setText("Téléchargement manuel en cours…")
        else:
            self.manual_btn.setText(f"Télécharger en {self.format_label()}")
            self.manual_status.setText("")

    def closeEvent(self, event):
        # La croix reduit dans la zone de notification (sauf fermeture complete
        # demandee depuis le menu de l'icone, flag _really_quitting).
        if self._tray is not None and not self._really_quitting:
            self.hide()
            event.ignore()
            if not self._tray_hint_shown:
                self._tray_hint_shown = True
                self._tray.showMessage(
                    "LiveCap",
                    "L'app continue dans la zone de notification. "
                    "Clic droit sur l'icône → « Quitter complètement » pour fermer "
                    "et arrêter le conteneur.",
                    QSystemTrayIcon.Information, 4000)
            return
        if self.manual_proc and self.manual_proc.poll() is None:
            ans = QMessageBox.question(
                self, "Téléchargement en cours",
                "Un téléchargement manuel est en cours. L'arrêter en fermant ?")
            if ans == QMessageBox.Yes:
                for pid in find_download_pids():
                    try:
                        os.kill(pid, signal.SIGTERM)
                    except (ProcessLookupError, PermissionError):
                        pass
                try:
                    self.manual_proc.terminate()
                except Exception:
                    pass
        # La surveillance continue après la fermeture (volontaire) :
        # seul le bouton STOP l'arrête.
        event.accept()


def main():
    screenshot = None
    args = []
    for a in sys.argv[1:]:
        if a.startswith("--screenshot="):
            screenshot = a.split("=", 1)[1]
        else:
            args.append(a)

    app = QApplication(args)
    app.setApplicationName("LiveCap")
    app.setOrganizationName("LiveCap")
    try:
        app.setDesktopFileName("livecap")
    except Exception:
        pass
    app.setFont(QFont("Noto Sans", 11))

    win = MainWindow()
    win.show()

    if screenshot:
        def grab():
            win.grab().save(screenshot)
            app.quit()
        QTimer.singleShot(1600, grab)

    sys.exit(app.exec())


if __name__ == "__main__":
    main()
