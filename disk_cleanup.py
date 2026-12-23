#!/usr/bin/env python3
# Copyright 2026 Alex Foster
# SPDX-License-Identifier: Apache-2.0
"""Clean up disk space that tools and builds can recreate. Dry run unless --apply is given."""

from __future__ import annotations

import argparse
import datetime as dt
import fcntl
import fnmatch
import hashlib
import json
import os
import platform
import shutil
import stat
import subprocess
import sys
import time
import tomllib
from pathlib import Path

DEFAULT_CONFIG = "~/.config/disk-cleanup-af/config.toml"
STATE_DIR = "~/.local/state/disk-cleanup-af"
# A folder is build output only when the file that builds it sits beside it.
BUILD_DIRS = {"target": "Cargo.toml", "node_modules": "package.json"}
BUILD_DIR_DEPTH = 4
CACHES = {
    "uv": (["cache", "prune"], ["cache", "dir"]),
    "npm": (["cache", "verify"], ["config", "get", "cache"]),
    "pnpm": (["store", "prune"], ["store", "path"]),
}
# uv prune holds an exclusive cache lock while it works; stop before other uv processes give up (300 s).
CACHE_TIMEOUT_SEC = 240
UV_LOCK_TIMEOUT_SEC = "30"
EXIT_OK, EXIT_USAGE, EXIT_UNKNOWN, EXIT_RECORD_LOST = 0, 2, 3, 4

# key: (type, value when the key is absent). An empty list turns a feature off, as does 0 for DerivedData.
SETTINGS = {
    "code_roots": (list, []),
    "checkout_depth": (int, 2),
    "idle_days": (int, 14),
    "short_idle_patterns": (list, []),
    "short_idle_days": (int, 1),
    "temp_roots": (list, []),
    "temp_patterns": (list, []),
    "temp_hours": (int, 12),
    "caches": (list, []),
    "xcode_derived_data_days": (int, 0),
}


class ConfigError(Exception):
    pass


