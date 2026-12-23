# disk-cleanup-af

disk-cleanup-af frees disk space by deleting things that tools and builds can recreate: idle Rust `target/` and `node_modules/` folders, old temp entries, package caches and Xcode DerivedData. It is for developers on Linux or macOS who keep many git checkouts and want a cleanup that previews by default and leaves things alone when it is not sure.

Started Fri 16 Oct 2026 as a private tool. This public copy was cleaned up and published, with a fresh history, on Wed 23 Dec 2026.

![Asked to delete, the tool previews first, then deletes the build folders of idle projects and keeps the one a program is using and the one git tracks.](docs/demo.svg)

## Requirements

- Linux or macOS
- Python 3.11 or newer, standard library only
- `git`
- `lsof` on macOS
- `uv`, `npm` or `pnpm` only if you ask it to prune their caches

## Install

```sh
git clone https://github.com/alex-foster-personal/disk-cleanup-af
cd disk-cleanup-af
mkdir -p ~/.config/disk-cleanup-af
cp config.example.toml ~/.config/disk-cleanup-af/config.toml
```

Edit the config file. The comments in [config.example.toml](config.example.toml) describe every setting.

## Use

```sh
python3 disk_cleanup.py                 # dry run: lists what would be deleted
python3 disk_cleanup.py --apply         # deletes, after a dry run with the same settings
python3 disk_cleanup.py --config ./other.toml
```

`--apply` with settings that have never had a dry run is turned into a dry run. So after you change a setting to a new value, you get a preview before anything is deleted. A dry run that crashed does not count.

Output is one tab-separated line per item: verb, class, bytes, path, reason. Tabs, newlines and other unprintable characters inside a field are shown escaped. In this example `<home>` stands for the full path of your home folder.

```
WOULD-DELETE	build_dirs	104857600	<home>/example-projects/demo/target	checkout idle 30 days, limit 14
KEEP	build_dirs		<home>/example-projects/other/target	git does not ignore it
```

Exit status: 0 done, 2 bad usage or settings, 3 something could not be checked or failed (or another run holds the lock), 4 the run record could not be written.

The last run is saved in `~/.local/state/disk-cleanup-af/last-run.json`, and a summary of each run is appended to `runs.jsonl` beside it.

To run it daily with cron, after you have read a dry run:

```
15 5 * * * /usr/bin/python3 /path/to/disk-cleanup-af/disk_cleanup.py --apply
```

cron has a short `PATH`: set `PATH` in the crontab so that `git` and your package managers are found, and check that the `python3` you name is 3.11 or newer.

## How it works

Build folders are deleted only when all of these hold:

- `target/` sits beside `Cargo.toml`, or `node_modules/` beside `package.json`
- git ignores the folder, ignores none of its parent folders, and tracks nothing in it
- nothing in the checkout has changed for `idle_days` (or `short_idle_days`)
- no running process has its working folder, program, an open file or (seen from the same network namespace on Linux) a bound Unix socket inside the checkout
- the folder holds no git repository (bare ones included) and is not, and does not hold, another filesystem

Temp and DerivedData entries must belong to you, be a normal file or folder directly in the configured root, match a pattern (temp only), have no change anywhere inside for the set time, hold no git repository (bare ones included), not be or hold another filesystem, and not be in use.

On macOS the pnpm store is reported but not pruned, because pnpm clones files there.

Symlinks found while scanning are not followed (a folder named in the settings may itself be a link), and a symlink is never picked for deletion itself. A build folder whose real location is outside your home, for example under a code root that links to another disk, is kept. Links inside a deleted folder go with it; what they point to stays. The tool refuses to run as root. Caches are pruned only by their own commands (`uv cache prune`, `npm cache verify`, `pnpm store prune`); a uv cache held by another process is left for next time.

## Test

```sh
python3 -m unittest discover -s tests -v
```

The tests use a temporary home and temp folder. The test with a real `uv` is skipped when `uv` is not installed.

## Uninstall

Nothing is installed. Delete the clone, `~/.config/disk-cleanup-af`, `~/.local/state/disk-cleanup-af` and any cron line you added.

## Known gaps

- Deletion is permanent. There is no trash and no undo.
- Ignored, untracked files that you put inside `target/` or `node_modules/` by hand are deleted with the folder. So are local edits to installed packages.
- Processes of other users cannot be fully inspected.
- On Linux, a file that a process has only mapped into memory (for example a loaded native module) is not seen as in use.
- There is a short window between the last in-use check and the delete. The idle check is made once per checkout, before its build folders are deleted.
- A process that only names a script or module inside a checkout, with its working folder elsewhere and no file held open, is not seen as using it.
- Links from elsewhere into a `target/` or `node_modules/` folder (a program you linked onto your `PATH`, or `npm link`) are not detected and will break.
- On macOS, the in-use check depends on `lsof`, and may miss paths with unusual characters that `lsof` escapes.
- A bind mount from the same filesystem is not detected. Do not mount data inside build or temp folders.
- Age is judged by modification time. A checkout you only read counts as idle, and so do files copied or extracted with their old times preserved.
- Build folders more than four levels below a checkout, or inside a folder whose name starts with a dot, are not found.
- A code root that is itself a checkout is not scanned, only checkouts below it. Nested checkouts and submodules are not searched.
- Sizes are estimates. Hard links can make the space freed smaller than shown.
- Every idle check walks the whole checkout, which is slow for very large trees.
- A cache prune is stopped after 240 seconds and reported as UNKNOWN.

## Licence

Apache-2.0, see [LICENSE](LICENSE). Copyright 2026 Alex Foster.
