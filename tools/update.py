"""Apply GAMMA updates from GitHub directly to the standalone (no MO2 needed).

Run through gamma.py:  python gamma.py update [--apply] [--branch main] [--to <sha>]
Data lives in <standalone>/_updater/: repo/ (blobless clone of GAMMA), state.json (last applied
commit and branch), modlist.txt (load order), cache/, backup/, conflicts/, reports/.

How it decides, per file GAMMA changed between the last applied commit (state.json) and the target:
  * GAMMA's own mods live in the repo (modpack_addons/<mod>/...); modpack_patches/... is the Anomaly base layer.
  * flatten_manifest.tsv says which mod currently supplies each game file; _updater/modlist.txt gives
    the load order (top = highest priority). A change is used only if that mod is enabled and nothing of
    higher priority overrides the file.
  * Untouched files are replaced. Files you edited get a git 3-way merge (your edit + GAMMA's change).
    If the merge is not clean, your file is kept and GAMMA's version goes to _updater/conflicts/.
  * axr_options.ltx (MCM) and appdata/user.ltx are merged key by key: new keys are added, and values
    GAMMA changed are taken only where yours still equals GAMMA's old value.
  * Changes to GAMMA's mod list are applied to _updater/modlist.txt, except where you deviate from it.
    Newly enabled mods that are not in the repo (ModDB downloads) are listed with their download page;
    install them with 'gamma.py install-moddb <archive>'. A mod GAMMA newly enables that is in the repo
    is installed whole; a mod GAMMA turns off is taken out (the next mod's copy is restored, or the file
    moves to the config's junk_dir).
  * _updater/config.json (created with defaults on first run):
      keep_settings: MCM keys (section/option) and user.ltx names GAMMA's updates must never change
      auto_commit:   files the game rewrites itself, committed before --apply (anything else uncommitted stops it)
      junk_dir:      where files of mods GAMMA turns off go (relative to the standalone)
      known_log_errors: parts of log lines that check-log should not report
Nothing is deleted or overwritten without a backup in _updater/backup/<target>/.
"""
import bisect, datetime, hashlib, json, os, re, shutil, subprocess, tempfile, time, urllib.error, urllib.parse, urllib.request
from concurrent.futures import ThreadPoolExecutor

from tools import download as D
from tools.common import Fail, copy_file, howto, lp, remove_file, require_game_closed, rmtree, write_bytes, write_text

BS = chr(92)
ROOT = UPD = REPO = CACHE = STATE = MODLIST = MANIFEST = VARIANTS = None
KEEP = set()


def configure(root):
    """Point the updater at a standalone folder."""
    global ROOT, UPD, REPO, CACHE, STATE, MODLIST, MANIFEST, VARIANTS
    ROOT = os.path.abspath(root)
    UPD = os.path.join(ROOT, "_updater")
    REPO = os.path.join(UPD, "repo")
    CACHE = os.path.join(UPD, "cache")
    STATE = os.path.join(UPD, "state.json")
    MODLIST = os.path.join(UPD, "modlist.txt")
    MANIFEST = os.path.join(ROOT, "flatten_manifest.tsv")
    VARIANTS = os.path.join(ROOT, "_personal", "variants")
GH = "Grokitach/Stalker_GAMMA"
BASE_LAYER = "<Anomaly base>"
DEPLOYED = {"gamedata", "bin", "appdata", "db"}
MCM_MOD = "G.A.M.M.A. MCM values - Rename to keep your personal changes"
MCM_REL = "gamedata/configs/axr_options.ltx"
USER_LTX_REL = "appdata/user.ltx"
TEXT_EXT = {".script", ".ltx", ".xml", ".txt", ".lua", ".json", ".ini", ".ppe", ".seq", ".ui"}
MAKER = "G.A.M.M.A/modpack_data/modpack_maker_list.txt"
DEFAULT_CONFIG = {
    "keep_settings": [],
    "auto_commit": ["gamedata/configs/axr_options.ltx"],
    "junk_dir": "_updater/removed",
    "known_log_errors": [],
    "keep_mods": [],
    "keep_backups": 10,
}
KEEP_REPORTS = 60


def pending_path():
    return os.path.join(UPD, "moddb_pending.json")


