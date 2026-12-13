"""Shared helpers and safety checks."""
import os
import re
import shutil
import stat
import subprocess
import time


class Fail(Exception):
    """A problem the user can fix: printed without a traceback."""


# Git settings for every git command this tool runs (passed in the environment, so the user's own
# config files are never changed). They make git behave the same on every PC:
GIT_SETTINGS = [
    ("safe.directory", "*"),           # folders on USB/exFAT drives or made by another account
    ("core.longpaths", "true"),        # mods have deep folders; Windows' 260-character limit
    ("core.quotepath", "false"),       # file names with non-English letters, unescaped
    ("commit.gpgsign", "false"),       # a signing setup must not block or prompt for our commits
    ("http.lowSpeedLimit", "1000"),    # a stalled download stops after a minute instead of hanging
    ("http.lowSpeedTime", "60"),
]
APP_MODE = False  # True when the app runs the commands: messages name its buttons instead of gamma.py


def howto(cli, app):
    """The next step, phrased for where the user is: the app, or the command line."""
    return app if APP_MODE else "run: python gamma.py " + cli


MIN_GIT = (2, 31)  # passing settings in the environment needs 2.31


def find_git():
    """git.exe on PATH, else a standard Git for Windows install (added to PATH for this process)."""
    if shutil.which("git"):
        return shutil.which("git")
    if os.name == "nt":
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles(x86)"),
                     os.path.join(os.environ.get("LOCALAPPDATA", ""), "Programs")):
            if not base:
                continue
            d = os.path.join(base, "Git", "cmd")
            if os.path.isfile(os.path.join(d, "git.exe")):
                os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
                return os.path.join(d, "git.exe")
    return None


