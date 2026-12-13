"""GAMMA Standalone: turn an MO2 G.A.M.M.A. install into one plain game folder, and keep it updated.

    python gamma.py build   --mo2 <MO2 GAMMA folder> --out <new folder>
    python gamma.py update  [--apply] [--branch main|dev2] [--to <sha>]
    python gamma.py install-moddb --download [--mod <name>] | <archive> [--mod <name or number>] | --list | --all
    python gamma.py check-log [--all]
    python gamma.py status

Commands other than build work on the standalone named by --standalone, or the current folder.
See README.md.
"""
import argparse
import json
import os
import shutil
import sys

if sys.version_info < (3, 8):
    sys.exit("Python 3.8 or newer is needed (you have %s). Get it from python.org." % sys.version.split()[0])

HERE = getattr(sys, "_MEIPASS", None) or os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from tools import checklog, common, detect, flatten, moddb, update  # noqa: E402
from tools.common import (Fail, ask, git, inside, prepare_git_env, require_game_closed, require_git,  # noqa: E402
                          require_standalone, write_text)


def standalone_of(a):
    """--standalone, else the current folder when it is a standalone."""
    root = a.standalone or os.getcwd()
    if not a.standalone and not os.path.isfile(os.path.join(root, flatten.MANIFEST)):
        raise Fail("Run this inside your standalone folder, or pass --standalone <folder>.")
    root = os.path.abspath(root)
    require_standalone(root)
    return root


def setup_done(out):
    """True when a build got all the way through (git history and updater set up)."""
    try:
        with open(os.path.join(out, "_updater", "state.json"), encoding="utf-8") as f:
            has_base = bool(json.load(f).get("base"))
    except (OSError, ValueError):
        has_base = False
    return (has_base and os.path.isdir(os.path.join(out, ".git"))
            and git(out, "rev-parse", "--verify", "-q", "HEAD", check=False).returncode == 0)


def cmd_build(a):
    require_git()
    require_game_closed()
    out = os.path.abspath(a.out)
    if inside(out, HERE) or inside(HERE, out):
        raise Fail("The standalone can't be inside this tool's folder (or the other way round).")
    game_path, profile = flatten.read_mo2_ini(a.mo2)
    modlist = a.modlist or os.path.join(os.path.abspath(a.mo2), "profiles", a.profile or profile, "modlist.txt")
    rebuild = os.path.exists(out)
    # an earlier build copied everything but stopped before the updater was set up: just finish it
    finish = (rebuild and not a.force and not a.dry_run and os.path.isfile(os.path.join(out, flatten.MANIFEST))
              and not setup_done(out))
    if not a.dry_run and not finish:
        update.check_github()  # before copying tens of GB: the build needs GAMMA's history at the end
    if rebuild and a.force and not a.dry_run:
        print("Rebuilding %s. Kept: saves, user.ltx, screenshots, MCM settings, git history, updater." % out)
        if not a.yes and not ask("Everything else in it is deleted and built again. Continue?"):
            raise Fail("Cancelled.")

    if finish:
        print("%s was copied by an earlier build that stopped before the end. Finishing its setup." % out)
        missing = []
    else:
        missing = flatten.run(a.mo2, out, modlist=modlist, force=a.force, dry_run=a.dry_run)
    if a.dry_run:
        print("Dry run: nothing written. Run again without --dry-run to build.")
        return

    branch = a.branch or "dev2"
    update.init(out, a.gamma_commit or "", branch, modlist)
    if not os.path.isdir(os.path.join(update.REPO, ".git")):
        raise Fail("The files are copied, but GAMMA's history couldn't be downloaded from github.com. Check your "
                   "internet connection, then run the same build again: it only finishes the setup.")
    with open(update.STATE, encoding="utf-8") as f:
        state = json.load(f)
    if not state.get("base"):
        if a.gamma_commit:
            if update.git("cat-file", "-e", a.gamma_commit + "^{commit}", check=False).returncode:
                raise Fail("GAMMA has no commit %s. Check it on github.com/%s." % (a.gamma_commit, update.GH))
            base = update.git("rev-parse", a.gamma_commit + "^{commit}").stdout.decode().strip()
        elif a.gamma_date:
            r = update.git("rev-list", "-1", "--before=%s 23:59:59" % a.gamma_date, "origin/" + branch, check=False)
            base = r.stdout.decode().strip()
            if not base:
                raise Fail("No GAMMA %s commit on or before %s. Check the date." % (branch, a.gamma_date))
            print("GAMMA %s on %s: commit %s" % (branch, a.gamma_date, base[:8]))
        else:  # find it from the files of the MO2 install
            locate = detect.mo2_locator(os.path.join(os.path.abspath(a.mo2), "mods"), game_path)
            base, matched, compared = detect.detect(update.REPO, "origin/" + branch, locate)
            print("Your GAMMA version: %s branch, commit %s (%d of %d GAMMA files match exactly; the rest are "
                  "edits or other versions)." % (branch, base[:8], matched, compared))
            if matched < compared * 0.5:
                print("WARNING: fewer than half of the files match. The version may be off; if updates look wrong, "
                      "rebuild with --gamma-date.")
        state.update(base=base, branch=branch)
        write_text(update.STATE, json.dumps(state, indent=2))

    if not os.path.isdir(os.path.join(out, ".git")):
        shutil.copy2(os.path.join(HERE, "templates", "standalone.gitignore"), os.path.join(out, ".gitignore"))
        git(out, "init", "-q")
        git(out, "symbolic-ref", "HEAD", "refs/heads/main")
        git(out, "config", "core.autocrlf", "false")
        git(out, "config", "core.longpaths", "true")
    git(out, "add", "-A")  # .gitignore tracks only scripts and configs
    if git(out, "diff", "--cached", "--quiet", check=False).returncode:
        git(out, "commit", "-q", "--no-verify", "-m", "Rebuild from MO2" if rebuild and not finish else "Baseline: GAMMA flattened from MO2")

    print("\nDone: %s" % out)
    if missing:
        print("These enabled mods weren't installed in MO2 and are missing: %s" % ", ".join(missing))
    if not common.APP_MODE:
        print("Next: python %s update --standalone \"%s\"   (brings it to the newest GAMMA; dry run first)"
              % (os.path.join(HERE, "gamma.py"), out))
    print("Play: %s" % os.path.join(out, "AnomalyLauncher.exe"))