def read_pending():
    try:
        with open(pending_path(), encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_pending(d):
    write_text(pending_path(), json.dumps(d, indent=2))


def read_moddb_files():
    """What each ModDB install shipped: {mod: {"md5": archive md5, "files": [lowercase paths]}}."""
    try:
        with open(os.path.join(UPD, "moddb_files.json"), encoding="utf-8") as f:
            d = json.load(f)
        return {k: v for k, v in d.items() if isinstance(v, dict)} if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def write_moddb_files(d):
    write_text(os.path.join(UPD, "moddb_files.json"), json.dumps(d, indent=1))


TOOL_COMMITS = ("Baseline", "Rebuild from MO2", "GAMMA update ", "Install ")


def user_edits():
    """Files whose last commit isn't one of this tool's: {lowercase path: (path, tool commit before it or None)}."""
    log = git("log", "--format=%x01%H%x02%s", "--name-only", "-z", cwd=ROOT).stdout.decode("utf-8", "replace")
    out, done = {}, set()
    entries = log.split("\x01")[1:]
    for i, e in enumerate(entries):
        head, _, names = e.partition("\0")
        sha, _, subject = head.partition("\x02")
        tool = subject.startswith(TOOL_COMMITS) or i == len(entries) - 1
        for n in names.split("\0"):
            n = n.strip("\n")
            k = n.lower()
            if not n or k in done:
                continue
            if tool:
                done.add(k)
                if k in out:
                    out[k] = (out[k][0], sha)
            else:
                out.setdefault(k, (n, None))
    return out


def edit_base(edits, rel):
    """(True, the version before the user's edits or None) for a file the user changed, else (False, None)."""
    e = edits.get(rel.replace(BS, "/").lower())
    if not e:
        return False, None
    if not e[1]:
        return True, None
    r = git("show", "%s:%s" % (e[1], e[0]), cwd=ROOT, check=False)
    if r.returncode:
        return True, None
    try:
        with open(lp(os.path.join(ROOT, rel)), "rb") as f:
            now = f.read()
    except OSError:
        return False, None
    if now.replace(b"\r\n", b"\n") == r.stdout.replace(b"\r\n", b"\n"):
        return False, None  # changed and changed back
    return True, r.stdout


def load_config():
    """<standalone>/_updater/config.json, written with the defaults when missing."""
    p = os.path.join(UPD, "config.json")
    cfg = dict(DEFAULT_CONFIG)
    if os.path.isfile(p):
        try:
            with open(p, encoding="utf-8-sig") as f:
                user = json.load(f)
        except ValueError as ex:
            raise Fail("%s is not valid JSON: %s. Fix it, or delete it to get the defaults back." % (p, ex))
        if not isinstance(user, dict):
            raise Fail("%s should hold settings like {\"keep_settings\": []}. Fix it, or delete it to get the "
                       "defaults back." % p)
        cfg.update(user)
    else:
        os.makedirs(UPD, exist_ok=True)
        write_text(p, json.dumps(cfg, indent=2))
    for k in ("keep_settings", "auto_commit", "known_log_errors", "keep_mods"):
        if not isinstance(cfg.get(k), list):
            raise Fail("In %s, %s must be a list, like [\"a\", \"b\"]." % (p, k))
    return cfg


def norm_name(n):
    return " ".join(n.lower().replace("-", " ").split())


def maker_entries(text, modnames):
    """GAMMA's download list -> {mod name as in our mod list: (url, [option folders], page)}.

    Line N of modpack_maker_list.txt is mod N ("N- <name> - <author>"); names are matched loosely
    (case, spaces) because GAMMA's mod list spells some differently.
    """
    by_norm = {norm_name(n): n for n in modnames}
    out = {}
    rows = text.replace("\r", "").split("\n")
    placeholder = rows[1].split("\t")[0] if len(rows) > 1 else None  # retired mods point at mod 2's download
    for i, l in enumerate(rows, 1):
        f = l.split("\t")
        if len(f) < 4 or not f[0].startswith("http") or (i != 2 and f[0] == placeholder):
            continue
        name = "%d- %s - %s" % (i, f[3].strip(), f[2].strip().lstrip("-").strip())
        real = by_norm.get(norm_name(name))
        if not real:
            num = [n for n in modnames if n.startswith("%d- " % i) or n.startswith("%d-" % i)]
            real = num[0] if len(num) == 1 else name
        opts = [o for o in f[1].split(":") if o.strip() and o.strip() != "0"]
        out[real] = (f[0].strip(), opts, f[4].strip() if len(f) > 4 else "")
    return out


def read_variants():
    """Optional variant sets in _personal/variants/<group>/<variant>/ (swappable file sets, e.g. fonts).

    For each file of a group's stock variant (what GAMMA ships): gamedata path (lowercase) ->
    (stock copy to compare against, every copy to write GAMMA's update to). The live gamedata file
    is written only when it holds the stock version: the group is on its stock variant, or the
    active variant borrowed that file from stock (filled.txt).
    """
    vmap = {}
    if not os.path.isdir(VARIANTS):
        return vmap

    def lines(path):
        try:
            return [l.strip() for l in open(path, encoding="utf-8") if l.strip()]
        except OSError:
            return []

    for g in os.listdir(VARIANTS):
        gd = os.path.join(VARIANTS, g)
        stock = (lines(os.path.join(gd, "stock.txt")) or [None])[0]
        inst = (lines(os.path.join(gd, "installed.txt")) or [stock])[0]
        if not stock:
            continue
        names = [v for v in os.listdir(gd) if os.path.isdir(os.path.join(gd, v))]
        filled = {v: {x.lower() for x in lines(os.path.join(gd, v, "filled.txt"))} for v in names}
        for r in lines(os.path.join(gd, stock, "files.txt")):
            rel = "gamedata" + BS + r
            stock_copy = os.path.join("_personal", "variants", g, stock, r)
            copies = [stock_copy] + [os.path.join("_personal", "variants", g, v, r)
                                     for v in names if v != stock and r.lower() in filled[v]]
            if inst == stock or r.lower() in filled.get(inst, ()):
                copies.append(rel)
            vmap[rel.lower()] = (stock_copy, copies)
    return vmap


def git(*args, cwd=None, check=True):
    r = subprocess.run(["git", "-c", "core.quotepath=off", *args], cwd=cwd or REPO, capture_output=True)
    if check and r.returncode != 0:
        msg = (r.stderr or r.stdout).decode("utf-8", "replace").strip() or "no message"
        shown = " ".join(args) if len(" ".join(args)) < 300 else " ".join(args)[:300] + " ..."
        raise Fail("git %s failed (exit code %s): %s" % (shown, r.returncode, msg))
    return r


def blob_sha(data):
    return hashlib.sha1(b"blob %d\0" % len(data) + data).hexdigest()


def is_text(rel, data):
    return os.path.splitext(rel)[1].lower() in TEXT_EXT and b"\0" not in data[:8000]


def norm(rel, data):
    """Content as git stores it (LF) for text files, so CRLF copies compare equal."""
    return data.replace(b"\r\n", b"\n") if is_text(rel, data) else data


def local_sha(rel, path):
    return blob_sha(norm(rel, open(lp(path), "rb").read()))


def tree(ref):
    out = git("ls-tree", "-r", "-z", ref, "--", "G.A.M.M.A").stdout.decode("utf-8")
    t = {}
    for ent in out.split("\0"):
        if ent:
            meta, p = ent.split("\t", 1)
            t[p] = meta.split()[2]
    return t


def fetch_blob(commit, path, sha):
    """Download one file from GitHub (raw), verified against its git blob hash, cached by hash."""
    c = os.path.join(CACHE, sha[:2], sha)
    if os.path.exists(lp(c)):
        return open(lp(c), "rb").read()
    url = "https://raw.githubusercontent.com/%s/%s/%s" % (GH, commit, urllib.parse.quote(path))
    err = None
    for attempt in range(5):
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "gamma-standalone"}), timeout=120) as r:
                data = r.read()
            break
        except urllib.error.HTTPError as e:
            err = "HTTP %s" % e.code
            if e.code == 404:
                break
        except Exception as e:  # network hiccup: wait a little, retry
            err = e
        time.sleep(1.5 * (attempt + 1))
    else:
        data = None
    if data is None:
        raise Fail("Couldn't download %s from GitHub (%s). Check your internet connection and try again." % (path, err))
    if blob_sha(data) != sha:
        raise Fail("A file downloaded from GitHub didn't match GAMMA's version (%s). Try again; if it keeps "
                   "happening, report it." % path)
    os.makedirs(os.path.dirname(lp(c)), exist_ok=True)
    write_bytes(lp(c), data)
    return data


