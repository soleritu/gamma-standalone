"""Install a ModDB (or other non-repo) mod from GAMMA's download list into the standalone.

Run through gamma.py:
    python gamma.py install-moddb <archive> [--mod "<name or number>"]
    python gamma.py install-moddb --list

GAMMA's installer downloads these mods itself; the standalone has no installer, so you
download the archive (ModDB blocks scripts) and this copies it in the way GAMMA would:
  * modpack_maker_list.txt (GAMMA's repo, at the standalone's commit) says which folders of the
    archive to install ("00 - Main:02 - Patch"; none = the archive's own gamedata).
  * Files go in by load order (_updater/modlist.txt): a file a higher-priority mod already supplies
    stays. flatten_manifest.tsv records the new owner. Replaced files are backed up in
    _updater/backup/moddb_<stamp>/.
  * One commit in the standalone's git, staging only the files written (never add -A).
"""
import datetime
import json
import os
import subprocess
import tempfile
import zipfile

from tools import download as D
from tools import update as U
from tools.common import Fail, copy_file, howto, remove_file, require_game_closed, rmtree

DEPLOY = ("gamedata", "bin", "appdata", "db")


def _setup(root):
    U.configure(root)
    if not os.path.isfile(U.STATE) or not os.path.isdir(os.path.join(U.REPO, ".git")):
        raise Fail("The updater isn't set up in %s (no _updater). See README, Updating." % root)
    with open(U.STATE, encoding="utf-8") as f:
        base = json.load(f)["base"]
    t = U.tree(base)
    ours = U.read_modlist(open(U.MODLIST, encoding="utf-8-sig").read())
    if U.MAKER not in t:
        raise Fail("GAMMA's download list isn't in commit %s." % base[:8])
    makers = U.maker_entries(U.fetch_blob(base, U.MAKER, t[U.MAKER]).decode("utf-8", "replace"), [n for _, n in ours])
    repo_mods = {p.split("/")[2] for p in t if p.startswith("G.A.M.M.A/modpack_addons/")}
    return ours, makers, repo_mods


def pending(root, guess=False):
    """Mods waiting to be installed: the ones updates enabled (_updater/moddb_pending.json).

    guess=True: every enabled non-repo mod with no live file in the standalone. That also lists old
    mods whose files are all overridden by later ones, so it needs a human eye.
    """
    ours, makers, repo_mods = _setup(root)
    if not guess:
        pend = U.read_pending()
        return [(n, makers.get(n, ("", [], pend[n]))) for s, n in ours if n in pend and s == "+"]
    owners = {o for _, o in U.read_manifest().values()}
    return [(n, makers.get(n)) for s, n in ours
            if s == "+" and not n.endswith("_separator") and n not in repo_mods and n not in owners and n in makers]


def list_pending(root, guess=False):
    rows = pending(root, guess)
    if not rows:
        print("Nothing waiting to be installed." if not guess else "Every enabled ModDB mod has files in the standalone.")
        return
    print("Enabled, with no live file in the standalone (never installed, or every file overridden by later mods):"
          if guess else "Waiting to be installed:")
    for n, (url, opts, page) in rows:
        print("  %s\n      download: %s\n      install:  python gamma.py install-moddb <archive> --mod \"%s\"" % (n, page or url, n))


