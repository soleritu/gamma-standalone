"""Lay out an MO2 GAMMA install as one plain game folder (no MO2), the way MO2 would show it.

Order: the Anomaly base folder (gamePath in ModOrganizer.ini), every enabled mod from lowest to
highest priority (bottom to top of modlist.txt), extra layers, MO2's overwrite folder.
Higher priority wins, exactly like MO2's virtual file system. Files are copied, never hardlinked.

  * Only gamedata, bin, appdata and db are taken from a mod; readmes, fomod folders and images are
    skipped (the engine never reads them).
  * appdata\\shaders_cache and appdata\\logs from the base install are skipped; the game rebuilds them.
  * flatten_manifest.tsv records which mod each file came from (the updater needs it).
  * Rebuilding over an earlier output keeps saves, settings, git history and the updater (KEEP).
"""
import configparser
import os
import re
import shutil
import time
from concurrent.futures import ThreadPoolExecutor

from tools.common import Fail, copy_file, inside, lp, rmtree

DEPLOY_DIRS = {"gamedata", "bin", "appdata", "db"}
BASE_SKIP = {("appdata", "shaders_cache"), ("appdata", "logs")}
JUNK_NAMES = {"meta.ini", "fomod", ".git", ".gitignore", ".gitattributes", ".gitmodules"}
MARKER = ".gamma_flatten_output"
MANIFEST = "flatten_manifest.tsv"
# Moved aside before a rebuild and put back after it.
KEEP = [os.path.join("appdata", "savedgames"), os.path.join("appdata", "user.ltx"),
        os.path.join("appdata", "screenshots"),
        os.path.join("gamedata", "configs", "axr_options.ltx"),  # MCM settings
        ".git", ".gitignore", "_updater"]


def mo2_value(raw):
    """Decode MO2's ini values: '@ByteArray(...)', quotes, '\\\\' for a backslash, '\\xNN' bytes (UTF-8)."""
    raw = raw.strip()
    if raw.startswith("@ByteArray(") and raw.endswith(")"):
        raw = raw[len("@ByteArray("):-1]
    if len(raw) > 1 and raw[0] == raw[-1] == '"':
        raw = raw[1:-1]
    out, i = bytearray(), 0
    while i < len(raw):
        c = raw[i]
        if c == "\\" and raw[i + 1:i + 2] == "\\":
            out += b"\\"
            i += 2
        elif c == "\\" and raw[i + 1:i + 2] == "x" and re.fullmatch(r"[0-9a-fA-F]{2}", raw[i + 2:i + 4]):
            out.append(int(raw[i + 2:i + 4], 16))
            i += 4
        else:
            out += c.encode("utf-8")
            i += 1
    raw = out.decode("utf-8", "replace")
    return raw.replace("/", "\\") if os.name == "nt" else raw


def read_mo2_ini(mo2_dir):
    ini = os.path.join(mo2_dir, "ModOrganizer.ini")
    if not os.path.isfile(ini):
        raise Fail("No ModOrganizer.ini in %s. --mo2 must be the MO2 GAMMA folder (the one with ModOrganizer.exe)." % mo2_dir)
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    cp.optionxform = str
    try:
        cp.read(ini, encoding="utf-8-sig")
    except (configparser.Error, UnicodeDecodeError) as ex:
        raise Fail("Couldn't read %s (%s). Start Mod Organizer once so it rewrites it, then try again." % (ini, ex))
    g = cp["General"] if cp.has_section("General") else {}
    return mo2_value(g.get("gamePath", "")), mo2_value(g.get("selected_profile", ""))


def read_modlist(path):
    """Enabled mods, lowest priority first (modlist.txt lists highest first)."""
    mods = []
    for line in open(path, encoding="utf-8-sig"):
        line = line.rstrip("\r\n")
        if line.startswith("+") and not line.endswith("_separator"):
            mods.append(line[1:])
    if not mods:
        raise Fail("%s has no enabled mods (lines starting with +). Is it an MO2 modlist.txt?" % path)
    mods.reverse()
    return mods


