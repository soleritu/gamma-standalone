"""GAMMA Standalone: the app. Double-click to open (or run GammaStandalone.exe).

With command-line arguments it behaves like gamma.py (e.g. GammaStandalone.pyw update --apply).
"""
import sys

if sys.version_info < (3, 8):  # say it in a window: pythonw has no console to print to
    try:
        import ctypes
        ctypes.windll.user32.MessageBoxW(None, "GAMMA Standalone needs Python 3.8 or newer (this is %s).\n\n"
                                         "Install a newer Python from python.org, or use GammaStandalone.exe."
                                         % sys.version.split()[0], "GAMMA Standalone", 0x10)
    finally:
        sys.exit(1)

import contextlib
import datetime
import json
import os
import platform
import queue
import re
import shutil
import subprocess
import tempfile
import threading
import time
import traceback
import webbrowser
import zipfile

HERE = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

import gamma  # noqa: E402
from tools import common  # noqa: E402
from tools import update  # noqa: E402
from tools.common import MIN_GIT, Fail, find_git, git, inside, prepare_git_env, sevenzip  # noqa: E402
from tools.common import git_version as git_version_tuple  # noqa: E402

APP = "GAMMA Standalone"
APP_VERSION = "1.0.1"
DATA = os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"), "GammaStandalone")
SETTINGS = os.path.join(DATA, "settings.json")
LOG_DIR = os.path.join(DATA, "logs")
REPO_URL = "https://github.com/soleritu/gamma-standalone"
ISSUES_URL = REPO_URL + "/issues"
GIT_URL = "https://git-scm.com/download/win"
SEVENZIP_URL = "https://www.7-zip.org"
GAMMA_GIT = "https://github.com/%s" % update.GH

DISCLAIMER_VERSION = 1
DISCLAIMER = (
    "GAMMA Standalone is an unofficial, community-made tool. It is not made, endorsed or supported by "
    "the G.A.M.M.A. team, the Anomaly team, GSC Game World or ModDB. Don't ask them for help with a "
    "standalone. Report problems to this tool instead.\n\n"
    "\u2022  Use it at your own risk. It is provided \"as is\", without warranty of any kind (MIT license). "
    "Keep your own backup of your saves and of anything else you care about.\n"
    "\u2022  It only changes the standalone folder you choose. It reads your MO2 install but never changes it.\n"
    "\u2022  It includes no game or mod files. It copies files from your own GAMMA install and reads GAMMA's "
    "public GitHub repository.\n"
    "\u2022  Every mod belongs to its author and has its own license; some allow personal use only. "
    "Your standalone is for your own use: don't upload or share the folder.\n"
    "\u2022  ModDB mods come straight from ModDB's own servers, the way GAMMA's launcher gets them, "
    "for your own install. ModDB's terms apply.")

# colours
BG, CARD, INK, MUTED, LINE = "#f4f5f7", "#ffffff", "#1d2330", "#667085", "#e3e6eb"
ACCENT, ACCENT_DARK, GOOD, WARN, BAD = "#c8551b", "#a8440f", "#1f8a4c", "#b7791f", "#c0392b"


# ====================================================================== app log

class AppLog:
    """Everything the app does, one file per day in %APPDATA%\\GammaStandalone\\logs (14 days kept)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.path = None
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            self.path = os.path.join(LOG_DIR, "app-%s.log" % datetime.date.today().isoformat())
            old = sorted(f for f in os.listdir(LOG_DIR) if f.startswith("app-") and f.endswith(".log"))
            for f in old[:-14]:
                os.remove(os.path.join(LOG_DIR, f))
        except OSError:
            pass

    def write(self, text):
        if not self.path:
            return
        stamp = time.strftime("%H:%M:%S")
        with self.lock:
            try:
                with open(self.path, "a", encoding="utf-8") as f:
                    for line in (text.rstrip("\n") or "").splitlines() or [""]:
                        f.write("%s  %s\n" % (stamp, line))
            except OSError:
                pass

    def tail(self, n=150):
        try:
            with open(self.path, encoding="utf-8", errors="replace") as f:
                return "".join(f.readlines()[-n:])
        except (OSError, TypeError):
            return "(no app log)"


LOG = AppLog()


def redact(text):
    """Hide the Windows user name in text that may be shared."""
    home = os.path.expanduser("~")
    if len(home) > 3:
        text = re.sub(re.escape(home), "%USERPROFILE%", text, flags=re.I)
    user = os.environ.get("USERNAME", "")
    if len(user) > 2:
        text = re.sub(r"(?<![A-Za-z0-9])%s(?![A-Za-z0-9])" % re.escape(user), "<user>", text, flags=re.I)
    return text


# ====================================================================== settings

def load_settings():
    """(settings, note). A damaged file is put aside and the app starts fresh."""
    try:
        with open(SETTINGS, encoding="utf-8") as f:
            d = json.load(f)
        if not isinstance(d, dict):
            raise ValueError("not an object")
        return d, None
    except FileNotFoundError:
        return {}, None
    except (OSError, ValueError) as ex:
        LOG.write("settings damaged: %s" % ex)
        try:
            os.replace(SETTINGS, SETTINGS + ".bad")
        except OSError:
            pass
        return {}, ("The app's own settings file was damaged, so it starts fresh. Your game folder is not "
                    "affected; just choose it again. (The old file is settings.json.bad.)")


def save_settings(d):
    try:
        os.makedirs(DATA, exist_ok=True)
        tmp = SETTINGS + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2)
        os.replace(tmp, SETTINGS)
    except OSError as ex:
        LOG.write("could not save settings: %s" % ex)


# ====================================================================== checks

def processes():
    """Lower-case names of running programs (empty set if Windows won't say)."""
    if os.name != "nt":
        return set()
    try:
        out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True, timeout=20,
                             creationflags=0x08000000).stdout
    except (OSError, subprocess.SubprocessError):
        return set()
    return {l.split('","')[0].strip('"').lower() for l in out.splitlines() if l.startswith('"')}


def game_running(procs=None):
    return any(p.startswith("anomalydx") for p in (procs if procs is not None else processes()))


def mo2_running(procs=None):
    return "modorganizer.exe" in (procs if procs is not None else processes())


def is_standalone(path):
    return bool(path) and os.path.isfile(os.path.join(path, "flatten_manifest.tsv"))


def classify_folder(path):
    """What kind of folder the user picked: (kind, folder to use)."""
    if not path or not os.path.isdir(path):
        return "missing", path
    p = path
    for _ in range(5):  # they may have picked gamedata\ or another folder inside the standalone
        if is_standalone(p):
            if not build_finished(p):
                return "unfinished", p
            return ("standalone" if p == path else "inside"), p
        if os.path.isfile(os.path.join(p, ".gamma_flatten_output")):
            return "unfinished", p  # a build that stopped while copying
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    if os.path.isfile(os.path.join(path, "ModOrganizer.ini")) or os.path.isfile(os.path.join(path, "ModOrganizer.exe")):
        return "mo2", path
    if os.path.isfile(os.path.join(path, "AnomalyLauncher.exe")) or os.path.isdir(os.path.join(path, "db")):
        return "anomaly", path
    try:
        if not os.listdir(path):
            return "empty", path
    except OSError:
        pass
    return "other", path


