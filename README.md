<p align="center"><img src="docs/icon.png" width="96" alt=""></p>

# GAMMA Standalone

Turns a [S.T.A.L.K.E.R. G.A.M.M.A.](https://github.com/Grokitach/Stalker_GAMMA) install into a
normal game folder that runs without Mod Organizer 2, and keeps it updated with GAMMA without
overwriting your own edits.

> Unofficial. Not made, endorsed or supported by the G.A.M.M.A. team, the Anomaly team, GSC Game
> World or ModDB. See the [disclaimer](#disclaimer).

![The app](docs/up-to-date.png)

## Why

GAMMA runs through MO2, which keeps around 500 mods in separate folders and overlays them at
runtime. That's great while you're still trying mods out, but it has costs once you settle on a
setup:

- Every file exists twice, and the game starts slower.
- Your own edits end up inside some mod's folder, and the next GAMMA update overwrites them.

GAMMA Standalone does the overlay once and copies only the winning version of each file into a new
folder. That folder is a git repository, so your edits are tracked. When GAMMA updates, the tool
reads GAMMA's GitHub history and applies the changes file by file:

- Files you haven't touched are replaced with GAMMA's new version.
- Files you edited get a three-way merge of your change and GAMMA's.
- If a merge conflicts, your version stays and GAMMA's is saved next to it in `_updater\conflicts\`.

It also follows GAMMA's mod list (installing mods GAMMA adds, removing ones it drops, keeping its
order), installs ModDB-hosted mods, and checks the game log for new script errors.

Because the standalone is a git repository, nothing is a one-way trip:

- Each update is a single commit. If an update or one of your own edits breaks the game,
  `git revert` puts it back the way it was.
- `git log` shows what every update and every edit of yours changed, and when.
- `git diff` shows, line by line, what you've changed since your last commit.
- Large files git doesn't track (textures, sounds) are backed up before an update replaces them.

So you can try things, like a new mod, a script tweak or a GAMMA update the day it lands, knowing
you can always go back.

## Requirements

- Windows 10 or 11
- GAMMA installed the normal way (GAMMA installer + MO2) and started at least once
- [Git for Windows](https://git-scm.com/download/win) 2.31 or newer
- [7-Zip](https://www.7-zip.org), only for ModDB mods packed as `.7z` or `.rar`
- Free disk space roughly the size of your GAMMA install
- Internet access to GitHub and ModDB when updating

## Installation

There are two builds of the same app. Use either.

**Exe.** Download `GammaStandalone.exe` from [Releases](../../releases) and run it. Nothing else to
install besides Git. Windows SmartScreen may warn about it because it's unsigned; each release lists
its SHA-256 so you can check it with `Get-FileHash GammaStandalone.exe`.

**Python.** Needs [Python 3.8+](https://www.python.org). Download this repository (**Code > Download
ZIP**), unpack it anywhere and run `GammaStandalone.pyw`. Keep it next to `gamma.py` and the `tools`
folder. If double-clicking opens an editor, use **Open with > Python**, or run
`pythonw GammaStandalone.pyw`.

## Usage

### Create a standalone

On first start, choose **Build a new standalone from my GAMMA** and pick two folders:

- **Your GAMMA folder**: the MO2 folder, the one containing `ModOrganizer.exe`.
- **New game folder**: an empty folder for the standalone.

![Build window](docs/build.png)

The tool works out which GAMMA version you have by comparing your files with GAMMA's history. The
build only reads from your MO2 install and never changes it. Copying ~500 mods takes a while. If
it's interrupted, build into the same folder again and it picks up where it stopped.

Once you've played the standalone for a while and are happy with it, you can remove the MO2 install
and its download cache.

### Update

Close the game first.

1. Press **Check for updates**. This only shows what would change.
2. Press **Install update** to apply it.

![Update available](docs/update-available.png)

### ModDB mods

Some GAMMA mods are hosted on ModDB rather than GitHub. When an update adds one, changes how it's
installed, or a mod you got through the app has a newer file on ModDB, it appears under
**ModDB mods waiting**. Press **Download and install**. The app downloads it from ModDB the same way
GAMMA's launcher does, verifies the MD5 checksum, and installs the same parts GAMMA's installer would.

![ModDB mods waiting](docs/moddb.png)

If ModDB shows a browser check (common on VPNs), the app won't try to bypass it. Use **Open page**
to download the file in your browser, then **Pick file…** to install it.

### Play and check for errors

Press **Play**, start a new game, then quit. Press **Check game log** to list any new Lua errors or
crashes from that session.

### Troubleshooting

The app checks for common problems before doing anything, such as the game or MO2 still running, a
folder in Program Files or OneDrive, paths that are too long, or a full disk. When something fails, it
explains what happened and what to do; **Show technical details** has the raw error.

At the bottom of the window:

- **Health check**: checks Git, 7-Zip, folder location, write access, disk space, updater data and
  the connection to GitHub.
- **Copy diagnostics**: copies a report for bug reports, with your Windows user name replaced by
  `<user>`.
- **App logs**: opens `%APPDATA%\GammaStandalone\logs` (kept for 14 days).

![Health check](docs/health-check.png)

Please include the diagnostics when you [open an issue](../../issues).

## Your own changes

Edit files in `gamedata\` directly, then commit them in the standalone folder:

```powershell
git add gamedata/scripts/the_file.script
git commit -m "Describe the change"
```

Add files by name rather than with `git add -A`. Updates detect your edits by comparing each file with
GAMMA's version, so they're merged automatically. Files from mods you add yourself are never touched
by updates, since GAMMA doesn't ship them.

`flatten_manifest.tsv` records which mod each file came from. If you edit a file, leave its entry
alone so GAMMA's fixes to that mod still reach it.

### Undoing an update

Run `git revert HEAD` in the standalone to undo the last update for scripts and configs. Textures,
sounds and other large files aren't tracked by git; their previous versions are in
`_updater\backup\<date>\`.

## Command line

The app is a front end for `gamma.py`, which you can run directly (Python build only):

```powershell
python gamma.py build --mo2 C:\Games\GAMMA --out C:\Games\GAMMA-Standalone
cd C:\Games\GAMMA-Standalone
python C:\path\to\gamma.py update            # preview, writes a report to _updater\reports\
python C:\path\to\gamma.py update --apply    # apply and commit
python C:\path\to\gamma.py install-moddb --download
python C:\path\to\gamma.py check-log
```

All commands:

```
gamma.py build --mo2 <folder> --out <folder> [--gamma-commit <sha> | --gamma-date YYYY-MM-DD] [--branch main] [--dry-run] [--force]
gamma.py update [--apply] [--branch main|dev2] [--to <sha>]
gamma.py install-moddb --download [--mod <name>] [--keep-archive]
gamma.py install-moddb <archive> [--mod <name or number>] | --list | --all
gamma.py check-log [--all]
gamma.py status
```

Every command except `build` runs on the current folder, or on `--standalone <folder>`.

- `build --gamma-commit` / `--gamma-date` set the GAMMA version yourself instead of detecting it.
- `update --apply` stops if there are uncommitted changes, so each update stays a single commit.
  Files the game rewrites itself (see `auto_commit` below) are committed first.

### Branches

GAMMA develops on `dev2` and releases to `main`. The standalone follows `dev2` unless you build with
`--branch main` or run `update --branch main` once. Moving back to an older GAMMA version isn't
supported; use `git revert`.

## Configuration

`_updater\config.json` in the standalone is created on the first update:

| Key | Purpose | Default |
|---|---|---|
| `keep_settings` | MCM keys (`section/option`) and `user.ltx` entries updates must never change, e.g. rebound keys | none |
| `auto_commit` | files the game rewrites itself, committed before each update | `gamedata/configs/axr_options.ltx` |
| `junk_dir` | where files of mods GAMMA removes are moved | `_updater/removed` |
| `known_log_errors` | log lines `check-log` should ignore | none |
| `keep_mods` | mods to keep when GAMMA drops them from its list (names as in `_updater\modlist.txt`) | none |
| `keep_backups` | number of update backups to keep (`0` = all) | `10` |

## Folder layout

| Path | Contents |
|---|---|
| `gamedata\`, `bin\`, `db\`, `appdata\` | the game with all enabled mods applied |
| `flatten_manifest.tsv` | each file and the mod it came from |
| `_updater\` | a lightweight clone of GAMMA's repo, state, backups, reports, conflicts |
| `.gitignore` | git tracks scripts and configs only, not textures or sounds |

The app's own settings and logs are in `%APPDATA%\GammaStandalone`.

## Notes

- Close the game before running anything: it locks files and rewrites settings on exit.
- This repository contains no GAMMA or mod files. Everything comes from your own install, GAMMA's
  public GitHub repository and ModDB.
- Developed and tested on Windows 11. The command-line tools may work on Linux but are untested.

## Disclaimer

- **Unofficial.** Not made, endorsed or supported by the G.A.M.M.A. team, the Anomaly team, GSC Game
  World or ModDB. Please don't ask them for help with a standalone; report problems
  [here](../../issues).
- **No warranty.** Provided as is (see [LICENSE](LICENSE)). Keep your own backups of saves and
  anything else you care about.
- **Your MO2 install is only read.** The tool writes only to the standalone folder you choose.
- **Mod licenses apply.** Every mod belongs to its author, and some allow personal use only. Your
  standalone is for your own use; don't upload, share or sell it or files from it.
- **ModDB.** Mods are downloaded from ModDB's servers the same way GAMMA's launcher does, for your
  own install. ModDB's terms apply. The tool identifies itself and never bypasses ModDB's browser
  checks.
- S.T.A.L.K.E.R. is a trademark of GSC Game World. G.A.M.M.A. and Anomaly are the work of their
  respective teams. Names are used only to describe what this tool works with.

## License

[MIT](LICENSE)