def walk_files(root):
    """Yield (relpath, abspath, size) for every file under root."""
    stack = [""]
    while stack:
        rel = stack.pop()
        try:
            with os.scandir(lp(os.path.join(root, rel))) as it:
                for e in it:
                    r = os.path.join(rel, e.name) if rel else e.name
                    if e.is_dir(follow_symlinks=False):
                        stack.append(r)
                    elif e.is_file(follow_symlinks=False):
                        yield r, os.path.join(root, r), e.stat().st_size
        except FileNotFoundError:
            continue
        except OSError as ex:
            raise Fail("Couldn't read the folder %s: %s" % (os.path.join(root, rel), ex))


def build_plan(game_path, mods_dir, mods, extra_layers, overwrite_dir):
    plan = {}          # lower(relpath) -> (relpath, src, size, origin)
    skipped = {}       # top-level name -> number of mods it was skipped in
    missing = []

    def add_tree(root, origin, top_filter):
        with os.scandir(lp(root)) as it:
            tops = list(it)
        for top in tops:
            name_l = top.name.lower()
            if not top_filter(top, name_l):
                continue
            if top.is_file(follow_symlinks=False):
                plan[name_l] = (top.name, os.path.join(root, top.name), top.stat().st_size, origin)
                continue
            for rel, src, size in walk_files(os.path.join(root, top.name)):
                parts = rel.lower().split(os.sep)
                if (name_l, parts[0]) in BASE_SKIP and origin == "<Anomaly base>":
                    continue
                full_rel = os.path.join(top.name, rel)
                plan[full_rel.lower()] = (full_rel, src, size, origin)

    def mod_filter(top, name_l):
        if top.is_dir() and name_l in DEPLOY_DIRS:
            return True
        if name_l not in JUNK_NAMES:
            skipped[top.name] = skipped.get(top.name, 0) + 1
        return False

    add_tree(game_path, "<Anomaly base>", lambda top, name_l: True)
    provided = {origin for origin, _ in extra_layers}  # extra layers that stand in for a mod folder
    for m in mods:
        d = os.path.join(mods_dir, m)
        if not os.path.isdir(d):
            if m not in provided:
                missing.append(m)
            continue
        add_tree(d, m, mod_filter)
    for origin, d in extra_layers:
        add_tree(d, origin, mod_filter)
    if os.path.isdir(overwrite_dir):
        add_tree(overwrite_dir, "<MO2 overwrite>", mod_filter)
    return plan, skipped, missing


def place(entry, out_dir):
    rel, src, _size, _origin = entry
    dst = lp(os.path.join(out_dir, rel))
    os.makedirs(os.path.dirname(dst), exist_ok=True)
    copy_file(lp(src), dst)  # leaves the copy writable, so updates can replace it


