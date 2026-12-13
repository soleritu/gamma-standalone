"""Find which GAMMA version an MO2 install has, by comparing its files with GAMMA's history.

GAMMA's installer copies G.A.M.M.A/modpack_addons/<mod>/... into MO2's mods/<mod>/... and
G.A.M.M.A/modpack_patches/... into the Anomaly folder. Every commit in GAMMA's history changes
some of those files. For each commit we count how many of the install's text files (scripts and
configs: they change most often and are fast to read) equal GAMMA's version at that commit, minus
how many differ. The best-scoring commit is the install's version. Among equal scores the oldest
is chosen: an update then re-applies a few changes that are already there, which is harmless.
"""
import hashlib
import os
import subprocess

from tools.common import Fail, lp

TEXT_EXT = {".script", ".ltx", ".xml", ".txt", ".lua", ".json", ".ini"}
ADDONS = "G.A.M.M.A/modpack_addons/"
PATCHES = "G.A.M.M.A/modpack_patches/"


def _sha(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def local_hashes(path):
    """Git blob hashes of a local file, as is and with CRLF turned into LF (GAMMA stores either)."""
    try:
        with open(lp(path), "rb") as f:
            data = f.read()
    except OSError:
        return None
    a = _sha(data)
    if b"\r\n" in data:
        return {a, _sha(data.replace(b"\r\n", b"\n"))}
    return {a, _sha(data.replace(b"\n", b"\r\n"))}


def history(repo, ref):
    """[(commit, [(path, blob or None)])], oldest first, along the branch's main line."""
    r = subprocess.run(["git", "-c", "core.quotepath=off", "log", "--first-parent", "--reverse", "-m", "--raw",
                        "--no-abbrev", "--no-renames", "-z", "--format=%x01%H", ref, "--", "G.A.M.M.A/modpack_addons",
                        "G.A.M.M.A/modpack_patches"], cwd=repo, capture_output=True)
    if r.returncode:
        raise Fail("Couldn't read GAMMA's history: %s" % r.stderr.decode("utf-8", "replace").strip())
    commits = []
    for chunk in r.stdout.decode("utf-8", "replace").split("\x01")[1:]:
        parts = chunk.split("\0")
        head = parts[0].strip().split("\n")
        sha = head[0].strip()
        changes = []
        # raw entries: ":<modes> <old> <new> <status>\0<path>\0"; the first one may share the header part
        tokens = ([head[1]] if len(head) > 1 else []) + parts[1:]
        i = 0
        while i < len(tokens) - 1:
            meta = tokens[i].strip()
            if meta.startswith(":"):
                f = meta.split()
                changes.append((tokens[i + 1], None if f[4].startswith("D") else f[3]))
                i += 2
            else:
                i += 1
        commits.append((sha, changes))
    return commits


def mo2_locator(mods_dir, game_dir):
    """Where GAMMA's installer put each repo file in an MO2 install."""
    def locate(path):
        if path.startswith(ADDONS):
            return os.path.join(mods_dir, *path[len(ADDONS):].split("/"))
        if path.startswith(PATCHES):
            return os.path.join(game_dir, *path[len(PATCHES):].split("/"))
        return None
    return locate


def detect(repo, ref, locate, report=print):
    """Return (commit, matched, compared) for the install whose files locate(repo path) finds."""
    commits = history(repo, ref)
    if not commits:
        raise Fail("GAMMA's history is empty: the download of it went wrong. Try again.")
    report("Comparing your install with %d GAMMA versions..." % len(commits))
    local = {}

    def local_for(path):
        if path in local:
            return local[path]
        h = None
        if os.path.splitext(path)[1].lower() in TEXT_EXT:
            f = locate(path)
            h = local_hashes(f) if f else None
        local[path] = h
        return h

    current, score = {}, 0
    best = (None, -10 ** 9, 0, 0)  # commit, score, matched, compared
    matched = compared = 0
    for sha, changes in commits:
        for path, blob in changes:
            h = local_for(path)
            if h is None:
                current[path] = blob
                continue
            old = current.get(path)
            if old is not None:  # undo this file's old contribution
                compared -= 1
                if old in h:
                    matched -= 1
                    score -= 1
                else:
                    score += 1
            if blob is not None:
                compared += 1
                if blob in h:
                    matched += 1
                    score += 1
                else:
                    score -= 1
            current[path] = blob
        if score > best[1]:  # strictly better: on a tie the older commit stays
            best = (sha, score, matched, compared)
    if not best[0] or best[3] == 0:
        raise Fail("Couldn't find any GAMMA files in this Mod Organizer install to compare. Is GAMMA fully "
                   "installed there?")
    return best[0], best[2], best[3]