def check_github():
    """Fail clearly when github.com can't be reached."""
    try:
        r = subprocess.run(["git", "ls-remote", "--heads", "https://github.com/%s.git" % GH], capture_output=True,
                           text=True, timeout=90)
        ok = r.returncode == 0
        why = (r.stderr or "").strip().splitlines()[-1:] or ["no answer"]
    except subprocess.TimeoutExpired:
        ok, why = False, ["no answer within 90 s"]
    if not ok:
        raise Fail("Couldn't reach github.com (%s). The tool needs it to read GAMMA's history. Check your internet "
                   "connection, VPN or firewall, then try again." % why[0])


# ---------------------------------------------------------------- mod list / manifest

def read_modlist(text):
    rows = []
    for line in text.splitlines():
        line = line.strip()
        if line and line[0] in "+-*":
            rows.append([line[0], line[1:].strip()])
    return rows


def write_modlist(rows):
    write_text(MODLIST, "# This file was automatically generated by Mod Organizer.\n" +
               "".join(s + n + "\n" for s, n in rows), "\r\n")


def merge_modlist(ours, old_up, new_up, report):
    """Apply GAMMA's mod-list changes to ours, keeping the user's own deviations."""
    old_s = {n: s for s, n in old_up}
    ours_s = {n: s for s, n in ours}
    new_names = [n for _, n in new_up]
    for s, n in new_up:
        if n in ours_s:
            if old_s.get(n) != s and ours_s[n] == old_s.get(n):
                for r in ours:
                    if r[1] == n:
                        r[0] = s
                report["modlist"].append("%s %s" % ("enabled" if s == "+" else "disabled", n))
                report["_on" if s == "+" else "_off"].append(n)
            elif old_s.get(n) != s:
                report["modlist"].append("kept your choice %s%s (GAMMA now %s)" % (ours_s[n], n, s))
        else:
            # new mod: insert after its nearest upstream predecessor that we have
            i = new_names.index(n)
            pos = 0
            for prev in reversed(new_names[:i]):
                idx = next((k for k, r in enumerate(ours) if r[1] == prev), None)
                if idx is not None:
                    pos = idx + 1
                    break
            ours.insert(pos, [s, n])
            ours_s[n] = s
            if not n.endswith("_separator"):
                report["modlist"].append("new mod %s%s" % (s, n))
                if s == "+":
                    report["_on"].append(n)
    return ours


def follow_list(ours, old_up, new_up, keep, report):
    """Mods GAMMA dropped from its list are turned off (its installer does the same); mods it moved are moved.

    Returns the names that moved.
    """
    old_names, new_names = list(dict.fromkeys(n for _, n in old_up)), list(dict.fromkeys(n for _, n in new_up))
    new_set = set(new_names)
    for r in ours:
        if r[0] == "+" and r[1] not in new_set and r[1] in old_names and not r[1].endswith("_separator"):
            if r[1] in keep:
                report["modlist"].append("removed from GAMMA's list, kept (keep_mods): " + r[1])
                continue
            r[0] = "-"
            report["modlist"].append("removed from GAMMA's list, turned off: " + r[1])
            report["_off"].append(r[1])
    # the mods that moved: everything outside the longest run that kept its order
    have = {n for _, n in ours}
    pos = {n: i for i, n in enumerate(new_names)}
    seq = [n for n in old_names if n in pos and n in have]
    tails, tail_at, prev = [], [], {}
    for n in seq:
        k = bisect.bisect_left(tails, pos[n])
        prev[n] = tail_at[k - 1] if k else None
        tails[k:k + 1] = [pos[n]]
        tail_at[k:k + 1] = [n]
    stay, n = set(), tail_at[-1] if tail_at else None
    while n is not None:
        stay.add(n)
        n = prev[n]
    moved = []
    for n in sorted((n for n in seq if n not in stay), key=pos.get):
        at = next(i for i, r in enumerate(ours) if r[1] == n)
        row = ours.pop(at)
        names = {r[1]: i for i, r in reversed(list(enumerate(ours)))}
        to = next((names[x] + 1 for x in reversed(new_names[:pos[n]]) if x in names), 0)
        ours.insert(to, row)
        if to != at and not n.endswith("_separator"):
            moved.append(n)
            report["modlist"].append("moved %s (now %s priority)" % (n, "higher" if to < at else "lower"))
    return moved


def first_update_base():
    """The GAMMA commit of this standalone's first update, from its git log (None if it was never updated)."""
    subjects = git("log", "--reverse", "--format=%s", cwd=ROOT).stdout.decode("utf-8", "replace").splitlines()
    for x in subjects:
        m = re.match(r"GAMMA update \S+ ([0-9a-f]{7,40}) -> ", x)
        if m:
            r = git("rev-parse", "--verify", "-q", m.group(1) + "^{commit}", check=False)
            return r.stdout.decode().strip() if r.returncode == 0 else None
    return None