def run(mo2, out, modlist=None, profile=None, extra_layers=(), force=False, dry_run=False, threads=8):
    """Build the standalone. Returns the list of enabled mods that had no folder."""
    mo2, out = os.path.abspath(mo2), os.path.abspath(out)
    game_path, selected = read_mo2_ini(mo2)
    profile = profile or selected
    profile_dir = os.path.join(mo2, "profiles", profile)
    mods_dir = os.path.join(mo2, "mods")
    if not os.path.isdir(game_path or ""):
        raise Fail("Anomaly folder from ModOrganizer.ini not found: %r. Start MO2 once and check its game path." % game_path)
    if not os.path.isdir(mods_dir):
        raise Fail("No mods folder in %s." % mo2)
    if not modlist:
        modlist = os.path.join(profile_dir, "modlist.txt")
    if not os.path.isfile(modlist):
        raise Fail("Mod list not found: %s" % modlist)
    for p in (mo2, game_path):
        if inside(out, p) or inside(p, out):
            raise Fail("The output folder must be separate from %s." % p)

    mods = read_modlist(modlist)
    print("Anomaly : %s" % game_path)
    print("Mod list: %s (%d enabled mods)" % (modlist, len(mods)))
    print("Output  : %s" % out)
    print("Scanning files...")
    t0 = time.time()
    plan, skipped, missing = build_plan(game_path, mods_dir, mods, list(extra_layers), os.path.join(mo2, "overwrite"))
    total = sum(e[2] for e in plan.values())
    print("  %s files, %.1f GiB after conflicts (%ds)" % (format(len(plan), ","), total / 2**30, time.time() - t0))
    if missing:
        print("  WARNING: %d enabled mods are not installed in MO2 and are left out:" % len(missing))
        for m in missing[:15]:
            print("    " + m)
        if len(missing) > 15:
            print("    ... and %d more" % (len(missing) - 15))
    if skipped:
        top = sorted(skipped.items(), key=lambda kv: -kv[1])
        print("  Skipped (not read by the game): " + ", ".join("%s x%d" % kv for kv in top[:12]) + (" ..." if len(top) > 12 else ""))
    if dry_run:
        return missing

    if os.path.exists(out):
        if not os.path.exists(os.path.join(out, MARKER)):
            raise Fail("%s exists and wasn't made by this tool. Pick another folder or empty it yourself." % out)
        if not force:
            raise Fail("%s already exists. Add --force to rebuild it (saves, settings, git history and updater are kept)." % out)

    p = out
    while not os.path.exists(p) and os.path.dirname(p) != p:
        p = os.path.dirname(p)
    free = shutil.disk_usage(p).free
    if os.path.isdir(out):  # a rebuild frees the old copy first
        free += sum(size for _, _, size in walk_files(out))
    if free < total * 1.05:
        raise Fail("Need about %.0f GiB free, only %.0f GiB on that drive." % (total / 2**30, free / 2**30))

    keep_dir = out.rstrip("\\/") + ".keep"
    if os.path.exists(keep_dir):
        raise Fail("%s exists from an interrupted rebuild. It holds your saves/settings: move them back into %s, then delete it." % (keep_dir, out))
    if os.path.exists(out):
        for name in KEEP:
            src = os.path.join(out, name)
            if os.path.exists(src):
                dst = os.path.join(keep_dir, name)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                shutil.move(lp(src), lp(dst))
                print("  kept aside: " + name)
        print("Deleting the previous build...")
        rmtree(lp(out))

    os.makedirs(out)
    with open(os.path.join(out, MARKER), "w", encoding="utf-8") as f:
        f.write("modlist=%s\nbuilt=%s\n" % (modlist, time.strftime("%Y-%m-%d %H:%M:%S")))

    entries = sorted(plan.values(), key=lambda e: e[0].lower())
    done, errors, t0 = 0, [], time.time()
    with ThreadPoolExecutor(max_workers=threads) as pool:
        futs = {pool.submit(place, e, out): e for e in entries}
        for fut in futs:
            try:
                fut.result()
            except Exception as ex:  # keep going, report at the end
                errors.append((futs[fut][0], str(ex)))
            done += 1
            if done % 10000 == 0 or done == len(entries):
                print("  %s/%s files (%ds)" % (format(done, ","), format(len(entries), ","), time.time() - t0), flush=True)

    with open(os.path.join(out, MANIFEST), "w", encoding="utf-8") as f:
        f.write("path\tsource\n")
        for e in entries:
            f.write("%s\t%s\n" % (e[0], e[3]))

    if os.path.isdir(keep_dir):
        for name in KEEP:
            src = os.path.join(keep_dir, name)
            if not os.path.exists(src):
                continue
            dst = os.path.join(out, name)
            if os.path.isdir(dst):
                rmtree(lp(dst))
            elif os.path.exists(dst):
                os.remove(lp(dst))
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            shutil.move(lp(src), lp(dst))
            print("  put back: " + name)
        try:
            rmtree(lp(keep_dir))
        except OSError:
            pass

    if errors:
        for rel, msg in errors[:20]:
            print("  FAILED %s: %s" % (rel, msg))
        raise Fail("%d files could not be copied (see above). Fix the cause and rebuild with --force." % len(errors))
    return missing