def load_config(path: Path, home: Path) -> dict:
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        raise ConfigError(f"no config file at {path}; copy config.example.toml there, or pass --config") from None
    except (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from None
    unknown = sorted(set(data) - set(SETTINGS))
    if unknown:
        raise ConfigError(f"unknown setting(s) in {path}: {', '.join(unknown)}")
    config = {}
    for key, (kind, default) in SETTINGS.items():
        value = data.get(key, default)
        if type(value) is not kind or (kind is list and not all(isinstance(v, str) and v for v in value)):
            raise ConfigError(f"{key} must be {'a list of strings' if kind is list else 'a whole number'}")
        if kind is int and value < 0:
            raise ConfigError(f"{key} must not be negative")
        config[key] = value
    for key in ("checkout_depth", "idle_days", "short_idle_days", "temp_hours"):
        if config[key] < 1:
            raise ConfigError(f"{key} must be at least 1")
    for raw in config["code_roots"]:
        if not raw.startswith("~/") or ".." in Path(raw).parts or home not in (home / raw[2:]).parents:
            raise ConfigError(f"code_roots entry {raw!r} must be a folder under your home, written ~/name")
    for raw in config["temp_roots"]:
        real = Path(raw).resolve()
        if not Path(raw).is_absolute() or real == home or real in home.parents:
            raise ConfigError(f"temp_roots entry {raw!r} must be an absolute path that does not contain your home")
    if config["temp_roots"] and not config["temp_patterns"]:
        raise ConfigError("temp_roots is set, so temp_patterns must name what may be deleted there")
    bad = sorted(set(config["caches"]) - set(CACHES))
    if bad:
        raise ConfigError(f"unknown cache(s): {', '.join(bad)}; choose from {', '.join(CACHES)}")
    return config


def printable(text: str) -> str:
    """Escape tabs, newlines, terminal codes and bad bytes, so that one item is always one line."""
    return "".join(c if c.isprintable() else repr(c)[1:-1] for c in text)


class Run:
    def __init__(self, home: Path, apply: bool):
        self.home, self.apply = home, apply
        self.items: list[dict] = []

    def add(self, verb: str, kind: str, size: int | None, path: object, detail: str = "") -> None:
        self.items.append({"verb": verb, "class": kind, "bytes": size, "path": str(path), "detail": detail})
        fields = (verb, kind, "" if size is None else str(size), str(path), detail)
        print("\t".join(map(printable, fields)), flush=True)


def scan(path: Path) -> dict:
    """Walk `path` without following links: size on disk, newest change, and reasons to leave it alone.

    Raises OSError when part of the tree cannot be read, so that it is never treated as idle."""
    top = path.lstat()
    # A folder that is itself a mount point is on another device than the folder holding it.
    # The holding folder may be reached through a link (/tmp on macOS), so compare with the real folder.
    mount = top.st_dev != path.parent.resolve().lstat().st_dev
    found = {"bytes": 0, "newest": top.st_mtime, "git": False, "mount": mount}
    seen: set[tuple[int, int]] = set()
    stack = [(str(path), top)]
    while stack:
        current, info = stack.pop()
        found["newest"] = max(found["newest"], info.st_mtime)
        if (info.st_dev, info.st_ino) not in seen:
            seen.add((info.st_dev, info.st_ino))
            found["bytes"] += info.st_blocks * 512
        if not stat.S_ISDIR(info.st_mode):
            continue
        if info.st_dev != top.st_dev:
            found["mount"] = True
            continue
        try:
            with os.scandir(current) as entries:
                names = set()
                for entry in entries:
                    names.add(entry.name)
                    try:
                        stack.append((entry.path, entry.stat(follow_symlinks=False)))
                    except FileNotFoundError:
                        continue
                # A bare repository has no .git folder, only these.
                found["git"] = found["git"] or ".git" in names or {"HEAD", "objects", "refs"} <= names
        except FileNotFoundError:
            continue
    return found


def busy_paths() -> list[str] | None:
    """Working folders, programs, open files and sockets of running processes. None means they cannot be listed."""
    if platform.system() == "Linux":
        paths = []
        for proc in Path("/proc").iterdir():
            if not proc.name.isdigit():
                continue
            for link in ("cwd", "exe"):
                try:
                    paths.append(os.readlink(proc / link))
                except OSError:
                    pass  # exited, or another user's process
            try:
                for fd in (proc / "fd").iterdir():
                    paths.append(os.readlink(fd))
            except OSError:
                pass
        # An open socket shows as socket:[number] above; the path it is bound to is listed only here.
        try:
            table = Path("/proc/net/unix").read_bytes()
        except OSError:
            return None
        for line in table.split(b"\n"):
            fields = line.split(maxsplit=7)
            if len(fields) == 8 and fields[7].startswith(b"/"):
                paths.append(os.path.realpath(os.fsdecode(fields[7])))
        return paths
    try:
        out = subprocess.run(["lsof", "-n", "-Fn"], capture_output=True, timeout=60).stdout
    except (OSError, subprocess.TimeoutExpired):
        return None
    return [line[1:] for line in out.decode("utf-8", "replace").splitlines() if line.startswith("n/")] or None


def is_busy(path: Path, busy: list[str]) -> bool:
    root = str(path.resolve())
    return any(b == root or b.startswith(root + os.sep) for b in busy)


def remove(run: Run, kind: str, path: Path, size: int, detail: str, root: Path, in_use: Path) -> None:
    """The only function that deletes cleanup targets. It checks again right before it acts."""
    if path.is_symlink() or root.resolve() not in path.resolve().parents:
        run.add("KEEP", kind, size, path, f"symlink, or not inside {root}")
        return
    busy = busy_paths()
    if busy is None:
        run.add("UNKNOWN", kind, size, path, "cannot list the files that processes have open")
    elif is_busy(in_use, busy):
        run.add("KEEP", kind, size, path, "a process is using it")
    elif not run.apply:
        run.add("WOULD-DELETE", kind, size, path, detail)
    else:
        try:
            if path.is_dir():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError as exc:
            run.add("UNKNOWN", kind, None, path, f"remove failed: {exc}")
            return
        run.add("DELETE", kind, size, path, detail)


def git(checkout: Path, *args: str) -> subprocess.CompletedProcess:
    # Inherited GIT_DIR and friends would point git at a different repository.
    env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return subprocess.run(["git", "-c", "core.fsmonitor=false", "-C", str(checkout), *args],
                          capture_output=True, text=True, errors="replace", timeout=60, env=env)


def find_checkouts(roots: list[Path], depth: int) -> list[Path]:
    found: set[Path] = set()
    for root in roots:
        frontier = [root] if root.is_dir() else []
        for _ in range(depth):
            following = []
            for folder in frontier:
                try:
                    children = [c for c in folder.iterdir() if c.is_dir() and not c.is_symlink()]
                except OSError:
                    continue
                for child in children:
                    if (child / ".git").exists():
                        found.add(child)
                    else:
                        following.append(child)
            frontier = following
    return sorted(found)


def build_dirs(checkout: Path) -> list[Path]:
    out: list[Path] = []
    frontier = [checkout]
    for _ in range(BUILD_DIR_DEPTH):
        following = []
        for folder in frontier:
            try:
                children = [c for c in folder.iterdir() if c.is_dir() and not c.is_symlink()]
            except OSError:
                continue
            for child in children:
                if child.name in BUILD_DIRS:
                    if (folder / BUILD_DIRS[child.name]).is_file():
                        out.append(child)
                elif not child.name.startswith(".") and not (child / ".git").exists():
                    following.append(child)
        frontier = following
    return sorted(out)


def git_refusal(checkout: Path, path: Path) -> str | None:
    """Why git does not allow deleting this build folder, or None when it does."""
    rel = path.relative_to(checkout)
    if git(checkout, "check-ignore", "-q", "--", str(rel)).returncode != 0:
        return "git does not ignore it"
    # An ignored parent (a data or scratch folder) makes everything under it look ignored.
    for parent in rel.parents:
        if str(parent) != "." and git(checkout, "check-ignore", "-q", "--", str(parent)).returncode != 1:
            return "it is inside an ignored folder"
    listed = git(checkout, "ls-files", "--", f":(icase,literal){rel}")
    if listed.returncode != 0 or listed.stdout.strip():
        return "it holds tracked files, or git could not list them"
    return None


def last_change(checkout: Path) -> float:
    """Newest change to any file in the checkout, or to its git HEAD, index or reflog."""
    proc = git(checkout, "rev-parse", "--show-toplevel", "--absolute-git-dir")
    if proc.returncode != 0:
        raise OSError(f"git could not read it: {proc.stderr.strip()[:200]}")
    top, gitdir = map(Path, proc.stdout.splitlines())
    # With a broken .git, git answers for a repository further up, whose ignore rules are not this folder's.
    if not top.samefile(checkout):
        raise OSError(f"git reads it as part of {top}")
    stamps = [scan(checkout)["newest"]]
    stamps += [p.lstat().st_mtime for name in ("HEAD", "index", "logs/HEAD") if (p := gitdir / name).exists()]
    return max(stamps)


def clean_build_dirs(run: Run, config: dict, now: float) -> None:
    roots = [run.home / raw[2:] for raw in config["code_roots"]]
    for checkout in find_checkouts(roots, config["checkout_depth"]):
        candidates = build_dirs(checkout)
        if not candidates:
            continue
        short = any(fnmatch.fnmatchcase(checkout.name, p) for p in config["short_idle_patterns"])
        limit = config["short_idle_days"] if short else config["idle_days"]
        try:
            idle = (now - last_change(checkout)) / 86400
            if idle < limit:
                continue
            for path in candidates:
                refusal = git_refusal(checkout, path)
                facts = None if refusal else scan(path)
                if facts and (facts["git"] or facts["mount"]):
                    refusal = "it holds a git repository or another filesystem"
                if refusal:
                    run.add("KEEP", "build_dirs", None, path, refusal)
                    continue
                detail = f"checkout idle {idle:.0f} days, limit {limit}"
                remove(run, "build_dirs", path, facts["bytes"], detail, root=run.home, in_use=checkout)
        except (OSError, subprocess.TimeoutExpired) as exc:
            run.add("UNKNOWN", "build_dirs", None, checkout, str(exc))


def clean_old_entries(run: Run, kind: str, root: Path, patterns: list[str], hours: float, now: float) -> None:
    """Delete this user's own entries directly in `root` that match and have not changed for `hours`."""
    if not root.is_dir():
        return
    try:
        entries = sorted(root.iterdir())
    except OSError as exc:
        run.add("UNKNOWN", kind, None, root, str(exc))
        return
    for entry in entries:
        if not any(fnmatch.fnmatchcase(entry.name, p) for p in patterns):
            continue
        try:
            info = entry.lstat()
            if info.st_uid != os.getuid() or not (stat.S_ISDIR(info.st_mode) or stat.S_ISREG(info.st_mode)):
                continue  # another user's, a link, a socket or a pipe
            facts = scan(entry)
        except FileNotFoundError:
            continue
        except OSError as exc:
            run.add("UNKNOWN", kind, None, entry, str(exc))
            continue
        age = (now - facts["newest"]) / 3600
        if age < hours:
            continue
        if facts["git"] or facts["mount"]:
            run.add("KEEP", kind, facts["bytes"], entry, "it holds a git repository or another filesystem")
            continue
        remove(run, kind, entry, facts["bytes"], f"unchanged for {age:.0f} hours, limit {hours:g}",
               root=root, in_use=entry)


def prune_cache(run: Run, name: str) -> None:
    kind = f"{name}_cache"
    prune, locate = CACHES[name]
    if name == "pnpm" and platform.system() == "Darwin":
        run.add("REPORT", kind, None, name, "not pruned on macOS, where pnpm clones files instead of linking them")
        return
    tool = shutil.which(name)
    if tool is None:
        run.add("REPORT", kind, None, name, "not installed")
        return
    command = " ".join([name, *prune])
    env = {**os.environ, "UV_LOCK_TIMEOUT": os.environ.get("UV_LOCK_TIMEOUT", UV_LOCK_TIMEOUT_SEC)}

    def call(args: list[str], timeout: int) -> subprocess.CompletedProcess:
        return subprocess.run([tool, *args], capture_output=True, text=True, errors="replace",
                              timeout=timeout, env=env, cwd=run.home)

    def size() -> int | None:
        try:
            return scan(cache)["bytes"] if cache else None
        except OSError:
            return None

    try:
        probe = call(locate, 60)
        cache = Path(probe.stdout.strip()) if probe.returncode == 0 and probe.stdout.strip() else None
        before = size()
        if not run.apply:
            now_size = "size unknown" if before is None else f"is {before} bytes now"
            run.add("WOULD-RUN", kind, None, cache or name, f"{command} (cache {now_size})")
            return
        proc = call(prune, CACHE_TIMEOUT_SEC)
    except subprocess.TimeoutExpired:
        run.add("UNKNOWN", kind, None, name, f"{command} timed out")
        return
    except OSError as exc:
        run.add("UNKNOWN", kind, None, name, f"{command} failed: {exc}")
        return
    # uv exits 2 when another uv process holds the cache. That is normal, and --force is never used.
    if name == "uv" and proc.returncode == 2 and "when waiting for lock on" in proc.stderr:
        run.add("KEEP", kind, None, cache or name, "in use by another uv process, try again later")
        return
    if proc.returncode != 0:
        why = (proc.stderr or proc.stdout).strip()[:300]
        run.add("UNKNOWN", kind, None, cache or name, f"{command} exited {proc.returncode}: {why}")
        return
    after = size()
    freed = max(0, before - after) if before is not None and after is not None else None
    run.add("RUN", kind, freed, cache or name, command)


def sweep(run: Run, config: dict, now: float) -> None:
    for name in config["caches"]:
        prune_cache(run, name)
    if config["xcode_derived_data_days"]:
        derived = run.home / "Library/Developer/Xcode/DerivedData"
        clean_old_entries(run, "xcode_derived_data", derived, ["*"], config["xcode_derived_data_days"] * 24, now)
    if config["code_roots"]:
        clean_build_dirs(run, config, now)
    for root in config["temp_roots"]:
        clean_old_entries(run, "temp", Path(root), config["temp_patterns"], config["temp_hours"], now)


def previewed(runs_log: Path, digest: str) -> bool:
    try:
        lines = runs_log.read_text().splitlines()
    except (OSError, UnicodeDecodeError):
        return False  # no readable history, so there was no preview
    for line in lines:
        try:
            record = json.loads(line)
            if record["mode"] == "dry-run" and record["config"] == digest and not record.get("crashed"):
                return True
        except (ValueError, KeyError, TypeError):
            continue
    return False


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="list what would be deleted (the default)")
    mode.add_argument("--apply", action="store_true", help="delete; needs an earlier dry run with the same settings")
    parser.add_argument("--config", help=f"settings file (default {DEFAULT_CONFIG})")
    args = parser.parse_args(argv)
    if os.geteuid() == 0:
        print("error: run this as your own user, not as root", file=sys.stderr)
        return EXIT_USAGE
    home = Path.home().resolve()
    try:
        config = load_config(Path(args.config) if args.config else Path(DEFAULT_CONFIG).expanduser(), home)
    except ConfigError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return EXIT_USAGE
    digest = hashlib.sha256(json.dumps(config, sort_keys=True).encode()).hexdigest()

    state = home / STATE_DIR[2:]
    runs_log, last = state / "runs.jsonl", state / "last-run.json"
    try:
        state.mkdir(parents=True, exist_ok=True)
        lock_file = open(state / "run.lock", "w")
    except OSError as exc:
        print(f"error: could not write the run record: {exc}", file=sys.stderr)
        return EXIT_RECORD_LOST
    with lock_file as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("error: another run is in progress", file=sys.stderr)
            return EXIT_UNKNOWN
        apply = args.apply
        if apply and not previewed(runs_log, digest):
            print("no dry run with these settings yet, so this is a dry run; run --apply again to delete",
                  file=sys.stderr)
            apply = False
        run = Run(home, apply)
        crashed = False
        try:
            sweep(run, config, time.time())
        except Exception as exc:  # recorded as UNKNOWN so the run still leaves a record
            crashed = True
            run.add("UNKNOWN", "run", None, home, f"crashed: {type(exc).__name__}: {exc}")
        total = sum(i["bytes"] or 0 for i in run.items if i["verb"] == ("DELETE" if apply else "WOULD-DELETE"))
        total += sum(i["bytes"] or 0 for i in run.items if i["verb"] == "RUN")
        unknown = sum(i["verb"] == "UNKNOWN" for i in run.items)
        record = {
            "mode": "apply" if apply else "dry-run",
            "config": digest,
            "finished_at": dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "bytes": total,
            "unknown": unknown,
            "crashed": crashed,
            "items": run.items,
        }
        try:
            temporary = state / "last-run.json.tmp"
            temporary.write_text(json.dumps(record, indent=1) + "\n")
            os.replace(temporary, last)
            with runs_log.open("a") as log:
                log.write(json.dumps({k: v for k, v in record.items() if k != "items"}) + "\n")
        except OSError as exc:
            # Do not leave an older, successful record looking current.
            for stale in (last, state / "last-run.json.tmp"):
                try:
                    stale.unlink(missing_ok=True)
                except OSError:
                    pass
            print(f"error: could not write the run record: {exc}", file=sys.stderr)
            return EXIT_RECORD_LOST
    print(f"{record['mode']}: {'freed' if apply else 'would delete'} {total / 1024**3:.2f} GiB, {unknown} unknown",
          file=sys.stderr)
    return EXIT_UNKNOWN if unknown else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