def newer_on_moddb(ours, makers):
    """Mods this tool installed from ModDB whose file there has been replaced since (GAMMA's launcher checks this too)."""
    pend, out = read_pending(), []
    enabled = {n for s, n in ours if s == "+"}
    for name, rec in read_moddb_files().items():
        page = makers.get(name, ("", [], ""))[2]
        if not rec.get("md5") or name not in enabled or name in pend or not page:
            continue
        try:
            info = D.moddb_info(page)
        except Exception as ex:  # ModDB down or asking for a browser check: not a reason to stop an update
            print("(couldn't check ModDB for a newer %s: %s)" % (name, str(ex).splitlines()[0][:120]))
            continue
        if info.get("md5") and info["md5"].lower() != rec["md5"].lower():
            out.append(name)
    return out


def read_manifest():
    raw = open(MANIFEST, "rb").read().decode("utf-8")
    m = {}
    for line in raw.splitlines():
        if "\t" in line:
            rel, owner = line.split("\t", 1)
            m[rel.lower()] = [rel, owner]
    return m


def write_manifest(m):
    write_text(MANIFEST, "".join("%s\t%s\n" % (rel, owner) for rel, owner in m.values()), "\r\n")


# ---------------------------------------------------------------- key-value merges (MCM, user.ltx)

def section(s):
    """'[name]' -> 'name' (tolerates a missing ']')."""
    return s[1:s.index("]")] if "]" in s else s[1:]


def merge_axr(old, new, mine, report):
    def parse(text):
        sec, d = None, {}
        for l in text.splitlines():
            s = l.strip()
            if s.startswith("["):
                sec = section(s)
            elif "=" in s and not s.startswith(";"):
                k, v = s.split("=", 1)
                d[(sec, k.strip())] = v.strip()
        return d
    O, N = parse(old), parse(new)
    nl = "\r\n" if "\r\n" in mine else "\n"
    lines = mine.split(nl)
    sec, idx, secend = None, {}, {}
    for i, l in enumerate(lines):
        s = l.strip()
        if s.startswith("["):
            sec = section(s)
            continue
        if "=" in s:
            idx[(sec, s.split("=", 1)[0].strip())] = i
        if s:
            secend[sec] = i
    inserts = {}
    for (sc, k), v in N.items():
        if (sc, k) in idx:
            i = idx[(sc, k)]
            cur = lines[i].split("=", 1)[1].strip()
            if (sc, k) in O and O[(sc, k)] != v:
                if k in KEEP and cur != v:
                    report["settings"].append("MCM %s: kept yours (%s, in keep_settings.txt); GAMMA changed %s -> %s" % (k, cur, O[(sc, k)], v))
                elif cur == O[(sc, k)]:
                    lines[i] = lines[i].split("=", 1)[0] + "= " + v
                    report["settings"].append("MCM %s: %s -> %s" % (k, cur, v))
                elif cur != v:
                    report["settings"].append("MCM %s: kept yours (%s); GAMMA changed %s -> %s" % (k, cur, O[(sc, k)], v))
        elif (sc, k) not in O and sc in secend:
            inserts.setdefault(secend[sc], []).append("        %s = %s" % (k, v))
            report["settings"].append("MCM new %s = %s" % (k, v))
    for i in sorted(inserts, reverse=True):
        lines[i + 1:i + 1] = inserts[i]
    return nl.join(lines)


def merge_user_ltx(old, new, mine, report):
    def parse(text):
        d = {}
        for l in text.splitlines():
            s = l.strip()
            if s and not s.startswith(("bind", "unbindall", ";")):
                p = s.split(None, 1)
                d[p[0]] = p[1] if len(p) > 1 else ""
        return d
    O, N, M = parse(old), parse(new), parse(mine)
    nl = "\r\n" if "\r\n" in mine else "\n"
    lines = mine.rstrip("\r\n").split(nl)
    for k, v in N.items():
        if k not in M and k not in O:
            lines.append(("%s %s" % (k, v)).strip())
            report["settings"].append("user.ltx new %s %s" % (k, v))
        elif k in M and k in O and O[k] != v:
            if k in KEEP and M[k] != v:
                report["settings"].append("user.ltx %s: kept yours (%s, in keep_settings.txt); GAMMA changed %s -> %s" % (k, M[k], O[k], v))
            elif M[k] == O[k]:
                lines = [("%s %s" % (k, v)).strip() if (l.split(None, 1) or [""])[0] == k else l for l in lines]
                report["settings"].append("user.ltx %s: %s -> %s" % (k, M[k], v))
            elif M[k] != v:
                report["settings"].append("user.ltx %s: kept yours (%s); GAMMA changed %s -> %s" % (k, M[k], O[k], v))
    return nl.join(lines) + nl


def merge3(rel, mine, base, theirs):
    """git merge-file on LF text; returns (merged_bytes or None if conflicts)."""
    crlf = b"\r\n" in mine
    with tempfile.TemporaryDirectory() as td:
        ps = []
        for name, data in (("mine", mine), ("base", base), ("theirs", theirs)):
            p = os.path.join(td, name)
            open(p, "wb").write(data.replace(b"\r\n", b"\n"))
            ps.append(p)
        r = subprocess.run(["git", "merge-file", "-p", *ps], capture_output=True)
    if r.returncode != 0:
        return None
    out = r.stdout
    return out.replace(b"\n", b"\r\n") if crlf else out


# ---------------------------------------------------------------- main

def commit_settings():
    """Commit the files the game rewrites by itself; stop on any other uncommitted change."""
    out = git("status", "--porcelain=v1", "-z", "--untracked-files=no", cwd=ROOT).stdout.decode("utf-8")
    paths = [e[3:] for e in out.split("\0") if len(e) > 3]
    if not paths:
        return
    auto = {a.replace(BS, "/").lower() for a in load_config()["auto_commit"]}
    other = [p for p in paths if p.lower() not in auto]
    if other:
        raise Fail("The standalone has uncommitted changes:\n  %s\nCommit them first (git add <file>, never add -A), "
                   "so this update is one clean commit." % "\n  ".join(other[:15]))
    git("add", "--", *paths, cwd=ROOT)
    git("commit", "-q", "--no-verify", "-m", "Settings before GAMMA update (written by the game)", cwd=ROOT)
    print("committed the game's settings files first:", ", ".join(paths))