def build_finished(path):
    """A build that got all the way through: git history and updater set up."""
    try:
        with open(os.path.join(path, "_updater", "state.json"), encoding="utf-8") as f:
            ok = bool(json.load(f).get("base"))
    except (OSError, ValueError, AttributeError):
        ok = False
    if not (ok and os.path.isdir(os.path.join(path, ".git"))):
        return False
    try:  # the first commit is the build's last step
        return git(path, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode == 0
    except OSError:
        return True  # git missing: the health check reports that


def find_mo2_up(path):
    """The MO2 folder at or above path (they may have picked mods\\ or profiles\\)."""
    p = path
    for _ in range(4):
        if os.path.isfile(os.path.join(p, "ModOrganizer.ini")):
            return p
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return None


def guess_mo2():
    for d in (r"C:\Games\GAMMA", r"C:\GAMMA", r"D:\GAMMA", r"D:\Games\GAMMA", r"E:\GAMMA", r"E:\Games\GAMMA"):
        if os.path.isfile(os.path.join(d, "ModOrganizer.ini")):
            return d
    return ""


def nearest_existing(path):
    p = os.path.abspath(path)
    while not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent
    return p


def writable(path):
    """Can we create files in path (or the nearest folder above it that exists)?"""
    p = nearest_existing(path)
    if not p:
        return False
    tmp = os.path.join(p, ".gamma-write-test-%d-%d" % (os.getpid(), int(time.time() * 1000)))
    try:  # one try; tempfile.mkstemp retries thousands of times on a protected folder
        fd = os.open(tmp, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
        os.remove(tmp)
        return True
    except OSError:
        return False


def free_gb(path):
    p = nearest_existing(path)
    try:
        return shutil.disk_usage(p).free / 2 ** 30 if p else None
    except OSError:
        return None


def location_problems(path):
    """([blocking problems], [warnings]) about where a game folder lives."""
    errors, warns = [], []
    p = os.path.normcase(os.path.abspath(path))
    seen = set()
    for var in ("ProgramFiles", "ProgramFiles(x86)", "ProgramW6432", "WINDIR"):
        v = os.environ.get(var)
        if v and inside(p, v) and os.path.normcase(v) not in seen:
            seen.add(os.path.normcase(v))
            errors.append("It is inside %s. Windows protects that folder, so the game and the updater can't "
                          "write there reliably. Use a folder like C:\\Games\\GAMMA-Standalone." % v)
    if inside(p, tempfile.gettempdir()):
        errors.append("It is in the temporary folder, which Windows cleans up.")
    if os.path.dirname(p.rstrip("\\/")) == p.rstrip("\\/") or re.fullmatch(r"[a-z]:\\?", p):
        errors.append("It is a whole drive. Pick or type a folder on it instead.")
    od = [os.environ.get(v) for v in ("OneDrive", "OneDriveConsumer", "OneDriveCommercial")]
    if any(v and inside(p, v) for v in od) or "\\onedrive" in p:
        warns.append("It is in OneDrive. OneDrive uploads every changed file (tens of GB) and can lock files "
                     "while the game or an update uses them.")
    if path.startswith("\\\\"):
        warns.append("It is a network folder. Copying and the game will be slow, and file locking can fail. A local "
                     "drive is strongly recommended.")
    try:
        path.encode("ascii")
    except UnicodeEncodeError:
        warns.append("The path has non-English letters. The game engine and some mods can fail with those.")
    if len(path) > 110:
        warns.append("The path is long. Some mods have deep folders; Windows' path limit may be reached. "
                     "A short path like C:\\Games\\GAMMA-Standalone is safer.")
    return errors, warns


def git_version():
    """'git version 2.x' text, or None when Git isn't installed."""
    if not find_git():
        return None
    try:
        r = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=15, creationflags=0x08000000)
        return r.stdout.strip() or None
    except (OSError, subprocess.SubprocessError):
        return None


def open_path(path):
    """Open a file or folder with the system's default program."""
    if os.name == "nt":
        os.startfile(path)
    else:
        subprocess.Popen(["open" if sys.platform == "darwin" else "xdg-open", path])


def seven_zip():
    try:
        return sevenzip()
    except Fail:
        return None


def uncommitted(root):
    """Tracked files changed since the last commit."""
    r = git(root, "status", "--porcelain=v1", "-z", "--untracked-files=no", check=False)
    out, entries = [], r.stdout.split("\0")
    i = 0
    while i < len(entries):
        e = entries[i]
        if len(e) > 3:
            out.append(e[3:])
            if e[0] in "RC":  # a rename lists the old name next: skip it
                i += 1
        i += 1
    return out


# ====================================================================== friendly errors

HINTS = [
    (["update stopped halfway"], "The update stopped partway",
     "Nothing is lost: every file it changed has a backup, and your version info is unchanged. Fix the cause "
     "shown below, then press Install update again. It starts over cleanly.", None),
    (["gib free", "no space left", "winerror 112", "not enough space", "errno 28"], "Not enough disk space",
     "Free up space on that drive, or use a folder on another drive. Then try again.", None),
    (["winerror 32", "being used by another process"], "A file is in use",
     "Another program has a game file open. Close the game, Mod Organizer, text editors and Explorer windows "
     "showing the folder, then try again. Antivirus scans can also lock files for a moment.", None),
    (["dubious ownership", "unsafe repository"], "Git doesn't trust the folder",
     "The game folder belongs to another Windows account (common on USB and exFAT drives). Update Git for Windows, "
     "or move the folder to an NTFS drive. Then try again.", ("Get Git", GIT_URL)),
    (["is too old"], "Git is too old", "Install the current Git for Windows (default options), then restart this app.",
     ("Get Git", GIT_URL)),
    (["winerror 5]", "access is denied", "permission denied", "permissionerror", "read-only"], "Windows refused access",
     "The app can't write to the game folder. Close programs that use it. Don't keep it in Program Files or "
     "OneDrive, and check the folder isn't read-only. If Windows Security's \"Controlled folder access\" is on, "
     "allow this app (or git.exe) there. Then try again.", None),
    (["couldn't reach github", "github.com isn't reachable", "could not resolve host", "unable to access",
      "failed to connect", "timed out"], "No connection to GitHub",
     "The app needs github.com to see GAMMA's changes. Check your internet connection. A VPN, proxy or "
     "firewall can block git.exe. Then try again.", None),
    (["browser check"], "ModDB wants a browser check",
     "From your network ModDB only serves people in a browser. Press Open page next to the mod, download the file, "
     "then press Pick file\u2026 and choose it.", None),
    (["the game is running"], "The game is still running",
     "Close S.T.A.L.K.E.R. Anomaly completely (check the taskbar), then try again.", None),
    (["7-zip not found"], "7-Zip is needed",
     "This mod is packed as .7z or .rar. Install 7-Zip, then pick the file again.", ("Get 7-Zip", SEVENZIP_URL)),
    (["git isn't installed"], "Git is needed",
     "Install Git for Windows with its default options, then restart this app.", ("Get Git", GIT_URL)),
    (["uncommitted changes"], "Files were changed outside the app",
     "Some files in the game folder changed since the last update. Save them as your own changes (the app "
     "offers this), or undo the edits, then install again.", None),
    (["no game log"], "No game log yet",
     "Start the game once (until the main menu), close it, then check again.", None),
    (["7-zip could not unpack", "not a zip file", "bad zip", "badzipfile"], "The download looks damaged",
     "The file is probably incomplete. Download it again from the mod's page, wait until the download is "
     "finished, then pick it again.", None),
    (["archive has no folder", "no gamedata folder", "nothing to install", "unsafe path"],
     "That doesn't look like the right file",
     "The archive doesn't contain what GAMMA expects for this mod. Check you downloaded the right mod, and its "
     "main file (not an add-on or another version), from the page the app opened.", None),
    (["archive not found"], "File not found", "The file was moved or deleted. Pick it again.", None),
    (["doesn't look like a standalone", "standalone folder not found"], "Game folder not found",
     "Choose your standalone folder again with Use another folder\u2026, or make a new one.", None),
    (["no modorganizer.ini", "anomaly folder from modorganizer.ini", "no mods folder", "mod list not found",
      "no enabled mods"], "Mod Organizer setup problem",
     "Pick the GAMMA folder that contains ModOrganizer.exe. Start GAMMA through Mod Organizer once, so its "
     "settings are complete, then try again.", None),
    (["isn't newer than the current base"], "Already on this version",
     "Your standalone already has this GAMMA version or a newer one. Nothing to install.", None),
    (["commit on or before"], "That date is too early",
     "GAMMA has no version on or before that date. Use the day you installed GAMMA, or a later one.", None),
    (["exists and wasn't made by this tool", "already exists"], "That folder is in use",
     "The new game folder must be new or empty. Pick another folder.", None),
    (["files could not be copied"], "Some files couldn't be copied",
     "The list is in the details. Usually a file is locked or the disk is failing. Close other programs, "
     "then build again. The build continues where it can.", None),
    (["state.json", "updater isn't set up", "base commit", "no updater state"], "Updater data is missing or damaged",
     "The file _updater\\state.json in your game folder is missing or broken. Don't delete the folder. Press "
     "Copy diagnostics and report the problem.", ("Report a problem", ISSUES_URL)),
    (["unexpected error", "traceback"], "Unexpected error (a bug)",
     "This is a bug in the app, not something you did. Press Copy diagnostics and report the problem, so it "
     "can be fixed. If it happened during an update, running it again is safe.", ("Report a problem", ISSUES_URL)),
]


def explain(err):
    low = (err or "").lower()
    for keys, title, advice, action in HINTS:
        if any(k in low for k in keys):
            return title, advice, action
    return ("Something went wrong",
            "Read the message below. Press Health check to look for common problems. If it keeps happening, "
            "press Copy diagnostics and report the problem.", ("Report a problem", ISSUES_URL))


# ====================================================================== GUI plumbing

class LineWriter:
    """File-like object: sends printed text to the GUI and whole lines to the app log."""

    def __init__(self, q, out):
        self.q, self.out, self.buf = q, out, ""

    def write(self, s):
        if s:
            self.out.append(s)
            self.q.put(("out", s))
            self.buf += s
            if "\n" in self.buf:
                done, self.buf = self.buf.rsplit("\n", 1)
                LOG.write(done)
        return len(s)

    def flush(self):
        pass

    def close(self):
        if self.buf:
            LOG.write(self.buf)
            self.buf = ""


class App:
    def __init__(self, tk, ttk, fd, mb):
        self.tk, self.ttk, self.fd, self.mb = tk, ttk, fd, mb
        self.settings, self.settings_note = load_settings()
        self.q = queue.Queue()
        self.busy = False
        self.job_title = ""
        self.job_risky = False
        self.job_started = 0
        self.last_check = None   # parsed result of the last update check
        self.last_error = None   # {"when", "action", "error"} for diagnostics
        self.last_health = None  # text of the last health check

        self.root = tk.Tk()
        self.root.title(APP)
        self.root.report_callback_exception = self.on_tk_error
        k = self.root.winfo_fpixels("1i") / 96.0  # screen scale (1.0 at 100 %)
        sw, sh = self.root.winfo_screenwidth(), self.root.winfo_screenheight()
        want_w, want_h = int(880 * k), int(880 * k)
        w, h = min(want_w, sw - 40), min(want_h, sh - 90)  # leave room for the taskbar
        self.compact = h < want_h  # small or zoomed-in screen: tighter spacing
        self.pad, self.gap = (10, 8) if self.compact else (16, 12)
        self.root.geometry("%dx%d+%d+%d" % (w, h, max(0, (sw - w) // 2), max(0, (sh - 90 - h) // 2)))
        self.root.minsize(min(int(700 * k), w), min(int(540 * k), h))
        self.root.configure(bg=BG)
        self.root.protocol("WM_DELETE_WINDOW", self.on_close)
        try:
            self.root.iconbitmap(os.path.join(HERE, "assets", "icon.ico"))
        except Exception:
            pass
        self.style()
        self.build_ui()
        self.root.after(100, self.pump)
        self.root.after(200, self.startup)

    # ------------------------------------------------------------------ look
    def style(self):
        s = self.ttk.Style()
        try:
            s.theme_use("clam")
        except Exception:
            pass
        base = ("Segoe UI", 10)
        s.configure(".", font=base, background=BG, foreground=INK)
        s.configure("Card.TFrame", background=CARD, relief="flat")
        s.configure("Card.TLabel", background=CARD, foreground=INK)
        s.configure("Muted.TLabel", background=CARD, foreground=MUTED, font=("Segoe UI", 9))
        s.configure("Foot.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 9))
        s.configure("Title.TLabel", background=BG, foreground=INK, font=("Segoe UI Semibold", 15 if self.compact else 18))
        s.configure("Sub.TLabel", background=BG, foreground=MUTED, font=("Segoe UI", 10))
        s.configure("H.TLabel", background=CARD, foreground=INK, font=("Segoe UI Semibold", 12))
        s.configure("Bad.TLabel", background=CARD, foreground=BAD, font=("Segoe UI Semibold", 13))
        s.configure("Big.TLabel", background=CARD, foreground=INK, font=("Segoe UI Semibold", 11))
        s.configure("TButton", padding=(14, 8), background="#eef0f3", bordercolor="#cfd4dc", borderwidth=1,
                    lightcolor="#eef0f3", darkcolor="#eef0f3", relief="solid")
        s.map("TButton", background=[("active", "#e2e6ec"), ("disabled", "#f4f5f7")],
              foreground=[("disabled", "#a0a7b3")])
        s.configure("Play.TButton", background=GOOD, foreground="white", bordercolor=GOOD, lightcolor=GOOD,
                    darkcolor=GOOD, font=("Segoe UI Semibold", 10), padding=(20, 9))
        s.map("Play.TButton", background=[("active", "#17703d"), ("disabled", "#9fcfb3")], foreground=[("disabled", "white")])
        s.configure("Accent.TButton", background=ACCENT, foreground="white", bordercolor=ACCENT,
                    lightcolor=ACCENT, darkcolor=ACCENT,
                    font=("Segoe UI Semibold", 10), padding=(16, 9))
        s.map("Accent.TButton", background=[("active", ACCENT_DARK), ("disabled", "#e0b49c")],
              foreground=[("disabled", "white")])
        for name, bg in (("Link.TButton", CARD), ("Foot.TButton", BG)):
            s.configure(name, background=bg, foreground=ACCENT, borderwidth=0, padding=(4, 2),
                        lightcolor=bg, darkcolor=bg, bordercolor=bg)
            s.map(name, background=[("active", bg)], foreground=[("active", ACCENT_DARK), ("disabled", "#c9b3a6")])
        s.configure("Foot.TButton", font=("Segoe UI", 9))
        s.configure("TEntry", padding=6)

    def tip(self, widget, text):
        """Small hover tooltip."""
        state = {"win": None}

        def show(_e):
            if state["win"]:
                return
            w = self.tk.Toplevel(widget)
            w.wm_overrideredirect(True)
            w.wm_geometry("+%d+%d" % (widget.winfo_rootx(), widget.winfo_rooty() + widget.winfo_height() + 4))
            self.tk.Label(w, text=text, justify="left", bg="#2b303a", fg="white", padx=8, pady=5,
                          font=("Segoe UI", 9)).pack()
            state["win"] = w

        def hide(_e):
            if state["win"]:
                state["win"].destroy()
                state["win"] = None

        widget.bind("<Enter>", show)
        widget.bind("<Leave>", hide)
        widget.bind("<ButtonPress>", hide)

    def card(self, parent, **pack):
        f = self.ttk.Frame(parent, style="Card.TFrame", padding=self.pad)
        f.pack(fill="x", pady=(0, self.gap), **pack)
        return f

    # ------------------------------------------------------------------ layout
    def build_ui(self):
        tk, ttk = self.tk, self.ttk
        outer = ttk.Frame(self.root, padding=(20, 16, 20, 8))
        outer.pack(fill="both", expand=True)

        head = ttk.Frame(outer)
        head.pack(fill="x", pady=(0, self.gap))
        ttk.Label(head, text=APP, style="Title.TLabel").pack(anchor="w")
        ttk.Label(head, text="Your G.A.M.M.A. as one plain game folder, kept up to date without losing your changes.",
                  style="Sub.TLabel").pack(anchor="w")

        # footer first, so it stays visible when the window is small
        foot = ttk.Frame(outer)
        foot.pack(side="bottom", fill="x", pady=(8, 0))
        ttk.Label(foot, text="v%s  \u00b7  Unofficial: not made by the GAMMA team" % APP_VERSION,
                  style="Foot.TLabel").pack(side="left")
        self.foot_btns = []
        for text, cmd, tiptext in (
                ("About", self.about, "Version, license and disclaimer."),
                ("Report a problem", lambda: webbrowser.open(ISSUES_URL),
                 "Open the tool's issue page. Paste your diagnostics there."),
                ("App logs", self.open_logs, "Open the folder with this app's own log files."),
                ("Copy diagnostics", self.copy_diagnostics,
                 "Copy a problem report (versions, folder state, recent log) to the clipboard.\n"
                 "Your Windows user name is hidden."),
                ("Health check", self.health_check,
                 "Look for common problems: missing programs, folder location, disk space,\n"
                 "GitHub connection, damaged updater data, unsaved changes.")):
            b = ttk.Button(foot, text=text, style="Foot.TButton", command=cmd)
            b.pack(side="right", padx=(6, 0))
            self.tip(b, tiptext)
            self.foot_btns.append(b)

        # folder + status
        c = self.card(outer)
        row = ttk.Frame(c, style="Card.TFrame")
        row.pack(fill="x")
        ttk.Label(row, text="Game folder", style="H.TLabel").pack(side="left")
        self.folder_btns = []
        for text, cmd, tiptext in (
                ("Use another folder\u2026", self.choose_folder, "Point this app at a different standalone you already have."),
                ("Show in Explorer", self.open_folder, "Open the game folder in Windows Explorer."),
                ("Make a new one\u2026", self.build_wizard,
                 "Turn your MO2 G.A.M.M.A. install into a new standalone folder.\nYour MO2 install is not changed.")):
            b = ttk.Button(row, text=text, command=cmd)
            b.pack(side="right", padx=(6, 0))
            self.tip(b, tiptext)
            self.folder_btns.append(b)
        self.folder_lbl = ttk.Label(c, text="", style="Muted.TLabel")
        self.folder_lbl.pack(anchor="w", pady=(2, 10))
        grid = ttk.Frame(c, style="Card.TFrame")
        grid.pack(fill="x")
        self.status = {}
        for i, (k, label) in enumerate((("version", "GAMMA version"), ("update", "Updates"),
                                        ("moddb", "ModDB mods to install"), ("log", "Last game log"))):
            ttk.Label(grid, text=label, style="Muted.TLabel").grid(row=i, column=0, sticky="w", pady=2)
            v = tk.Label(grid, text="\u2026", bg=CARD, fg=INK, font=("Segoe UI Semibold", 10), anchor="w")
            v.grid(row=i, column=1, sticky="w", padx=(16, 0), pady=2)
            self.status[k] = v
        grid.columnconfigure(1, weight=1)

        # actions
        c = self.card(outer)
        ttk.Label(c, text="What do you want to do?", style="H.TLabel").pack(anchor="w", pady=(0, 10))
        bar = ttk.Frame(c, style="Card.TFrame")
        bar.pack(fill="x")
        self.btn_check = ttk.Button(bar, text="Check for updates", style="Accent.TButton", command=self.check_update)
        self.btn_check.pack(side="left")
        self.tip(self.btn_check, "See what the newest GAMMA would change. Changes nothing.")
        self.btn_apply = ttk.Button(bar, text="Install update", command=self.apply_update, state="disabled")
        self.btn_apply.pack(side="left", padx=8)
        self.tip(self.btn_apply, "Install the update found by Check for updates.\nYour edits are merged in; every file is backed up first.")
        self.btn_log = ttk.Button(bar, text="Check game log", command=self.check_log)
        self.btn_log.pack(side="left")
        self.tip(self.btn_log, "List Lua errors and crashes from the last time you played.")
        self.btn_play = ttk.Button(bar, text="\u25b6  Play", style="Play.TButton", command=self.play)
        self.btn_play.pack(side="right")
        self.summary = tk.Label(c, text="", bg=CARD, fg=MUTED, justify="left", anchor="w",
                                font=("Segoe UI", 10), wraplength=720)
        self.summary.pack(fill="x", pady=(12, 0))
        self.btn_report = ttk.Button(c, text="Open full report", style="Link.TButton", command=self.open_report)

        # ModDB
        self.moddb_card = self.card(outer)
        mh = ttk.Frame(self.moddb_card, style="Card.TFrame")
        mh.pack(fill="x")
        ttk.Label(mh, text="ModDB mods waiting", style="H.TLabel").pack(side="left")
        self.btn_dl_all = ttk.Button(mh, text="Download and install all", style="Accent.TButton",
                                     command=lambda: self.download_moddb(None))
        self.tip(self.btn_dl_all, "Download every waiting mod from ModDB, check it, and install it,\n"
                                  "the way GAMMA's launcher does.")
        ttk.Label(self.moddb_card, style="Muted.TLabel", wraplength=700, justify="left",
                  text="The app downloads these from ModDB, like GAMMA's launcher. If ModDB asks for a browser "
                       "check, use Open page, download the file, then Pick file\u2026").pack(anchor="w", pady=(2, 8))
        self.moddb_list = ttk.Frame(self.moddb_card, style="Card.TFrame")
        self.moddb_list.pack(fill="x")
        self.moddb_card.pack_forget()

        # log
        logf = ttk.Frame(outer)
        logf.pack(fill="both", expand=True)
        self.logf = logf
        top = ttk.Frame(logf)
        top.pack(fill="x")
        ttk.Label(top, text="Details", foreground=MUTED).pack(side="left")
        self.progress = ttk.Progressbar(top, mode="indeterminate", length=160)
        self.busy_lbl = ttk.Label(top, text="Working\u2026", foreground=MUTED)
        self.log = tk.Text(logf, height=8, bg="#11151c", fg="#d7dce4", insertbackground="#d7dce4",
                           font=("Consolas", 9), relief="flat", padx=10, pady=8, wrap="word")
        self.log.pack(fill="both", expand=True, pady=(4, 0))
        self.log.tag_configure("err", foreground="#ff8a7a")
        self.log.tag_configure("ok", foreground="#7ee2a8")
        self.log.tag_configure("warn", foreground="#f2c46d")
        self.log.bind("<Key>", lambda e: None if (e.state & 4 and e.keysym.lower() in ("c", "a")) else "break")

    # ------------------------------------------------------------------ helpers
    @property
    def folder(self):
        return self.settings.get("standalone", "")

    def say(self, text, tag=None):
        if tag:
            self.log.insert("end", text, tag)
        else:  # colour health-check style lines
            for line in text.splitlines(True):
                t = {"\u2713": "ok", "\u2717": "err", "!": "warn"}.get(line.lstrip()[:1])
                self.log.insert("end", line, t)
        self.log.see("end")

    def set_status(self, key, text, colour=INK):
        self.status[key].configure(text=text, fg=colour)

    def set_busy(self, on):
        self.busy = on
        st = "disabled" if on else "normal"
        for b in [self.btn_check, self.btn_log, self.btn_play, self.btn_dl_all] + self.folder_btns + self.foot_btns[-1:]:
            b.configure(state=st)
        for w in self.moddb_list.winfo_children():
            for b in w.winfo_children():
                if isinstance(b, self.ttk.Button):
                    b.configure(state=st)
        if on:
            self.btn_apply.configure(state="disabled")
            self.progress.pack(side="right")
            self.busy_lbl.pack(side="right", padx=8)
            self.progress.start(12)
        else:
            self.progress.stop()
            self.progress.pack_forget()
            self.busy_lbl.pack_forget()
            self.sync_apply()

    def task(self, title, fn, done=None, risky=False):
        """Run fn() in a thread; printed output goes to the Details box and the app log."""
        if self.busy:
            self.mb.showinfo(APP, "Please wait: %s is still running." % self.job_title)
            return
        self.job_title, self.job_risky, self.job_started = title, risky, time.time()
        self.set_busy(True)
        self.say("\n\u25b8 %s\n" % title)
        LOG.write("=== %s" % title)
        out = []

        def work():
            w = LineWriter(self.q, out)
            ok, err = True, None
            try:
                with contextlib.redirect_stdout(w), contextlib.redirect_stderr(w):
                    fn()
            except Fail as ex:
                ok, err = False, str(ex)
            except SystemExit as ex:
                ok, err = ex.code in (0, None), None if ex.code in (0, None) else "Stopped: %s" % ex.code
            except Exception:
                ok, err = False, "Unexpected error:\n" + traceback.format_exc()
            w.close()
            LOG.write("=== %s: %s (%.0f s)%s" % (title, "ok" if ok else "FAILED", time.time() - self.job_started,
                                                 ("\n" + err) if err else ""))
            self.q.put(("done", (ok, err, "".join(out), done)))
        threading.Thread(target=work, daemon=True).start()

    def job(self, argv, done=None, title=None, risky=False):
        """Run a gamma.py command."""
        LOG.write("command: " + redact(" ".join(argv)))
        self.task(title or argv[0], lambda: gamma.run(argv), done, risky)

    def pump(self):
        try:
            while True:
                kind, data = self.q.get_nowait()
                if kind == "out":
                    self.say(data)
                elif kind == "done":
                    ok, err, text, done = data
                    if err:
                        self.say("\n" + err + "\n", "err")
                    self.set_busy(False)
                    try:
                        if done:
                            done(ok, err, text)
                    finally:
                        self.refresh()
        except queue.Empty:
            pass
        if self.busy:
            s = int(time.time() - self.job_started)
            self.busy_lbl.configure(text="%s\u2026 %d:%02d" % (self.job_title, s // 60, s % 60))
        self.root.after(80, self.pump)

    def clip(self, text):
        self.root.clipboard_clear()
        self.root.clipboard_append(text)
        self.root.update()

    def dialog(self, title):
        w = self.tk.Toplevel(self.root)
        w.title(title)
        w.configure(bg=CARD)
        w.transient(self.root)
        w.resizable(False, False)
        try:
            w.iconbitmap(os.path.join(HERE, "assets", "icon.ico"))
        except Exception:
            pass
        f = self.ttk.Frame(w, style="Card.TFrame", padding=24)
        f.pack(fill="both", expand=True)
        w.bind("<Escape>", lambda e: w.destroy())
        return w, f

    def center(self, w):
        """Put a dialog in the middle of the main window, then make it modal."""
        w.update_idletasks()
        r = self.root
        x = r.winfo_rootx() + (r.winfo_width() - w.winfo_width()) // 2
        y = r.winfo_rooty() + max(0, (r.winfo_height() - w.winfo_height()) // 3)
        w.geometry("+%d+%d" % (max(0, x), max(0, y)))
        try:
            w.grab_set()
        except self.tk.TclError:
            pass
        w.focus_set()

    # ------------------------------------------------------------------ errors
    def show_error(self, action, err, output=""):
        """A friendly error window: what happened, what to do, and the technical details."""
        title, advice, extra = explain(err)
        self.last_error = {"when": time.strftime("%Y-%m-%d %H:%M:%S"), "action": action, "error": err}
        LOG.write("error shown: %s / %s" % (action, title))
        tk, ttk = self.tk, self.ttk
        w, f = self.dialog("Problem: " + action)
        ttk.Label(f, text="\u2717  " + title, style="Bad.TLabel").pack(anchor="w")
        ttk.Label(f, text="While: " + action, style="Muted.TLabel").pack(anchor="w", pady=(2, 10))
        ttk.Label(f, text="What to do", style="Big.TLabel").pack(anchor="w")
        ttk.Label(f, text=advice, style="Card.TLabel", wraplength=520, justify="left").pack(anchor="w", pady=(2, 10))
        ttk.Label(f, text="Message", style="Big.TLabel").pack(anchor="w")
        first = "\n".join((err or "").strip().splitlines()[:6])
        ttk.Label(f, text=first, style="Muted.TLabel", wraplength=520, justify="left").pack(anchor="w", pady=(2, 8))
        details = "%s %s, %s\nWhile: %s\n\n%s" % (APP, APP_VERSION, time.strftime("%Y-%m-%d %H:%M"), action, err)
        if output.strip():
            details += "\n\n--- output (last 60 lines) ---\n" + "\n".join(output.splitlines()[-60:])
        details = redact(details)
        box = tk.Text(f, height=10, width=74, bg="#11151c", fg="#d7dce4", font=("Consolas", 9), relief="flat",
                      padx=8, pady=6, wrap="word")
        box.insert("1.0", details)
        box.configure(state="disabled")
        toggle = ttk.Button(f, text="Show technical details", style="Link.TButton")

        def flip():
            if box.winfo_ismapped():
                box.pack_forget()
                toggle.configure(text="Show technical details")
            else:
                box.pack(fill="both", pady=(4, 0), before=bar)
                toggle.configure(text="Hide technical details")
        toggle.configure(command=flip)
        toggle.pack(anchor="w")
        bar = ttk.Frame(f, style="Card.TFrame")
        bar.pack(fill="x", pady=(16, 0))
        ttk.Button(bar, text="Close", style="Accent.TButton", command=w.destroy).pack(side="right")
        copy = ttk.Button(bar, text="Copy details")

        def do_copy():
            self.clip(details)
            copy.configure(text="Copied \u2713")
        copy.configure(command=do_copy)
        copy.pack(side="right", padx=(0, 8))
        ttk.Button(bar, text="Health check", command=lambda: (w.destroy(), self.health_check())).pack(side="right", padx=(0, 8))
        if extra:
            ttk.Button(bar, text=extra[0], command=lambda: webbrowser.open(extra[1])).pack(side="left")
        self.center(w)

    def on_tk_error(self, exc, val, tb):
        text = "".join(traceback.format_exception(exc, val, tb))
        LOG.write("UI error:\n" + text)
        try:
            self.show_error("using the app", "Unexpected error:\n" + text)
        except Exception:
            pass

    def on_close(self):
        if self.busy and self.job_risky:
            if not self.mb.askyesno(
                    APP, "%s is still running.\n\nClosing now stops it partway. Nothing is lost (changed files are "
                         "backed up), but the game folder is left half done until you run it again.\n\n"
                         "Close anyway?" % self.job_title, icon="warning", default="no"):
                return
            LOG.write("closed while %s was running" % self.job_title)
        LOG.write("app closed")
        self.root.destroy()

    # ------------------------------------------------------------------ startup / status
    def startup(self):
        prepare_git_env()
        LOG.write("app %s started (%s, Python %s%s)" % (APP_VERSION, platform.platform(), platform.python_version(),
                                                       ", exe" if getattr(sys, "frozen", False) else ""))
        if self.settings.get("disclaimer") != DISCLAIMER_VERSION:
            if not self.disclaimer(first=True):
                return
        self.after_disclaimer()

    def after_disclaimer(self):
        if self.settings_note:
            self.mb.showwarning(APP, self.settings_note)
        if not git_version():
            if self.mb.askyesno(APP, "Git for Windows isn't installed (or Windows can't find it).\n\n"
                                     "The app needs it to merge GAMMA's updates with your changes. Install it with "
                                     "the default options, then restart this app.\n\nOpen the download page now?"):
                webbrowser.open(GIT_URL)
        f = self.folder
        if f and not os.path.isdir(f):
            self.refresh()
            if self.mb.askyesno(APP, "Your game folder wasn't found:\n%s\n\nWas it moved or renamed, or is its drive "
                                     "not connected? Choose where it is now?" % f):
                self.choose_folder()
        elif not is_standalone(f):
            self.welcome()
        self.refresh()

    def disclaimer(self, first=False):
        ttk = self.ttk
        w, f = self.dialog("Before you start" if first else "Disclaimer")
        ttk.Label(f, text="Please read: unofficial tool", style="H.TLabel").pack(anchor="w")
        ttk.Label(f, text=DISCLAIMER, style="Card.TLabel", wraplength=520, justify="left").pack(anchor="w", pady=(8, 16))
        result = {"ok": not first}
        bar = ttk.Frame(f, style="Card.TFrame")
        bar.pack(fill="x")
        if first:
            def accept():
                result["ok"] = True
                self.settings["disclaimer"] = DISCLAIMER_VERSION
                save_settings(self.settings)
                LOG.write("disclaimer accepted")
                w.destroy()
            ttk.Button(bar, text="I understand", style="Accent.TButton", command=accept).pack(side="right")
            ttk.Button(bar, text="Quit", command=w.destroy).pack(side="right", padx=8)
            w.protocol("WM_DELETE_WINDOW", w.destroy)
        else:
            ttk.Button(bar, text="Close", style="Accent.TButton", command=w.destroy).pack(side="right")
        self.center(w)
        if first:
            self.root.wait_window(w)
            if not result["ok"]:
                LOG.write("disclaimer declined; quitting")
                self.root.destroy()
                return False
        return True

    def refresh(self):
        try:
            self._refresh()
        except Exception:
            LOG.write("refresh failed:\n" + traceback.format_exc())
        self.sync_apply()

    def sync_apply(self):
        """Install update is on only when the last check found an update and nothing is running."""
        on = not self.busy and bool(self.last_check and self.last_check["available"])
        self.btn_apply.configure(state="normal" if on else "disabled")

    def _refresh(self):
        f = self.folder
        if not is_standalone(f):
            if f and not os.path.isdir(f):
                self.folder_lbl.configure(text="%s  (not found: moved, renamed, or drive not connected?)" % f)
            elif f:
                self.folder_lbl.configure(text="%s  (not a standalone made by this tool)" % f)
            else:
                self.folder_lbl.configure(text="No game folder chosen yet")
            for k in self.status:
                self.set_status(k, "\u2013", MUTED)
            self.fill_moddb({})
            return
        self.folder_lbl.configure(text=f if build_finished(f) else
                                  "%s  (setup not finished: use Make a new one\u2026 with this folder)" % f)
        update.configure(f)
        try:
            with open(update.STATE, encoding="utf-8") as fh:
                st = json.load(fh)
            when = st.get("updated")
            when = datetime.datetime.strptime(when, "%Y%m%d-%H%M").strftime("%d %b %Y") if when else "at build"
            self.set_status("version", "%s branch, commit %s  (updated %s)" % (st.get("branch"), (st.get("base") or "?")[:8], when))
        except FileNotFoundError:
            self.set_status("version", "unknown: no updater data (press Health check)", WARN)
        except (OSError, ValueError):
            self.set_status("version", "unknown: updater data damaged (press Health check)", BAD)
        lc = self.last_check
        if lc is None:
            self.set_status("update", "not checked yet: press Check for updates", MUTED)
        elif lc["available"]:
            self.set_status("update", "update available", ACCENT)
        else:
            self.set_status("update", "up to date", GOOD)
        try:
            pend = update.read_pending()
        except Exception:
            pend = {}
            self.set_status("moddb", "couldn't read the list (press Health check)", WARN)
        else:
            self.set_status("moddb", "%d waiting" % len(pend) if pend else "none", ACCENT if pend else GOOD)
        lg = self.settings.get("last_log")
        if lg:
            self.set_status("log", lg[0], GOOD if lg[1] else BAD)
        else:
            self.set_status("log", "not checked yet", MUTED)
        self.fill_moddb(pend)

    def fill_moddb(self, pend):
        for w in self.moddb_list.winfo_children():
            w.destroy()
        if not pend:
            self.moddb_card.pack_forget()
            return
        if not self.moddb_card.winfo_ismapped():
            self.moddb_card.pack(fill="x", pady=(0, self.gap), before=self.logf)
        if len(pend) > 1:
            self.btn_dl_all.pack(side="right")
        else:
            self.btn_dl_all.pack_forget()
        for name, url in pend.items():
            r = self.ttk.Frame(self.moddb_list, style="Card.TFrame")
            r.pack(fill="x", pady=3)
            self.ttk.Label(r, text=name, style="Big.TLabel").pack(side="left")
            b = self.ttk.Button(r, text="Download and install", command=lambda n=name: self.download_moddb(n))
            b.pack(side="right")
            self.tip(b, "Download it from ModDB, check it, and install it.")
            b = self.ttk.Button(r, text="Pick file\u2026", style="Link.TButton", command=lambda n=name: self.install_moddb(n))
            b.pack(side="right", padx=(8, 4))
            self.tip(b, "Already downloaded it yourself? Pick the file.")
            b = self.ttk.Button(r, text="Open page", style="Link.TButton", command=lambda u=url, n=name: self.open_moddb(u, n))
            b.pack(side="right")
            self.tip(b, "Open the mod's download page in your browser.")

    # ------------------------------------------------------------------ guards
    def need_folder(self):
        f = self.folder
        if is_standalone(f):
            return True
        if f and not os.path.isdir(f):
            if self.mb.askyesno(APP, "Your game folder wasn't found:\n%s\n\nChoose where it is now?" % f):
                self.choose_folder()
            return False
        self.welcome()
        return False

    def need_closed(self, mo2=False):
        procs = processes()
        if game_running(procs):
            self.mb.showwarning(APP, "The game is running.\n\nClose S.T.A.L.K.E.R. Anomaly first (check the taskbar). "
                                     "It locks files and rewrites its settings when it exits.")
            return False
        if mo2 and mo2_running(procs):
            self.mb.showwarning(APP, "Mod Organizer is open.\n\nClose it first: it can change files in your GAMMA "
                                     "install while they are copied.")
            return False
        return True

    def need_space(self, gb, what):
        free = free_gb(self.folder)
        if free is not None and free < gb:
            return self.mb.askyesno(APP, "Only %.1f GB is free on the game folder's drive. %s can need more, and "
                                         "running out of space halfway leaves the folder half done.\n\n"
                                         "Continue anyway?" % (free, what), icon="warning", default="no")
        return True

    # ------------------------------------------------------------------ actions
    def check_update(self):
        if not self.need_folder():
            return
        self.summary.configure(text="Checking GAMMA's GitHub for changes\u2026", fg=MUTED)
        self.btn_report.pack_forget()

        def done(ok, err, text):
            if not ok:
                self.summary.configure(text="Couldn't check for updates. See the message.", fg=BAD)
                self.show_error("Check for updates", err, text)
                return
            self.last_check = parse_report(text)
            self.show_check()
        self.job(["update", "--standalone", self.folder], done, "Check for updates")

    def show_check(self):
        lc = self.last_check
        self.btn_report.pack_forget()
        if not lc["available"]:
            self.summary.configure(text="\u2713 You're on the newest GAMMA. Nothing to do.", fg=GOOD)
            return
        lines = ["Update available: GAMMA %s" % lc["range"]]
        nice = [("updated", "files updated"), ("added", "files added"), ("merged", "of your edited files merged"),
                ("deleted", "files removed"), ("turned_off", "files of mods GAMMA turned off taken out")]
        parts = ["%d %s" % (lc["counts"][k], label) for k, label in nice if lc["counts"].get(k)]
        if parts:
            lines.append(", ".join(parts) + ".")
        if lc["counts"].get("conflict"):
            lines.append("\u26a0 %d of your edited files clash with GAMMA's changes: yours are kept, GAMMA's are saved "
                         "next to them in _updater\\conflicts." % lc["counts"]["conflict"])
        if lc["counts"].get("moddb"):
            lines.append("%d ModDB mod(s) to download after installing." % lc["counts"]["moddb"])
        lines.append("Press Install update to apply it. Every changed file is backed up first.")
        self.summary.configure(text="\n".join(lines), fg=INK)
        if lc.get("report"):
            self.btn_report.pack(anchor="w", pady=(4, 0))

    def apply_update(self):
        if not self.need_folder() or not self.need_closed():
            return
        if not self.need_space(3, "An update"):
            return
        if not self.mb.askyesno(APP, "Install the GAMMA update now?\n\nYour own changes are merged in, and every "
                                     "file it changes is backed up first. Keep the game closed until it's done."):
            return
        self._apply()

    def _apply(self):
        self.summary.configure(text="Installing the update\u2026 Keep the game closed.", fg=MUTED)

        def done(ok, err, text):
            if not ok:
                if "uncommitted changes" in (err or ""):
                    self.summary.configure(text="Some files were changed outside the app. See the question.", fg=WARN)
                    self.offer_commit()
                    return
                self.summary.configure(text="The update didn't finish. See the message.", fg=BAD)
                self.show_error("Install update", err, text)
                return
            self.last_check = {"available": False, "counts": {}, "range": "", "report": parse_report(text).get("report")}
            try:
                pend = update.read_pending()
            except Exception:
                pend = {}
            msg = "\u2713 Update installed."
            if pend:
                msg += " Next: press Download and install for the %d ModDB mod(s) below." % len(pend)
            msg += " Then start a new game once, close it, and press Check game log."
            self.summary.configure(text=msg, fg=GOOD)
        self.job(["update", "--standalone", self.folder, "--apply"], done, "Install update", risky=True)

    def offer_commit(self):
        """Files were edited by hand: offer to keep them as the user's own changes, then retry."""
        try:
            files = uncommitted(self.folder)
        except Exception as ex:
            self.show_error("Install update", str(ex))
            return
        if not files:
            self._apply()
            return
        shown = "\n".join("  " + p for p in files[:12]) + ("\n  \u2026and %d more" % (len(files) - 12) if len(files) > 12 else "")
        if not self.mb.askyesno(
                APP, "These files in your game folder changed since the last update, and aren't saved as your own "
                     "changes yet:\n\n%s\n\nKeep them as your own changes? The update then merges GAMMA's changes "
                     "into them.\n\nNo: nothing is changed. Undo those edits yourself, or come back when you're "
                     "ready." % shown):
            self.summary.configure(text="Update not installed: some files were changed outside the app.", fg=WARN)
            return
        try:
            prepare_git_env()
            git(self.folder, "add", "--", *files)
            git(self.folder, "commit", "-q", "-m", "My changes (saved by GAMMA Standalone before an update)")
            LOG.write("committed %d hand-edited files: %s" % (len(files), ", ".join(files[:30])))
        except Fail as ex:
            self.show_error("Saving your changes", str(ex))
            return
        self._apply()

    def download_moddb(self, name):
        """Download and install one waiting ModDB mod (or all of them), like GAMMA's launcher."""
        if not self.need_folder() or not self.need_closed():
            return
        if not self.need_space(8, "Downloading and unpacking mods"):
            return
        what = name or "the waiting ModDB mods"
        self.summary.configure(text="Downloading %s\u2026" % what, fg=MUTED)

        def done(ok, err, text):
            if ok:
                self.summary.configure(text="\u2713 Installed %s. Start a new game once, close it, and press Check "
                                            "game log." % what, fg=GOOD)
            elif "browser check" in (err or ""):
                self.summary.configure(text="ModDB wants a browser check from your network. For each mod: Open page, "
                                            "download the file, then Pick file\u2026", fg=WARN)
                self.mb.showinfo(APP, "ModDB asks for a browser check from your network, so the app can't download "
                                      "from it.\n\nFor each mod below: press Open page, download the file in your "
                                      "browser, then press Pick file\u2026 and choose it.")
            else:
                self.summary.configure(text="Couldn't download or install %s. See the message." % what, fg=BAD)
                self.show_error("Download and install %s" % what, err, text)
        argv = ["install-moddb", "--download", "--standalone", self.folder]
        if name:
            argv += ["--mod", name]
        self.job(argv, done, "Download and install " + what, risky=True)

    def open_moddb(self, url, name):
        if not url:
            self.mb.showinfo(APP, "There's no download link for %s. Search for it on moddb.com." % name)
            return
        webbrowser.open(url)

    def install_moddb(self, name):
        if not self.need_folder() or not self.need_closed():
            return
        start = os.path.join(os.path.expanduser("~"), "Downloads")
        path = self.fd.askopenfilename(title="Pick the downloaded file for %s" % name,
                                       initialdir=start if os.path.isdir(start) else None,
                                       filetypes=[("Mod archives", "*.zip *.7z *.rar"), ("All files", "*.*")])
        if not path:
            return
        path = os.path.normpath(path)
        low = path.lower()
        ext = os.path.splitext(low)[1]
        if ext in (".crdownload", ".part", ".partial", ".tmp", ".download", ".opdownload"):
            self.mb.showwarning(APP, "That download isn't finished yet (the file ends in %s).\n\nWait until the "
                                     "browser says it's done, then pick the finished .zip, .7z or .rar file." % ext)
            return
        if ext not in (".zip", ".7z", ".rar"):
            self.mb.showwarning(APP, "Pick the .zip, .7z or .rar file you downloaded for %s.\n\nYou picked a %s file."
                                % (name, ext or "file without an extension"))
            return
        try:
            size = os.path.getsize(path)
        except OSError:
            size = 0
        if size < 1024:
            self.mb.showwarning(APP, "That file is empty or almost empty (%d bytes). The download probably failed: "
                                     "download it again." % size)
            return
        if ext == ".zip" and not zipfile.is_zipfile(path):
            self.mb.showwarning(APP, "That .zip file is damaged or incomplete. Download it again.")
            return
        if ext != ".zip" and not seven_zip():
            if self.mb.askyesno(APP, ".7z and .rar files need 7-Zip, which isn't installed.\n\nOpen its download page? "
                                     "Install it, then pick the file again."):
                webbrowser.open(SEVENZIP_URL)
            return

        def done(ok, err, text):
            if ok:
                self.summary.configure(text="\u2713 %s installed." % name, fg=GOOD)
            else:
                self.summary.configure(text="Couldn't install %s. See the message." % name, fg=BAD)
                self.show_error("Install %s" % name, err, text)
        self.job(["install-moddb", path, "--mod", name, "--standalone", self.folder], done, "Install " + name, risky=True)

    def check_log(self):
        if not self.need_folder():
            return

        def done(ok, err, text):
            when = next((l.split(":", 1)[1].split(",")[0].strip() for l in text.splitlines() if l.startswith("Newest log:")), "")
            if ok:
                res = "no errors (%s)" % when
                self.summary.configure(text="\u2713 The game log has no new errors.", fg=GOOD)
            elif "no game log" in (err or "").lower():
                self.summary.configure(text="There's no game log yet. Start the game once (until the main menu), "
                                            "close it, then check again.", fg=WARN)
                return
            elif (err or "").split(" ")[0].isdigit():
                n = err.split(" ")[0]
                res = "%s error(s) (%s)" % (n, when)
                self.summary.configure(text="\u2717 The game log has %s error(s). They're listed in Details below, with "
                                            "the line in the log where each one starts. If you just updated, the "
                                            "update report shows which files changed." % n, fg=BAD)
            else:
                self.show_error("Check game log", err, text)
                return
            self.settings["last_log"] = [res, ok]
            save_settings(self.settings)
        self.job(["check-log", "--standalone", self.folder], done, "Check game log")

    def play(self):
        if not self.need_folder():
            return
        procs = processes()
        if game_running(procs):
            self.mb.showinfo(APP, "The game is already running. Look for it in the taskbar.")
            return
        exe = os.path.join(self.folder, "AnomalyLauncher.exe")
        if not os.path.isfile(exe):
            self.mb.showerror(APP, "AnomalyLauncher.exe is missing from the game folder.\n\nIt may have been deleted, "
                                   "or quarantined by antivirus (check its history). Restore it, or rebuild with "
                                   "Make a new one\u2026")
            return
        if mo2_running(procs):
            self.mb.showinfo(APP, "Mod Organizer is open. That's fine, but don't start GAMMA from it at the same time.")
        try:
            open_path(exe)
            LOG.write("started the game")
        except OSError as ex:
            self.show_error("Starting the game", str(ex))

    def open_folder(self):
        f = self.folder
        if not f:
            self.mb.showinfo(APP, "No game folder chosen yet.")
        elif not os.path.isdir(f):
            self.mb.showwarning(APP, "The game folder wasn't found:\n%s" % f)
        else:
            open_path(f)

    def open_report(self):
        r = (self.last_check or {}).get("report")
        if r and os.path.isfile(r):
            open_path(r)
        else:
            self.mb.showinfo(APP, "The report file isn't there anymore. Press Check for updates again.")

    def open_logs(self):
        os.makedirs(LOG_DIR, exist_ok=True)
        open_path(LOG_DIR)

    def use_folder(self, d):
        self.settings["standalone"] = d
        self.settings.pop("last_log", None)
        self.last_check = None
        save_settings(self.settings)
        LOG.write("game folder set: " + redact(d))
        self.summary.configure(text="")
        self.btn_report.pack_forget()
        self.refresh()
        errors, warns = location_problems(d)
        problems = errors + warns
        if not writable(d):
            problems.insert(0, "The app can't write in this folder. Updates will fail until that's fixed.")
        if problems:
            self.mb.showwarning(APP, "About this folder:\n\n" + "\n\n".join("\u2022 " + p for p in problems))

    def choose_folder(self):
        if self.busy:
            return
        d = self.fd.askdirectory(title="Choose your standalone game folder (it has AnomalyLauncher.exe and flatten_manifest.tsv)")
        if not d:
            return
        d = os.path.normpath(d)
        kind, root = classify_folder(d)
        if kind == "standalone":
            self.use_folder(d)
        elif kind == "inside":
            self.mb.showinfo(APP, "You picked a folder inside your standalone. Using the game folder itself:\n%s" % root)
            self.use_folder(root)
        elif kind == "mo2":
            if self.mb.askyesno(APP, "That's a Mod Organizer folder (your GAMMA install), not a standalone.\n\n"
                                     "Make a new standalone from it now?"):
                self.build_wizard(mo2_dir=d)
        elif kind == "unfinished":
            if self.mb.askyesno(APP, "The build of this folder didn't finish.\n\nFinish it now? You'll pick your GAMMA "
                                     "folder again; files that are already copied aren't copied twice."):
                self.build_wizard(out_dir=root)
        elif kind == "anomaly":
            self.mb.showerror(APP, "That's a plain Anomaly game folder, not a standalone made by this tool.\n\n"
                                   "To make one from your GAMMA install, use Make a new one\u2026")
        elif kind == "empty":
            if self.mb.askyesno(APP, "That folder is empty.\n\nMake a new standalone in it?"):
                self.build_wizard(out_dir=d)
        else:
            self.mb.showerror(APP, "That folder isn't a standalone made by this tool (it has no flatten_manifest.tsv).\n\n"
                                   "Pick the folder that has AnomalyLauncher.exe and flatten_manifest.tsv in it, or "
                                   "use Make a new one\u2026")

    # ------------------------------------------------------------------ health check & diagnostics
    def health_check(self):
        if self.busy:
            return
        folder = self.folder
        self.summary.configure(text="Running a health check\u2026", fg=MUTED)
        result = {"problems": 0, "warnings": 0, "lines": []}

        def run():
            def line(mark, text):
                if mark == "\u2717":
                    result["problems"] += 1
                elif mark == "!":
                    result["warnings"] += 1
                s = "%s %s" % (mark, text)
                result["lines"].append(s)
                print(s)

            print("%s %s on %s" % (APP, APP_VERSION, platform.platform()))
            gv = git_version()
            line("\u2713" if gv else "\u2717", gv or "Git for Windows not found. Install it: " + GIT_URL)
            gt = git_version_tuple() if gv else None
            if gt and gt < MIN_GIT:
                line("\u2717", "Git %d.%d is too old: %d.%d or newer is needed. Update it: %s" % (gt + MIN_GIT + (GIT_URL,)))
            sz = seven_zip()
            line("\u2713" if sz else "!", "7-Zip found" if sz else "7-Zip not found (only needed for .7z/.rar ModDB mods): " + SEVENZIP_URL)
            if not folder:
                line("\u2717", "No game folder chosen. Use Make a new one\u2026 or Use another folder\u2026")
                return
            if not os.path.isdir(folder):
                line("\u2717", "Game folder not found: %s (moved, renamed, or drive not connected?)" % folder)
                return
            if not is_standalone(folder):
                line("\u2717", "%s is not a standalone made by this tool (no flatten_manifest.tsv)" % folder)
                return
            if not build_finished(folder):
                line("\u2717", "The build of this folder didn't finish. Use Make a new one\u2026 with the same "
                                "folder: it finishes the setup without copying again.")
            line("\u2713", "Game folder: %s" % folder)
            line("\u2713" if writable(folder) else "\u2717",
                 "Folder is writable" if writable(folder) else "The app can't write in the game folder (read-only, protected, or in use)")
            errors, warns = location_problems(folder)
            for e in errors:
                line("\u2717", e)
            for wmsg in warns:
                line("!", wmsg)
            free = free_gb(folder)
            if free is not None:
                line("\u2717" if free < 3 else "!" if free < 15 else "\u2713", "%.1f GB free on the drive" % free)
            line("\u2713" if os.path.isfile(os.path.join(folder, "AnomalyLauncher.exe")) else "\u2717",
                 "AnomalyLauncher.exe present" if os.path.isfile(os.path.join(folder, "AnomalyLauncher.exe"))
                 else "AnomalyLauncher.exe missing (deleted or quarantined by antivirus?)")
            update.configure(folder)
            branch = "dev2"
            try:
                with open(update.STATE, encoding="utf-8") as fh:
                    st = json.load(fh)
                branch = st.get("branch") or branch
                if st.get("base"):
                    line("\u2713", "Updater data OK: %s branch, commit %s" % (branch, st["base"][:8]))
                else:
                    line("\u2717", "_updater\\state.json has no base commit")
            except FileNotFoundError:
                line("\u2717", "_updater\\state.json missing: the updater isn't set up")
            except (OSError, ValueError) as ex:
                line("\u2717", "_updater\\state.json is damaged: %s" % ex)
            repo = os.path.join(folder, "_updater", "repo")
            line("\u2713" if os.path.isdir(repo) else "!",
                 "Copy of GAMMA's history present" if os.path.isdir(repo) else "No copy of GAMMA's history yet (made on the first update)")
            if gv:
                r = git(folder, "rev-parse", "--git-dir", check=False)
                if r.returncode:
                    line("\u2717", "The game folder's git history is missing or damaged")
                else:
                    lock = os.path.join(folder, ".git", "index.lock")
                    if os.path.exists(lock):
                        line("\u2717", "A stopped git run left .git\\index.lock. Close all git tools, then delete that file.")
                    files = uncommitted(folder)
                    if files:
                        line("!", "%d file(s) changed and not saved as your changes yet (the next update offers to "
                                  "save them): %s" % (len(files), ", ".join(files[:5]) + (" \u2026" if len(files) > 5 else "")))
                    else:
                        line("\u2713", "No unsaved changes")
                try:
                    r = subprocess.run(["git", "ls-remote", "--heads", GAMMA_GIT + ".git", branch], capture_output=True,
                                       text=True, timeout=30, creationflags=0x08000000)
                    ok = r.returncode == 0 and r.stdout.strip()
                    line("\u2713" if ok else "\u2717", "GitHub reachable (GAMMA's %s branch)" % branch if ok
                         else "Can't reach GAMMA's GitHub: %s" % ((r.stderr or "no answer").strip().splitlines() or ["no answer"])[-1])
                except subprocess.TimeoutExpired:
                    line("\u2717", "GitHub didn't answer within 30 s (internet, VPN or firewall?)")
            cdir = os.path.join(folder, "_updater", "conflicts")
            n = sum(len(fs) for _, _, fs in os.walk(cdir)) if os.path.isdir(cdir) else 0
            if n:
                line("!", "%d file(s) in _updater\\conflicts: GAMMA's versions of files you edited. Merge by hand if needed." % n)
            try:
                pend = update.read_pending()
                line("!" if pend else "\u2713", "%d ModDB mod(s) waiting to be installed" % len(pend) if pend else "No ModDB mods waiting")
            except Exception as ex:
                line("\u2717", "The ModDB waiting list is damaged: %s" % ex)
            procs = processes()
            if game_running(procs):
                line("!", "The game is running (close it before updating)")
            if mo2_running(procs):
                line("!", "Mod Organizer is running")

        def done(ok, err, text):
            self.last_health = text
            p, w = result["problems"], result["warnings"]
            if p:
                self.summary.configure(text="\u2717 Health check: %d problem(s), %d warning(s). The list is in Details "
                                            "below (\u2717 = problem, ! = warning)." % (p, w), fg=BAD)
            elif w:
                self.summary.configure(text="Health check: no problems, %d warning(s). See Details below." % w, fg=WARN)
            else:
                self.summary.configure(text="\u2713 Health check: everything looks fine.", fg=GOOD)
        self.task("Health check", run, done)

    def diagnostics(self):
        L = ["%s %s diagnostics, %s" % (APP, APP_VERSION, time.strftime("%Y-%m-%d %H:%M:%S")),
             "Windows: %s" % platform.platform(),
             "Python: %s%s" % (platform.python_version(), " (exe build)" if getattr(sys, "frozen", False) else ""),
             "Git: %s" % (git_version() or "NOT FOUND"),
             "7-Zip: %s" % (seven_zip() or "not found"), ""]
        f = self.folder
        L.append("Game folder: %s" % (f or "(none)"))
        if f and os.path.isdir(f):
            L.append("  standalone: %s, writable: %s, free: %s GB" % (is_standalone(f), writable(f),
                                                                     "%.1f" % (free_gb(f) or 0)))
            e, w = location_problems(f)
            for x in e + w:
                L.append("  location: " + x)
            try:
                with open(os.path.join(f, "_updater", "state.json"), encoding="utf-8") as fh:
                    L.append("  state.json: " + fh.read().strip())
            except OSError as ex:
                L.append("  state.json: %s" % ex)
            try:
                with open(os.path.join(f, "_updater", "config.json"), encoding="utf-8") as fh:
                    L.append("  config.json: " + " ".join(fh.read().split()))
            except OSError:
                L.append("  config.json: (none)")
            if git_version():
                L.append("  recent commits:\n    " + "\n    ".join(git(f, "log", "--oneline", "-8", check=False).stdout.splitlines()))
                L.append("  uncommitted: %s" % (", ".join(uncommitted(f)[:20]) or "none"))
            try:
                update.configure(f)
                L.append("  ModDB waiting: %s" % (", ".join(update.read_pending()) or "none"))
            except Exception as ex:
                L.append("  ModDB waiting: error %s" % ex)
            rep = os.path.join(f, "_updater", "reports")
            if os.path.isdir(rep):
                names = sorted(os.listdir(rep))
                L.append("  newest reports: %s" % ", ".join(names[-3:]))
        elif f:
            L.append("  NOT FOUND")
        procs = processes()
        L.append("Game running: %s, MO2 running: %s" % (game_running(procs), mo2_running(procs)))
        if self.last_error:
            L += ["", "Last error (%s, while %s):" % (self.last_error["when"], self.last_error["action"]),
                  self.last_error["error"]]
        if self.last_health:
            L += ["", "Last health check:", self.last_health.strip()]
        L += ["", "App log (last 150 lines):", LOG.tail(150)]
        return redact("\n".join(L))

    def copy_diagnostics(self):
        try:
            text = self.diagnostics()
        except Exception:
            text = redact("Diagnostics failed:\n" + traceback.format_exc() + "\n\nApp log:\n" + LOG.tail(150))
        self.clip(text)
        path = os.path.join(LOG_DIR, "diagnostics-%s.txt" % time.strftime("%Y%m%d-%H%M%S"))
        try:
            os.makedirs(LOG_DIR, exist_ok=True)
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(text)
        except OSError:
            path = None
        LOG.write("diagnostics copied")
        try:
            old = sorted(x for x in os.listdir(LOG_DIR) if x.startswith("diagnostics-"))
            for x in old[:-10]:
                os.remove(os.path.join(LOG_DIR, x))
        except OSError:
            pass
        msg = ("Diagnostics copied to the clipboard%s.\n\nPaste them into your problem report. Your Windows user name "
               "is replaced with <user>. Read it before posting if you want to be sure." %
               (" and saved as\n%s" % redact(path) if path else ""))
        if self.mb.askyesno(APP, msg + "\n\nOpen the issue page now?"):
            webbrowser.open(ISSUES_URL)

    def about(self):
        ttk = self.ttk
        w, f = self.dialog("About")
        ttk.Label(f, text="%s %s" % (APP, APP_VERSION), style="H.TLabel").pack(anchor="w")
        ttk.Label(f, text="Free and open source, MIT license. No warranty.", style="Muted.TLabel").pack(anchor="w", pady=(2, 10))
        ttk.Label(f, text=DISCLAIMER, style="Card.TLabel", wraplength=520, justify="left").pack(anchor="w")
        bar = ttk.Frame(f, style="Card.TFrame")
        bar.pack(fill="x", pady=(16, 0))
        ttk.Button(bar, text="Close", style="Accent.TButton", command=w.destroy).pack(side="right")
        ttk.Button(bar, text="Project page", command=lambda: webbrowser.open(REPO_URL)).pack(side="right", padx=8)
        self.center(w)

    # ------------------------------------------------------------------ first run / build
    def welcome(self):
        ttk = self.ttk
        w, f = self.dialog("Welcome")
        ttk.Label(f, text="Welcome to GAMMA Standalone", style="H.TLabel").pack(anchor="w")
        ttk.Label(f, style="Card.TLabel", wraplength=440, justify="left",
                  text="It copies your GAMMA (Mod Organizer 2 install) into one plain game folder and keeps it "
                       "updated. Your MO2 install isn't changed.").pack(anchor="w", pady=(6, 16))
        ttk.Button(f, text="Build a new standalone from my GAMMA", style="Accent.TButton",
                   command=lambda: (w.destroy(), self.build_wizard())).pack(fill="x")
        ttk.Button(f, text="I already have a standalone folder",
                   command=lambda: (w.destroy(), self.choose_folder())).pack(fill="x", pady=(8, 0))
        self.center(w)

    def build_wizard(self, mo2_dir=None, out_dir=None):
        if self.busy:
            return
        tk, ttk = self.tk, self.ttk
        w, f = self.dialog("Build a standalone")
        mo2 = tk.StringVar(value=mo2_dir or guess_mo2())
        out = tk.StringVar(value=out_dir or r"C:\Games\GAMMA-Standalone")
        branch = tk.StringVar(value="dev2")

        def browse(var, label):
            start = nearest_existing(var.get().strip().strip('"')) if var.get().strip() else None
            d = self.fd.askdirectory(title=label, initialdir=start, parent=w)
            if d:
                var.set(os.path.normpath(d))

        def row(label, var, hint, can_browse):
            ttk.Label(f, text=label, style="Big.TLabel").pack(anchor="w", pady=(10, 0))
            ttk.Label(f, text=hint, style="Muted.TLabel", wraplength=460, justify="left").pack(anchor="w")
            r = ttk.Frame(f, style="Card.TFrame")
            r.pack(fill="x", pady=(4, 0))
            ttk.Entry(r, textvariable=var, width=52).pack(side="left", fill="x", expand=True)
            if can_browse:
                ttk.Button(r, text="Browse\u2026", command=lambda: browse(var, label)).pack(side="left", padx=(6, 0))

        ttk.Label(f, text="Build a standalone", style="H.TLabel").pack(anchor="w")
        row("1. Your GAMMA folder", mo2, "The Mod Organizer folder of your GAMMA install (it has ModOrganizer.exe).", True)
        row("2. New game folder", out, "A new or empty folder, e.g. C:\\Games\\GAMMA-Standalone. Needs about as much "
                                       "free space as your GAMMA install.", True)
        ttk.Label(f, text="Your GAMMA version is found from your install's files: nothing to look up.",
                  style="Muted.TLabel", wraplength=460, justify="left").pack(anchor="w", pady=(10, 0))
        ttk.Label(f, text="GAMMA branch", style="Big.TLabel").pack(anchor="w", pady=(10, 0))
        br = ttk.Frame(f, style="Card.TFrame")
        br.pack(anchor="w")
        for v, t in (("dev2", "dev2 (GAMMA's live branch, what the installer gives you)"), ("main", "main (releases only)")):
            tk.Radiobutton(br, text=t, variable=branch, value=v, bg=CARD, activebackground=CARD,
                           font=("Segoe UI", 10)).pack(anchor="w")

        def go():
            m = mo2.get().strip().strip('"')
            o = out.get().strip().strip('"')
            errors, warns = [], []
            # GAMMA folder
            if not m:
                errors.append("Choose your GAMMA folder (step 1).")
            elif not os.path.isdir(m):
                errors.append("Your GAMMA folder wasn't found: %s" % m)
            else:
                up = find_mo2_up(os.path.abspath(m))
                if up and os.path.normcase(up) != os.path.normcase(os.path.abspath(m)):
                    mo2.set(up)
                    m = up
                    self.mb.showinfo(APP, "You picked a folder inside Mod Organizer. Using the Mod Organizer folder "
                                          "itself:\n%s" % up, parent=w)
                if not up:
                    errors.append("%s isn't a Mod Organizer folder (it has no ModOrganizer.ini). Pick the GAMMA folder "
                                  "with ModOrganizer.exe in it." % m)
                elif not os.path.isdir(os.path.join(m, "mods")):
                    errors.append("%s has no mods folder. Has GAMMA finished installing?" % m)
            # new folder
            if not o:
                errors.append("Type or choose the new game folder (step 2).")
            elif not re.match(r"^[A-Za-z]:\\", os.path.normpath(o)) and not o.startswith("\\\\"):
                errors.append("Use a full path for the new folder, like C:\\Games\\GAMMA-Standalone.")
            elif re.search(r'[<>"|?*]', o[2:]):
                errors.append("The new folder's path has a character Windows doesn't allow (< > \" | ? *).")
            else:
                o = os.path.normpath(o)
                if not nearest_existing(o) or not os.path.isdir(os.path.splitdrive(o)[0] + "\\"):
                    errors.append("Drive %s doesn't exist." % os.path.splitdrive(o)[0])
                else:
                    e2, w2 = location_problems(o)
                    errors += e2
                    warns += w2
                    if m and (inside(o, m) or inside(m, o)):
                        errors.append("The new folder must be outside your GAMMA folder, and not contain it.")
                    if not getattr(sys, "frozen", False) and (inside(o, HERE) or inside(HERE, o)):
                        errors.append("The new folder can't be inside this tool's folder.")
                    if os.path.isfile(o):
                        errors.append("%s is a file, not a folder." % o)
                    elif not e2 and not writable(o):
                        errors.append("The app can't create files there (protected or read-only). Pick another place.")
                    free = free_gb(o)
                    if free is not None and free < 20:
                        warns.append("Only %.0f GB is free on that drive. The build checks the exact size and stops "
                                     "if it doesn't fit." % free)
            if errors:
                self.mb.showerror(APP, "Please fix this first:\n\n" + "\n\n".join("\u2022 " + e for e in errors), parent=w)
                return
            if warns and not self.mb.askyesno(APP, "Before you build:\n\n" + "\n\n".join("\u2022 " + x for x in warns)
                                              + "\n\nBuild there anyway?", parent=w, icon="warning", default="no"):
                return
            rebuild = False
            if os.path.isdir(o):
                kind, _ = classify_folder(o)
                if kind == "standalone":
                    if not self.mb.askyesno(APP, "%s is already a standalone.\n\nRebuild it from your MO2 install? "
                                                 "Kept: saves, settings, screenshots, git history and updater data. "
                                                 "Everything else in it is deleted and copied again, including files "
                                                 "you edited that aren't saved as your own changes." % o,
                                            parent=w, icon="warning", default="no"):
                        return
                    rebuild = True
                elif kind == "unfinished":
                    copied = is_standalone(o)
                    if not self.mb.askyesno(APP, "An earlier build into %s didn't finish.\n\n%s\n\nContinue it now?" % (
                            o, "Its files are all copied: only the setup is left, which is quick." if copied else
                            "It stopped while copying, so the copying starts over."), parent=w):
                        return
                    rebuild = not copied
                elif kind != "empty":
                    self.mb.showerror(APP, "%s already exists and isn't empty.\n\nPick a new folder name, e.g. "
                                           "%s-Standalone." % (o, o.rstrip("\\")), parent=w)
                    return
            if not self.need_closed(mo2=True):
                return
            w.destroy()
            self.summary.configure(text="Building\u2026 this copies tens of GB and can take a while. Keep Mod Organizer "
                                        "and the game closed.", fg=MUTED)
            self.btn_report.pack_forget()

            def done(ok, err, text):
                if ok:
                    self.use_folder(o)
                    self.summary.configure(text="\u2713 Built. Next: press Check for updates to bring it to the newest GAMMA.", fg=GOOD)
                else:
                    self.summary.configure(text="The build didn't finish. See the message.", fg=BAD)
                    self.show_error("Build", err, text)
            argv = ["build", "--mo2", m, "--out", o, "--branch", branch.get(), "--yes"]
            if rebuild:
                argv.append("--force")
            self.job(argv, done, "Build", risky=True)
        b = ttk.Frame(f, style="Card.TFrame")
        b.pack(fill="x", pady=(18, 0))
        ttk.Button(b, text="Build", style="Accent.TButton", command=go).pack(side="right")
        ttk.Button(b, text="Cancel", command=w.destroy).pack(side="right", padx=8)
        w.bind("<Return>", lambda e: go())
        self.center(w)

    def run(self):
        self.root.mainloop()


def parse_report(text):
    """Pull the useful bits out of update's printed report."""
    r = {"available": False, "counts": {}, "range": "", "report": None}
    keys = {"Updated": "updated", "Added": "added", "Merged": "merged", "Deleted": "deleted", "CONFLICT": "conflict",
            "Turned off": "turned_off", "ModDB": "moddb", "Restored": "restored"}
    for l in text.splitlines():
        if l.startswith("GAMMA ") and "->" in l:
            r["range"] = l[len("GAMMA "):].strip()
        elif l.startswith("## "):
            for word, k in keys.items():
                if l[3:].startswith(word):
                    try:
                        r["counts"][k] = int(l.rsplit("(", 1)[1].rstrip(")"))
                    except (IndexError, ValueError):
                        pass
        elif l.startswith("report: "):
            r["report"] = l[len("report: "):].strip()
    r["available"] = "Already up to date." not in text and bool(r["range"]) and "applied" not in (r["report"] or "")
    return r


_MUTEX = None


def single_instance():
    """False if the app is already open (two copies could update the same folder at once)."""
    global _MUTEX
    if os.name != "nt":
        return True
    try:
        import ctypes
        k32 = ctypes.windll.kernel32
        _MUTEX = k32.CreateMutexW(None, False, "Local\\GammaStandalone.SingleInstance")
        if k32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            ctypes.windll.user32.MessageBoxW(None, "GAMMA Standalone is already open. Look for it in the taskbar.", APP, 0x40)
            return False
    except Exception:
        pass
    return True


def main():
    if len(sys.argv) > 1:
        if getattr(sys, "frozen", False):  # a windowed exe has no console to print to
            if os.name == "nt":
                import ctypes
                ctypes.windll.user32.MessageBoxW(None, "GammaStandalone.exe is the app only. For command-line use, "
                                                       "download the source and run gamma.py with Python.", APP, 0x40)
            return
        gamma.main()
        return
    sys.excepthook = lambda t, v, tb: LOG.write("crash:\n" + "".join(traceback.format_exception(t, v, tb)))
    threading.excepthook = lambda a: LOG.write("thread crash:\n" + "".join(
        traceback.format_exception(a.exc_type, a.exc_value, a.exc_traceback)))
    if not single_instance():
        return
    common.APP_MODE = True
    if os.name == "nt":
        _init = subprocess.Popen.__init__

        def quiet_init(self, *args, **kw):  # no console window flashing up for each git call
            kw.setdefault("creationflags", 0x08000000)  # CREATE_NO_WINDOW
            _init(self, *args, **kw)
        subprocess.Popen.__init__ = quiet_init
        try:  # sharp text on high-DPI screens
            import ctypes
            ctypes.windll.shcore.SetProcessDpiAwareness(1)
        except Exception:
            pass
    try:
        import tkinter as tk
        from tkinter import filedialog, messagebox, ttk
    except ImportError:
        LOG.write("tkinter missing")
        if os.name == "nt":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, "This Python has no Tkinter. Reinstall Python from python.org with "
                                                   "the default options, or use GammaStandalone.exe.", APP, 0x10)
        return
    try:
        App(tk, ttk, filedialog, messagebox).run()
    except Exception:
        LOG.write("fatal:\n" + traceback.format_exc())
        raise


if __name__ == "__main__":
    main()