def cmd_update(a):
    require_git()
    update.run(standalone_of(a), apply=a.apply, branch=a.branch, to=a.to)


def cmd_moddb(a):
    require_git()
    root = standalone_of(a)
    if a.download:
        moddb.download_and_install(root, a.mod, a.keep_archive)
    elif a.list or a.all or not a.archive:
        moddb.list_pending(root, a.all)
    else:
        moddb.install(root, a.archive, a.mod)


def cmd_checklog(a):
    checklog.run(standalone_of(a), a.all)


def cmd_status(a):
    root = standalone_of(a)
    update.configure(root)
    try:
        with open(update.STATE, encoding="utf-8") as f:
            st = json.load(f)
    except (OSError, ValueError):
        raise Fail("No updater state in %s." % root)
    print("Standalone: %s" % root)
    print("GAMMA     : %s %s (applied %s)" % (st.get("branch"), (st.get("base") or "?")[:8], st.get("updated", "at build")))
    rd = os.path.join(update.UPD, "reports")
    reports = [os.path.join(rd, f) for f in os.listdir(rd)] if os.path.isdir(rd) else []
    if reports:
        print("Last report: %s" % max(reports, key=os.path.getmtime))
    pend = update.read_pending()
    print("ModDB mods waiting: %s" % (", ".join(pend) if pend else "none"))
    dirty = git(root, "status", "--porcelain", "--untracked-files=no", check=False).stdout.strip()
    print("Uncommitted changes: %s" % ("yes" if dirty else "no"))


def make_parser():
    ap = argparse.ArgumentParser(description="GAMMA Standalone: one plain game folder from an MO2 GAMMA install, kept up to date. See README.md.")
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--standalone", help="standalone folder (default: the current folder)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    b = sub.add_parser("build", help="build a standalone folder from an MO2 GAMMA install")
    b.add_argument("--mo2", required=True, help="MO2 GAMMA folder (the one with ModOrganizer.exe)")
    b.add_argument("--out", required=True, help="new folder for the standalone")
    b.add_argument("--gamma-date", help="day your MO2 GAMMA was installed or last updated (YYYY-MM-DD); "
                                         "default: found from its files")
    b.add_argument("--gamma-commit", help="GAMMA commit your MO2 install matches; default: found from its files")
    b.add_argument("--branch", help="GAMMA branch to follow: dev2 (default, GAMMA's live branch) or main")
    b.add_argument("--profile", help="MO2 profile (default: the selected one)")
    b.add_argument("--modlist", help="mod list to use (default: the profile's modlist.txt)")
    b.add_argument("--dry-run", action="store_true", help="show what would happen, write nothing")
    b.add_argument("--force", action="store_true", help="rebuild over an existing standalone (keeps saves, settings, git, updater)")
    b.add_argument("--yes", action="store_true", help="don't ask before rebuilding")
    b.set_defaults(func=cmd_build)

    u = sub.add_parser("update", parents=[common], help="apply GAMMA updates from GitHub (dry run unless --apply)")
    u.add_argument("--apply", action="store_true", help="change files and commit")
    u.add_argument("--branch", help="follow another GAMMA branch: dev2 or main")
    u.add_argument("--to", help="update to this GAMMA commit instead of the newest")
    u.set_defaults(func=cmd_update)

    i = sub.add_parser("install-moddb", parents=[common], help="install a downloaded mod from GAMMA's download list, the way GAMMA's installer would")
    i.add_argument("archive", nargs="?", help="the downloaded .zip/.7z/.rar")
    i.add_argument("--mod", help="mod name or number in the mod list (default: the one waiting to be installed)")
    i.add_argument("--list", action="store_true", help="list mods updates turned on that are not installed yet, with download pages")
    i.add_argument("--all", action="store_true", help="list every enabled ModDB mod with no live file (includes fully overridden ones)")
    i.add_argument("--download", action="store_true", help="download the waiting mods (or --mod) from GAMMA's download list "
                                                         "and install them, like GAMMA's launcher")
    i.add_argument("--keep-archive", action="store_true", help="with --download: keep the archives in _updater/downloads")
    i.set_defaults(func=cmd_moddb)

    k = sub.add_parser("check-log", parents=[common], help="list Lua errors and crashes in the newest game log")
    k.add_argument("--all", action="store_true", help="also list errors marked known in _updater/config.json")
    k.set_defaults(func=cmd_checklog)

    s = sub.add_parser("status", parents=[common], help="GAMMA version, waiting ModDB mods, uncommitted changes")
    s.set_defaults(func=cmd_status)

    return ap


def run(argv):
    """Run one command (as on the command line). Raises Fail on a problem the user can fix."""
    a = make_parser().parse_args(argv)
    prepare_git_env()
    a.func(a)


def main():
    for stream in (sys.stdout, sys.stderr):  # file names with any letters, on any console code page
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    try:
        run(sys.argv[1:])
    except Fail as ex:
        sys.exit("ERROR: %s" % ex)
    except KeyboardInterrupt:
        sys.exit("\nStopped. A half-done build: run build again with --force. A half-done update: run it again.")


if __name__ == "__main__":
    main()