def init(root, base, branch, modlist_src):
    """Set up <standalone>/_updater: GAMMA clone, state.json, modlist.txt. Keeps what's already there."""
    configure(root)
    os.makedirs(UPD, exist_ok=True)
    if not os.path.exists(MODLIST):
        shutil.copy2(modlist_src, MODLIST)
    if not os.path.exists(STATE):
        write_text(STATE, json.dumps({"base": base, "branch": branch}, indent=2))
    cfg_src = os.path.join(os.path.dirname(os.path.abspath(modlist_src)), "updater_config.json")
    if os.path.isfile(cfg_src) and not os.path.exists(os.path.join(UPD, "config.json")):
        shutil.copy2(cfg_src, os.path.join(UPD, "config.json"))
    if not os.path.isdir(os.path.join(REPO, ".git")):
        print("Cloning GAMMA's repo (history only, no files; a few MB)...")
        r = subprocess.run(["git", "clone", "-q", "--filter=blob:none", "--no-checkout",
                            "https://github.com/%s.git" % GH, REPO], capture_output=True, text=True)
        if r.returncode:
            try:
                rmtree(REPO)
            except OSError:
                pass
            print("WARNING: couldn't clone GAMMA's repo (%s). Checking for updates will try again." % r.stderr.strip())


def run(root, apply=False, branch=None, to=None):
    configure(root)
    if not os.path.isfile(STATE) or not os.path.isfile(MODLIST):
        raise Fail("The updater isn't set up in %s. Make the standalone with this tool first (%s)." % (root, howto("build", "Make a new one")))
    if not os.path.isdir(os.path.join(REPO, ".git")):
        init(root, None, None, MODLIST)
        if not os.path.isdir(os.path.join(REPO, ".git")):
            raise Fail("No copy of GAMMA's repo and github.com isn't reachable. Try again later.")
    try:
        with open(STATE, encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError
    except ValueError:
        raise Fail("%s is damaged. It should look like {\"base\": \"<commit sha>\", \"branch\": \"dev2\"}." % STATE)
    if not state.get("base"):
        raise Fail("%s has no base commit: set \"base\" to the GAMMA commit the standalone was built from." % STATE)
    branch = branch or state.get("branch", "dev2")
    fetched = False
    for attempt in range(3):  # github.com is sometimes unreachable here; raw downloads are separate
        r = git("fetch", "-q", "--filter=blob:none", "origin", "+refs/heads/%s:refs/remotes/origin/%s" % (branch, branch), check=False)
        if r.returncode == 0:
            fetched = True
            break
    else:
        print("WARNING: could not reach github.com; using the last fetched state of %s." % branch)
    base = state["base"]
    if git("cat-file", "-e", base + "^{commit}", check=False).returncode:
        raise Fail("The base commit in state.json (%s) isn't in GAMMA's repo. Check it on github.com/%s." % (base, GH))
    r = git("rev-parse", "--verify", "-q", (to or "origin/" + branch) + "^{commit}", check=False)
    if r.returncode:
        if not fetched and not to:
            raise Fail("Couldn't reach github.com to check GAMMA's %s branch. Check your internet connection and try again." % branch)
        raise Fail("Unknown GAMMA %s: %s" % ("commit" if to else "branch", to or branch))
    target = r.stdout.decode().strip()
    if base != target and git("merge-base", "--is-ancestor", base, target, check=False).returncode:
        raise Fail("%s isn't newer than the current base %s. Going back isn't supported; use git revert in the standalone." % (target[:8], base[:8]))
    print("GAMMA %s: %s -> %s" % (branch, base[:8], target[:8]))
    # versions before 1.0.1 didn't follow every kind of change to GAMMA's lists: go over them once, from the first update
    lists_base = base
    if not state.get("lists"):
        first = first_update_base()
        if first and git("merge-base", "--is-ancestor", first, base, check=False).returncode == 0:
            lists_base = first

    global KEEP
    cfg = load_config()
    KEEP = set(cfg["keep_settings"])
    if apply:
        require_game_closed()
        if base != target:
            commit_settings()

    old_t, new_t = tree(base), tree(target)
    changed = git("diff", "-z", "--name-status", "--no-renames", base, target, "--", "G.A.M.M.A").stdout.decode("utf-8").split("\0")
    changes = [(changed[i], changed[i + 1]) for i in range(0, len(changed) - 1, 2) if changed[i]]

    report = {k: [] for k in ("updated", "added", "merged", "deleted", "restored", "conflict", "kept", "skipped",
                              "settings", "modlist", "turned_off", "moddb", "info", "_on", "_off")}

    # 1. mod list
    ours = read_modlist(open(MODLIST, encoding="utf-8-sig").read())
    ML = "G.A.M.M.A/modpack_data/modlist.txt"
    if any(p == ML for _, p in changes):
        old_up = read_modlist(fetch_blob(base, ML, old_t[ML]).decode("utf-8", "replace"))
        new_up = read_modlist(fetch_blob(target, ML, new_t[ML]).decode("utf-8", "replace"))
        ours = merge_modlist(ours, old_up, new_up, report)
    lists_t = old_t if lists_base == base else tree(lists_base)
    moved = []
    if ML in lists_t and ML in new_t and lists_t[ML] != new_t[ML]:
        moved = follow_list(ours, read_modlist(fetch_blob(lists_base, ML, lists_t[ML]).decode("utf-8", "replace")),
                            read_modlist(fetch_blob(target, ML, new_t[ML]).decode("utf-8", "replace")),
                            set(cfg["keep_mods"]), report)
    prio = {n: i for i, (s, n) in enumerate(ours)}
    enabled = {n for s, n in ours if s == "+"}
    prio[BASE_LAYER] = 10 ** 9
    repo_mods = {p.split("/")[2] for p in new_t if p.startswith("G.A.M.M.A/modpack_addons/")}
    installed_mods = {o for _, o in read_manifest().values()}
    makers = {}
    if MAKER in new_t:
        makers = maker_entries(fetch_blob(target, MAKER, new_t[MAKER]).decode("utf-8", "replace"), [n for _, n in ours])
    new_pending = {}
    for name in report["_on"]:
        # many mods are on ModDB with a few files replaced by GAMMA's repo: those need the download too
        if (name not in repo_mods or name in makers) and name not in installed_mods:
            page = makers.get(name, ("", [], ""))
            new_pending[name] = page[2] or page[0]
            report["moddb"].append("%s: %s" % (name, page[2] or page[0] or "not in GAMMA's download list"))

    def reinstall(name, why):
        """List a ModDB mod to download and install again."""
        if name not in new_pending and name in makers and name in enabled:
            new_pending[name] = makers[name][2] or makers[name][0]
            report["moddb"].append("%s: %s (%s)" % (name, new_pending[name], why))

    # same mod, but GAMMA changed its download or which folders to install
    if MAKER in lists_t and MAKER in new_t and lists_t[MAKER] != new_t[MAKER]:
        before = maker_entries(fetch_blob(lists_base, MAKER, lists_t[MAKER]).decode("utf-8", "replace"), [n for _, n in ours])
        for name, entry in makers.items():
            if name in before and before[name][:2] != entry[:2]:
                reinstall(name, "GAMMA changed how it is installed")
    for name in newer_on_moddb(ours, makers):
        reinstall(name, "newer file on ModDB")
    if not state.get("lists") and (new_pending or report["_off"]):
        # older versions didn't record what a ModDB mod shipped, so files other mods covered may be missing: do those again
        known = read_moddb_files()
        for x in git("log", "--format=%s", cwd=ROOT).stdout.decode("utf-8", "replace").splitlines():
            m = re.match(r"Install (.+) \([^()]*\)$", x)
            if m and m.group(1) not in known:
                reinstall(m.group(1), "so files other mods covered are put in place")
    shipped = {n: set(r.get("files", ())) for n, r in read_moddb_files().items() if n in enabled}

    def uncovered(key, owner):
        """A file changed hands: ModDB mods that also ship it and now rank above its new owner must be installed again."""
        for n, files in shipped.items():
            if key in files and n != owner and prio.get(n, 10 ** 8) < prio.get(owner, 10 ** 9 + 1):
                reinstall(n, "a file of it is no longer covered by another mod")
    # a mod GAMMA turned on that ships in its repo: install all its files, not only the changed ones
    seen = {p for _, p in changes}
    for name in report["_on"]:
        if name in repo_mods:
            pre = "G.A.M.M.A/modpack_addons/%s/" % name
            changes += [("A", p) for p in new_t if p.startswith(pre) and p not in seen]

    # 2. files
    man = read_manifest()
    plan = []  # (kind, rel, layer, path_new, path_old)
    for st, p in changes:
        parts = p.split("/")
        if len(parts) < 3:
            continue
        if parts[1] == "modpack_addons" and len(parts) > 3:
            layer, rel_parts = parts[2], parts[3:]
        elif parts[1] == "modpack_patches":
            layer, rel_parts = BASE_LAYER, parts[2:]
        else:
            continue
        if rel_parts[0].lower() not in DEPLOYED:
            continue  # readmes, fomod, images: MO2 never deployed these either
        rel = BS.join(rel_parts)
        relu = "/".join(rel_parts)
        if layer == MCM_MOD and relu == MCM_REL:
            plan.append(("mcm", rel, layer, p, p))
            continue
        if layer == BASE_LAYER and relu == USER_LTX_REL:
            plan.append(("userltx", rel, layer, p, p))
            continue
        if layer != BASE_LAYER and layer not in enabled:
            report["skipped"].append("%s (mod off: %s)" % (rel, layer))
            continue
        owner = man.get(rel.lower(), [None, None])[1]
        if owner and owner != layer and prio.get(owner, 10 ** 8) < prio.get(layer, 10 ** 8):
            report["skipped"].append("%s (overridden by %s)" % (rel, owner))
            continue
        plan.append(("D" if st == "D" else "AM", rel, layer, p, p))

    # download everything the plan needs (new versions, and old versions for merges)
    need = []
    for kind, rel, layer, p, _ in plan:
        if kind != "D" and p in new_t:
            need.append((target, p, new_t[p]))
        if p in old_t:
            need.append((base, p, old_t[p]))
    with ThreadPoolExecutor(12) as ex:
        list(ex.map(lambda t: fetch_blob(*t), need))
    print("downloaded/verified %d files" % len(need))

    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    BK = os.path.join(UPD, "backup", "%s_%s" % (stamp, target[:8]))
    CF = os.path.join(UPD, "conflicts", target[:8])
    writes = []  # (rel, bytes or None for delete)

    vmap = read_variants()
    for kind, rel, layer, p, _ in plan:
        dst = os.path.join(ROOT, rel)
        if rel.lower() in vmap:  # file of a variant set: compare with the stock copy
            dst = os.path.join(ROOT, vmap[rel.lower()][0])
            report["info"].append("%s: file of a variant set, update goes to its stock copy" % rel)
        exists = os.path.exists(lp(dst))
        old = fetch_blob(base, p, old_t[p]) if p in old_t else None
        if kind in ("mcm", "userltx"):
            if not exists or old is None or p not in new_t:
                report["info"].append("%s: nothing to merge" % rel)
                continue
            new = fetch_blob(target, p, new_t[p])
            # surrogateescape: a file with non-UTF-8 bytes is written back byte for byte
            mine = open(lp(dst), "rb").read().decode("utf-8", "surrogateescape")
            fn = merge_axr if kind == "mcm" else merge_user_ltx
            out = fn(old.decode("utf-8", "replace"), new.decode("utf-8", "replace"), mine, report)
            if out != mine:
                writes.append((rel, out.encode("utf-8", "surrogateescape")))
            continue
        owner = man.get(rel.lower(), [None, None])[1]
        if kind == "D":
            if owner != layer or not exists:
                continue
            if old is not None and local_sha(rel, dst) != old_t[p]:
                report["kept"].append("%s (GAMMA deleted it, but you changed it)" % rel)
                continue
            # next provider among GAMMA's own mods still shipping this file
            cands = [m for m in repo_mods if m != layer and m in enabled and
                     "G.A.M.M.A/modpack_addons/%s/%s" % (m, rel.replace(BS, "/")) in new_t]
            if cands:
                m = min(cands, key=lambda x: prio.get(x, 10 ** 8))
                q = "G.A.M.M.A/modpack_addons/%s/%s" % (m, rel.replace(BS, "/"))
                writes.append((rel, fetch_blob(target, q, new_t[q])))
                man[rel.lower()] = [rel, m]
                report["restored"].append("%s (now from %s)" % (rel, m))
            else:
                writes.append((rel, None))
                man.pop(rel.lower(), None)
                report["deleted"].append(rel + ("" if layer == BASE_LAYER else "  [if a ModDB mod also had this file, reinstall it]"))
            uncovered(rel.lower(), man.get(rel.lower(), [None, None])[1])
            continue
        new = fetch_blob(target, p, new_t[p])
        if not exists:
            writes.append((rel, new))
            man[rel.lower()] = [rel, layer]
            report["added"].append(rel)
            continue
        cur = open(lp(dst), "rb").read()
        if blob_sha(norm(rel, cur)) == new_t[p]:
            man[rel.lower()] = [rel, layer]
            continue
        untouched = old is not None and blob_sha(norm(rel, cur)) == old_t[p]
        if owner != layer or untouched or old is None:  # old is None: GAMMA (re)added its own file
            if is_text(rel, cur) and b"\r\n" in cur and b"\r\n" not in new:
                new = new.replace(b"\n", b"\r\n")
            writes.append((rel, new))
            man[rel.lower()] = [rel, layer]
            report["updated"].append(rel)
            continue
        # owner == layer and the user changed the file
        if old is not None and is_text(rel, cur):
            merged = merge3(rel, cur, old, new)
            if merged is not None:
                writes.append((rel, merged))
                report["merged"].append(rel)
                continue
        report["conflict"].append(rel)
        writes.append(("@conflict@" + rel, new))

    # mods GAMMA turned off: restore the next mod's copy of each file, or move the file out
    moves = []  # (rel, destination in the junk folder)
    junk = os.path.normpath(os.path.join(ROOT, cfg["junk_dir"]))
    low = {p.lower(): p for p in new_t}
    for name in report["_off"]:
        for key, (rel, owner) in list(man.items()):
            if owner != name:
                continue
            if key in vmap:
                report["info"].append("%s: file of a variant set, from turned-off mod %s, left as is" % (rel, name))
                continue
            relu = rel.replace(BS, "/").lower()
            cands = [m for m in repo_mods if m != name and m in enabled and
                     ("g.a.m.m.a/modpack_addons/%s/%s" % (m, relu)).lower() in low]
            m = q = None
            if cands:
                m = min(cands, key=lambda x: prio.get(x, 10 ** 8))
                q = low[("g.a.m.m.a/modpack_addons/%s/%s" % (m, relu)).lower()]
            elif "g.a.m.m.a/modpack_patches/" + relu in low:
                m, q = BASE_LAYER, low["g.a.m.m.a/modpack_patches/" + relu]
            if q:
                writes.append((rel, fetch_blob(target, q, new_t[q])))
                man[key] = [rel, m]
                report["turned_off"].append("%s (now from %s)" % (rel, m))
            else:
                man.pop(key)
                if os.path.exists(lp(os.path.join(ROOT, rel))):
                    moves.append((rel, os.path.join(junk, name, rel)))
                    report["turned_off"].append("%s (moved to %s; if a ModDB mod also had it, reinstall that mod)" % (rel, cfg["junk_dir"]))
            uncovered(key, m)

    # mods GAMMA moved: a file now belongs to the highest mod that ships it
    if moved:
        ships = {}
        for p in new_t:
            parts = p.split("/", 3)
            if len(parts) == 4 and parts[1] == "modpack_addons" and parts[2] in enabled:
                ships.setdefault(parts[3].replace("/", BS).lower(), []).append((prio.get(parts[2], 10 ** 8), parts[2], p))
        edits = user_edits()
        for key, (rel, owner) in list(man.items()):
            if key in vmap or key.replace(BS, "/") in (MCM_REL, USER_LTX_REL):
                continue
            if owner not in moved and not any(m in moved for _, m, _ in ships.get(key, ())):
                continue
            best = min(ships.get(key, [(10 ** 9, None, None)]))
            if best[1] and best[1] != owner and best[0] < prio.get(owner, 10 ** 8):
                if edit_base(edits, rel)[0]:
                    report["kept"].append("%s (now comes from %s, but you changed it)" % (rel, best[1]))
                    continue
                writes.append((rel, fetch_blob(target, best[2], new_t[best[2]])))
                man[key] = [rel, best[1]]
                report["restored"].append("%s (now from %s)" % (rel, best[1]))
            uncovered(key, man[key][1])

    # files of variant sets: write to every copy that holds the stock version
    expanded = []
    for rel, data in writes:
        v = vmap.get(rel.lower()) if not rel.startswith("@conflict@") else None
        expanded += [(c, data) for c in v[1]] if v else [(rel, data)]

    def same(rel, data):
        """Already on disk (line endings aside): nothing to write."""
        p = lp(os.path.join(ROOT, rel))
        if data is None or rel.startswith("@conflict@") or not os.path.isfile(p):
            return False
        with open(p, "rb") as f:
            return norm(rel, f.read()) == norm(rel, data)
    writes = [(rel, data) for rel, data in expanded if not same(rel, data)]

    if base == target and not any(report.values()):
        print("Already up to date.")
        if apply:
            state["lists"] = 1
            write_text(STATE, json.dumps(state, indent=2))
        return

    # 3. report
    lines = ["# GAMMA update %s %s -> %s (%s)" % (branch, base[:8], target[:8], "applied" if apply else "dry run"), ""]
    titles = {"updated": "Updated", "added": "Added", "merged": "Merged with your edits", "restored": "Restored from the next mod",
              "deleted": "Deleted", "conflict": "CONFLICT: your edit kept, GAMMA's version saved to _updater/conflicts/",
              "kept": "Kept (you changed them)", "settings": "Settings", "modlist": "Mod list",
              "turned_off": "Turned off by GAMMA: files taken out",
              "moddb": "ModDB mods to install: in the app press Download and install (or run gamma.py install-moddb --download)",
              "skipped": "Skipped", "info": "Notes"}
    for k, t in titles.items():
        if report[k]:
            lines.append("## %s (%d)" % (t, len(report[k])))
            show = report[k] if k != "skipped" or len(report[k]) <= 40 else report[k][:40] + ["... %d more" % (len(report[k]) - 40)]
            lines += ["- " + x for x in show] + [""]
    text = "\n".join(lines)
    print(text)
    os.makedirs(os.path.join(UPD, "reports"), exist_ok=True)
    rp = os.path.join(UPD, "reports", "%s_%s_%s.md" % (stamp, target[:8], "applied" if apply else "dryrun"))
    write_text(rp, text)
    prune(os.path.join(UPD, "reports"), KEEP_REPORTS, files=True)
    print("report:", rp)
    if not apply:
        print("Dry run only: nothing changed. To apply it: Install update in the app, or gamma.py update --apply")
        return

    # 4. apply (state.json moves on only if every file was written)
    try:
        for rel, data in writes:
            if rel.startswith("@conflict@"):
                out = os.path.join(CF, rel[len("@conflict@"):])
                os.makedirs(os.path.dirname(lp(out)), exist_ok=True)
                write_bytes(lp(out), data)
                continue
            dst = os.path.join(ROOT, rel)
            if os.path.exists(lp(dst)):
                b = os.path.join(BK, rel)
                os.makedirs(os.path.dirname(lp(b)), exist_ok=True)
                copy_file(lp(dst), lp(b))
            if data is None:
                remove_file(lp(dst))
            else:
                os.makedirs(os.path.dirname(lp(dst)), exist_ok=True)
                write_bytes(lp(dst), data)
        for rel, out in moves:
            os.makedirs(os.path.dirname(lp(out)), exist_ok=True)
            copy_file(lp(os.path.join(ROOT, rel)), lp(out))
            remove_file(lp(os.path.join(ROOT, rel)))
    except OSError as ex:
        raise Fail("Update stopped halfway: %s. Files written so far have backups in %s. state.json is unchanged, so "
                   "fix the cause (game running? disk full?) and %s again." % (ex, BK, howto("update --apply", "press Install update")))
    write_manifest(man)
    write_modlist(ours)
    if new_pending or report["_off"]:
        pend = read_pending()
        pend.update(new_pending)
        for n in report["_off"]:
            pend.pop(n, None)
        write_pending(pend)
    state.update(base=target, branch=branch, updated=stamp, lists=1)
    write_text(STATE, json.dumps(state, indent=2))
    # Stage only what this update touched: tracked files, plus new files it wrote. Never "add -A":
    # the standalone holds untracked files (Wearable Devices, ammo check) that must stay out of git.
    if base != target:
        git("add", "-u", cwd=ROOT)
    gone = {r.replace(BS, "/") for r, d in writes if d is None} | {r.replace(BS, "/") for r, _ in moves}
    touched = [r.replace(BS, "/") for r, _ in writes if not r.startswith("@conflict@")] + sorted(gone)
    for i in range(0, len(touched) if base == target else 0, 200):
        out = git("ls-files", "-z", "--", *touched[i:i + 200], cwd=ROOT).stdout.decode("utf-8")
        if out:
            git("add", "-u", "--", *[x for x in out.split("\0") if x], cwd=ROOT)
    new_files = [r.replace(BS, "/") for r, d in writes if d is not None and not r.startswith("@conflict@")]
    for i in range(0, len(new_files), 200):
        out = git("ls-files", "-z", "--others", "--exclude-standard", "--", *new_files[i:i + 200], cwd=ROOT).stdout
        untracked = [x for x in out.decode("utf-8").split("\0") if x]
        if untracked:
            git("add", "--", *untracked, cwd=ROOT)
    msg ="GAMMA update %s %s -> %s\n\n%s\n\nBackups: _updater/backup/%s_%s\n" % (
        branch, base[:8], target[:8],
        ", ".join("%d %s" % (len(report[k]), k) for k in ("updated", "added", "merged", "deleted", "restored", "conflict", "kept", "turned_off") if report[k]),
        stamp, target[:8])
    if git("diff", "--cached", "--quiet", cwd=ROOT, check=False).returncode != 0:
        git("commit", "-q", "--no-verify", "-m", msg, cwd=ROOT)
        print("committed:", git("log", "--oneline", "-1", cwd=ROOT).stdout.decode().strip())
    # housekeeping: old backups (keep_backups, 0 = keep all) and downloaded copies
    keep = cfg.get("keep_backups", 10)
    if isinstance(keep, int) and keep > 0:
        prune(os.path.join(UPD, "backup"), keep)
    try:
        rmtree(CACHE)
    except OSError:
        pass
    print("Done. Binary files (sounds, textures) are not in git; their old versions are in the backup folder.")


def prune(folder, keep, files=False):
    """Delete all but the newest `keep` entries of folder (by modification time)."""
    if not os.path.isdir(folder):
        return
    entries = [os.path.join(folder, x) for x in os.listdir(folder)]
    entries = [e for e in entries if (os.path.isfile(e) if files else os.path.isdir(e))]
    entries.sort(key=os.path.getmtime, reverse=True)
    for e in entries[keep:]:
        try:
            remove_file(e) if files else rmtree(e)
        except OSError:
            pass