def git_version():
    """(major, minor) of the installed git, or None."""
    if not find_git():
        return None
    try:
        out = subprocess.run(["git", "--version"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    m = re.search(r"(\d+)\.(\d+)", out)
    return (int(m.group(1)), int(m.group(2))) if m else None


_prepared = False


def prepare_git_env():
    """Set up the environment for git once per process: location, settings, no prompts, a name for commits."""
    global _prepared
    if _prepared or not find_git():
        return
    _prepared = True
    env = os.environ
    env["GIT_TERMINAL_PROMPT"] = "0"   # never wait for a password in an invisible console
    env["GCM_INTERACTIVE"] = "never"
    n = int(env.get("GIT_CONFIG_COUNT", "0") or 0)
    for key, value in GIT_SETTINGS:
        env["GIT_CONFIG_KEY_%d" % n] = key
        env["GIT_CONFIG_VALUE_%d" % n] = value
        n += 1
    env["GIT_CONFIG_COUNT"] = str(n)
    # Commits need a name and email. Use a neutral one when git has none set up (a fresh Git install).
    # Asked outside any repository: the user's global/system settings are what the standalone gets.
    import tempfile
    for key, part, value in (("user.name", "NAME", "GAMMA Standalone"), ("user.email", "EMAIL", "gamma-standalone@localhost")):
        try:
            r = subprocess.run(["git", "config", "--get", key], capture_output=True, text=True, timeout=20,
                               cwd=tempfile.gettempdir())
        except (OSError, subprocess.SubprocessError):
            return
        if not r.stdout.strip():
            env.setdefault("GIT_AUTHOR_" + part, value)
            env.setdefault("GIT_COMMITTER_" + part, value)


ensure_git_identity = prepare_git_env  # older name


def sevenzip():
    """Path of 7-Zip's 7z.exe (for .7z and .rar archives)."""
    for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramW6432"), os.environ.get("ProgramFiles(x86)"),
                 r"C:\Program Files", r"C:\Program Files (x86)"):
        if base and os.path.isfile(os.path.join(base, "7-Zip", "7z.exe")):
            return os.path.join(base, "7-Zip", "7z.exe")
    for name in ("7z", "7za", "7zz"):
        if shutil.which(name):
            return shutil.which(name)
    raise Fail("7-Zip not found. Install it from https://www.7-zip.org (needed for .7z and .rar archives).")


def lp(path):
    """Long-path-safe absolute path on Windows."""
    path = os.path.abspath(path)
    if os.name == "nt" and not path.startswith("\\\\?\\"):
        if path.startswith("\\\\"):  # network share: \\server\share -> \\?\UNC\server\share
            return "\\\\?\\UNC\\" + path[2:]
        return "\\\\?\\" + path
    return path


def inside(child, parent):
    child = os.path.normcase(os.path.abspath(child))
    parent = os.path.normcase(os.path.abspath(parent))
    return child == parent or child.startswith(parent.rstrip("\\/") + os.sep)


def make_writable(path):
    """Clear the read-only flag (files copied out of archives sometimes have it)."""
    try:
        mode = os.stat(path).st_mode
        if not mode & stat.S_IWRITE:
            os.chmod(path, mode | stat.S_IWRITE)
    except OSError:
        pass


def _retry_writable(func, path, _exc):
    make_writable(path)
    func(path)


def rmtree(path):
    """shutil.rmtree that also removes read-only files."""
    shutil.rmtree(path, onerror=_retry_writable)


def write_bytes(path, data):
    """Write a file safely: to a temporary name first, then swap it in (a crash never leaves half a file)."""
    tmp = "%s.tmp-%d" % (path, os.getpid())
    with open(tmp, "wb") as f:
        f.write(data)
    if os.path.exists(path):
        make_writable(path)
    for attempt in range(5):  # antivirus or the search indexer can hold a file for a moment
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == 4:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
            time.sleep(0.4 * (attempt + 1))


def write_text(path, text, newline="\n"):
    write_bytes(path, text.replace("\r\n", "\n").replace("\n", newline).encode("utf-8"))


def remove_file(path):
    make_writable(path)
    os.remove(path)


def copy_file(src, dst):
    """Copy with times, and leave the copy writable."""
    shutil.copy2(src, dst)
    make_writable(dst)


def game_running():
    """True if an Anomaly engine exe is running (files would be locked or overwritten later)."""
    if os.name != "nt":
        return False
    try:
        out = subprocess.run(["tasklist", "/fo", "csv", "/nh"], capture_output=True, text=True, timeout=20).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    return any(line.lower().startswith('"anomalydx') for line in out.splitlines())


def require_game_closed():
    if game_running():
        raise Fail("The game is running. Close it first (it locks files and rewrites settings on exit).")


def require_git():
    if not find_git():
        raise Fail("git isn't installed or not on PATH. Install Git for Windows: https://git-scm.com/download/win")
    v = git_version()
    if v and v < MIN_GIT:
        raise Fail("Git %d.%d is too old (%d.%d or newer is needed). Update Git for Windows: "
                   "https://git-scm.com/download/win" % (v + MIN_GIT))
    prepare_git_env()


def require_standalone(root):
    """root must be a standalone made by this tool."""
    if not os.path.isdir(root):
        raise Fail("Standalone folder not found: %s (use --standalone <folder>)." % root)
    if not os.path.isfile(os.path.join(root, "flatten_manifest.tsv")):
        raise Fail("%s doesn't look like a standalone built by this tool (no flatten_manifest.tsv)." % root)


def git(root, *args, check=True):
    r = subprocess.run(["git", "-C", root] + list(args), capture_output=True, text=True, encoding="utf-8", errors="replace")
    if check and r.returncode:
        raise Fail("git %s failed (exit code %s): %s" % (" ".join(args)[:300], r.returncode,
                                                        (r.stderr or r.stdout).strip() or "no message"))
    return r


def ask(question):
    """Yes/no on the console. Anything but y/yes is no."""
    try:
        return input(question + " [y/N] ").strip().lower() in ("y", "yes")
    except EOFError:
        return False