def _pick(root, archive, mod):
    ours, makers, _ = _setup(root)
    names = [n for _, n in ours]
    if mod:
        hit = [n for n in names if n == mod] or [n for n in names if n.split("-", 1)[0].strip() == mod.strip()] or \
              [n for n in names if U.norm_name(mod) in U.norm_name(n)]
        if len(hit) != 1:
            raise Fail("--mod %r matches %s in the mod list." % (mod, hit or "nothing"))
        return hit[0], makers.get(hit[0], ("", [], ""))[1]
    rows = pending(root)
    if not rows:
        raise Fail("No enabled ModDB mod is waiting to be installed. Name it with --mod \"<name>\".")
    if len(rows) > 1:
        words = set(U.norm_name(os.path.splitext(os.path.basename(archive))[0].replace("_", " ")).split())
        scored = sorted(((len(words & set(U.norm_name(n).split())), n, e) for n, e in rows), reverse=True)
        if scored[0][0] == 0 or scored[0][0] == scored[1][0]:
            raise Fail("Several mods are waiting; say which with --mod:\n  " + "\n  ".join(n for n, _ in rows))
        return scored[0][1], scored[0][2][1]
    return rows[0][0], rows[0][1][1]


def _unpack(archive, tmp):
    if archive.lower().endswith(".zip"):
        try:
            with zipfile.ZipFile(archive) as z:
                for n in z.namelist():
                    if n.startswith(("/", "\\")) or ".." in n.replace("\\", "/").split("/") or ":" in n:
                        raise Fail("The archive contains an unsafe path: %s" % n)
                z.extractall(U.lp(tmp))
        except zipfile.BadZipFile as ex:
            raise Fail("Couldn't unpack %s: not a zip file or damaged (%s). Download it again." % (archive, ex))
        return
    from tools.common import sevenzip as _sevenzip
    r = subprocess.run([_sevenzip(), "x", "-y", "-o" + tmp, archive], stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    if r.returncode:
        raise Fail("7-Zip could not unpack %s: %s" % (archive, r.stderr.decode(errors="replace").strip()[:300]))


def _walk_error(ex):
    raise Fail("Couldn't read the unpacked files: %s" % ex)


def _deploy_roots(folder):
    """The folder that holds gamedata (or bin/appdata/db): the folder itself or one level down."""
    def has(d):
        return any(x.lower() in DEPLOY and os.path.isdir(os.path.join(d, x)) for x in os.listdir(d))
    if has(folder):
        return folder
    subs = [os.path.join(folder, x) for x in os.listdir(folder) if os.path.isdir(os.path.join(folder, x))]
    hits = [d for d in subs if has(d)]
    if len(hits) == 1:
        return hits[0]
    raise Fail("No gamedata folder found in %s." % os.path.basename(folder))


def _find_option(tmp, opt):
    for d, dirs, _ in os.walk(tmp, onerror=_walk_error):
        for x in dirs:
            if x.strip().lower() == opt.strip().lower():
                return os.path.join(d, x)
    raise Fail("The archive has no folder %r (GAMMA's download list asks for it). Wrong archive or version?" % opt)


def install(root, archive, mod=None):
    require_game_closed()
    archive = os.path.abspath(archive)
    if not os.path.isfile(archive):
        raise Fail("Archive not found: %s" % archive)
    name, opts = _pick(root, archive, mod)
    U.commit_settings()
    ours = U.read_modlist(open(U.MODLIST, encoding="utf-8-sig").read())
    prio = {n: i for i, (s, n) in enumerate(ours)}
    if name not in prio:
        raise Fail("%s isn't in _updater/modlist.txt." % name)
    print("Installing %s from %s (folders: %s)" % (name, os.path.basename(archive), ", ".join(opts) or "the archive's gamedata"))
    man = U.read_manifest()
    vmap = U.read_variants()
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M")
    bk = os.path.join(U.UPD, "backup", "moddb_%s" % stamp)
    written, kept, skipped = [], [], []
    # unpack next to the game (same drive, where the space is), not in the Windows temp folder
    os.makedirs(U.UPD, exist_ok=True)
    tmp = U.lp(tempfile.mkdtemp(prefix="unpack-", dir=U.UPD))  # long-path form: some mods nest deeply
    try:
        _unpack(archive, tmp)
        sources = [_deploy_roots(_find_option(tmp, o)) for o in opts] if opts else [_deploy_roots(tmp)]
        files = {}
        for src in sources:  # later folders override earlier ones, like GAMMA's installer
            for d, _, fs in os.walk(src, onerror=_walk_error):
                for f in fs:
                    rel = os.path.relpath(os.path.join(d, f), src)
                    if rel.split(os.sep)[0].lower() in DEPLOY:
                        files[rel.lower()] = (rel, os.path.join(d, f))
        if not files:
            raise Fail("Nothing to install: the chosen folders hold no gamedata files.")
        for key, (rel, src) in sorted(files.items()):
            owner = man.get(key, [None, None])[1]
            if owner and owner != name and prio.get(owner, 10 ** 8) < prio[name]:
                kept.append("%s (%s has priority)" % (rel, owner))
                continue
            if key in vmap:
                skipped.append("%s (file of a variant set: install by hand)" % rel)
                continue
            dst = os.path.join(root, rel)
            if os.path.exists(U.lp(dst)):
                b = os.path.join(bk, rel)
                os.makedirs(os.path.dirname(U.lp(b)), exist_ok=True)
                copy_file(U.lp(dst), U.lp(b))
            os.makedirs(os.path.dirname(U.lp(dst)), exist_ok=True)
            copy_file(U.lp(src), U.lp(dst))
            man[key] = [man.get(key, [rel])[0], name]
            written.append(rel)
    finally:
        try:
            rmtree(U.lp(tmp))
        except OSError:
            pass
    U.write_manifest(man)
    for title, rows in (("Kept (higher-priority mod)", kept), ("Skipped", skipped)):
        if rows:
            print("%s:\n  %s" % (title, "\n  ".join(rows)))
    print("Installed %d files." % len(written))
    # git: only the files written (tracked text files; binaries are ignored by .gitignore)
    paths = [w.replace("\\", "/") for w in written]
    for i in range(0, len(paths), 200):
        chunk = paths[i:i + 200]
        add = []
        for extra in ((), ("--others", "--exclude-standard")):
            out = U.git("ls-files", "-z", *extra, "--", *chunk, cwd=root).stdout
            add += [x for x in out.decode("utf-8").split("\0") if x]
        if add:
            U.git("add", "--", *add, cwd=root)
    if U.git("diff", "--cached", "--quiet", cwd=root, check=False).returncode:
        U.git("commit", "-q", "--no-verify", "-m", "Install %s (%s)" % (name, os.path.basename(archive)), cwd=root)
        print("committed:", U.git("log", "--oneline", "-1", cwd=root).stdout.decode().strip())
    pend = U.read_pending()
    if pend.pop(name, None) is not None:
        U.write_pending(pend)
    print("Start a new game, close it, then %s" % howto("check-log", "press Check game log."))


def download_and_install(root, mod=None, keep_archive=False):
    """Download waiting mods (or the named one) from GAMMA's download list and install them.

    Raises download.Blocked when ModDB wants a browser check: then download by hand.
    """
    require_game_closed()
    ours, makers, _ = _setup(root)
    if mod:
        names = [n for _, n in ours]
        hit = [n for n in names if n == mod] or [n for n in names if U.norm_name(mod) in U.norm_name(n)]
        if len(hit) != 1:
            raise Fail("--mod %r matches %s in the mod list." % (mod, hit or "nothing"))
        todo = hit
    else:
        todo = [n for n, _ in pending(root)]
        if not todo:
            print("Nothing waiting to be installed.")
            return
    folder = os.path.join(U.UPD, "downloads")
    for name in todo:
        if name not in makers:
            raise Fail("%s isn't in GAMMA's download list, so it can't be downloaded automatically. Download it "
                       "yourself and install it with install-moddb <archive> --mod \"%s\"." % (name, name))
        url, _opts, page = makers[name]
        print("Downloading %s..." % name)
        path = D.download(url, page, folder)
        install(root, path, name)
        if not keep_archive:
            try:
                remove_file(U.lp(path))
            except OSError:
                pass
