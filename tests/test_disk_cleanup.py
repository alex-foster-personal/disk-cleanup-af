"""Runs the tool against a throwaway home: real git and real files, fake package managers."""

import contextlib
import io
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import disk_cleanup  # noqa: E402

OLD = time.time() - 40 * 86400
IS_ROOT = os.geteuid() == 0
# Background maintenance changes files under .git while a test compares or removes them.
NO_MAINTENANCE = {"maintenance.auto": "false", "gc.auto": "0", "gc.autoDetach": "false"}
UV_BUSY = "error: Timeout when waiting for lock on `/example/.lock`"


# The tool refuses to run as root, and containers often test as root. The tests get past that check;
# test_root_is_refused covers the check itself.
AS_USER = ("import os, runpy, sys; os.geteuid = lambda: 1000; sys.argv.pop(0); "
           "runpy.run_path(sys.argv[0], run_name='__main__')")


def tool_command(*args):
    prefix = [sys.executable, "-P", "-c", AS_USER] if IS_ROOT else [sys.executable]
    return [*prefix, str(ROOT / "disk_cleanup.py"), *args]


def age(path: Path, stamp: float = OLD) -> None:
    for folder, dirs, files in os.walk(path, topdown=False):
        for name in dirs + files:
            os.utime(os.path.join(folder, name), (stamp, stamp), follow_symlinks=False)
    os.utime(path, (stamp, stamp), follow_symlinks=False)


class Base(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.tmp = Path(scratch.name).resolve()
        self.home, self.temp, self.bin = self.tmp / "home", self.tmp / "temp", self.tmp / "bin"
        for folder in (self.home, self.temp, self.bin):
            folder.mkdir()
        for tool in ("git", "lsof"):
            if found := shutil.which(tool):
                (self.bin / tool).symlink_to(found)
        self.settings = {"code_roots": ["~/projects"], "temp_roots": [str(self.temp)],
                         "temp_patterns": ["tmp*"]}
        if IS_ROOT:  # for the tests that call main() in this process
            patcher = mock.patch.object(disk_cleanup.os, "geteuid", return_value=1000)
            patcher.start()
            self.addCleanup(patcher.stop)

    def run_tool(self, *flags):
        config = self.tmp / "config.toml"
        # JSON strings, numbers and string lists are valid TOML values.
        config.write_text("".join(f"{k} = {json.dumps(v)}\n" for k, v in self.settings.items()))
        env = {"PATH": str(self.bin), "HOME": str(self.home)}
        proc = subprocess.run(tool_command("--config", str(config), *flags),
                              capture_output=True, text=True, env=env, timeout=120)
        return proc.returncode, proc.stdout + proc.stderr

    def apply(self, expected=0):
        self.run_tool()
        rc, out = self.run_tool("--apply")
        # A run that failed or only previewed would keep everything and prove nothing.
        self.assertEqual(rc, expected, out)
        self.assertEqual(self.record()["mode"], "apply", out)
        return rc, out

    def record(self):
        return json.loads((self.home / ".local/state/disk-cleanup-af/last-run.json").read_text())

    def git(self, repo, *args):
        # Keep the developer's own git settings, hooks and GIT_DIR away from the test repositories.
        env = {k: v for k, v in os.environ.items() if not k.startswith("GIT_")}
        env.update(GIT_CONFIG_GLOBAL=os.devnull, GIT_CONFIG_NOSYSTEM="1")
        off = [arg for key, value in NO_MAINTENANCE.items() for arg in ("-c", f"{key}={value}")]
        subprocess.run(["git", "-C", str(repo), "-c", "user.name=Example Person",
                        "-c", "user.email=person@example.com", *off, *args],
                       check=True, capture_output=True, env=env)

    def git_init(self, repo, *flags):
        self.git(repo, "init", "-q", *flags)
        for key, value in NO_MAINTENANCE.items():
            self.git(repo, "config", key, value)

    def checkout(self, name="demo", ignore="target/\nnode_modules/\n", idle=True):
        repo = self.home / "projects" / name
        (repo / "target").mkdir(parents=True)
        (repo / "target" / "out.bin").write_bytes(b"x" * 8192)
        (repo / "Cargo.toml").write_text("[package]\n")
        (repo / ".gitignore").write_text(ignore)
        self.git_init(repo)
        self.git(repo, "add", ".gitignore", "Cargo.toml")
        self.git(repo, "commit", "-qm", "init")
        if idle:
            age(repo)
        return repo

    def temp_entry(self, name):
        entry = self.temp / name
        entry.mkdir()
        (entry / "data").write_text("x")
        age(entry)
        return entry


class DryRunTests(Base):
    def test_no_flag_is_a_dry_run(self):
        repo, entry = self.checkout(), self.temp_entry("tmp-a")
        for _ in range(2):
            rc, out = self.run_tool()
        self.assertEqual(rc, 0, out)
        self.assertIn("WOULD-DELETE", out)
        self.assertTrue((repo / "target").exists() and entry.exists())

    def test_first_apply_only_previews(self):
        repo = self.checkout()
        self.run_tool("--apply")
        self.assertTrue((repo / "target").exists())
        self.assertEqual(self.record()["mode"], "dry-run")
        rc, out = self.run_tool("--apply")
        self.assertEqual(rc, 0, out)
        self.assertFalse((repo / "target").exists())
        self.assertGreater(self.record()["bytes"], 0)

    def test_changed_settings_need_a_new_preview(self):
        repo = self.checkout()
        self.run_tool()
        self.settings["idle_days"] = 3
        self.run_tool("--apply")
        self.assertTrue((repo / "target").exists())
        self.assertEqual(self.record()["mode"], "dry-run")

    def test_crashed_dry_run_is_not_a_preview(self):
        config = self.tmp / "c.toml"
        config.write_text("")
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}):
            with mock.patch.object(disk_cleanup, "sweep", side_effect=RuntimeError("boom")):
                self.assertEqual(disk_cleanup.main(["--config", str(config)]), 3)
            self.assertEqual(disk_cleanup.main(["--config", str(config), "--apply"]), 0)
        self.assertEqual(self.record()["mode"], "dry-run")


class BuildDirTests(Base):
    def assert_kept(self, path):
        rc, out = self.apply()
        self.assertTrue(path.exists(), out)

    def test_recently_edited_source_keeps_build_output(self):
        repo = self.checkout()
        (repo / "Cargo.toml").write_text("[package]\n# edited\n")
        self.assert_kept(repo / "target")

    def test_short_idle_pattern(self):
        self.settings["short_idle_patterns"] = ["*-scratch"]
        normal, scratch = self.checkout("normal"), self.checkout("demo-scratch")
        for repo in (normal, scratch):
            age(repo, time.time() - 3 * 86400)
        self.apply()
        self.assertTrue((normal / "target").exists())
        self.assertFalse((scratch / "target").exists())

    def test_not_ignored(self):
        self.assert_kept(self.checkout(ignore="") / "target")

    def test_tracked_file_inside(self):
        repo = self.checkout()
        self.git(repo, "add", "-f", "target/out.bin")
        self.git(repo, "commit", "-qm", "track")
        age(repo)
        self.assert_kept(repo / "target" / "out.bin")

    def test_no_manifest(self):
        repo = self.checkout()
        (repo / "Cargo.toml").unlink()
        age(repo)
        self.assert_kept(repo / "target")

    def test_inside_ignored_folder(self):
        repo = self.checkout(ignore="data/\ntarget/\n")
        nested = repo / "data" / "set" / "target"
        nested.mkdir(parents=True)
        (nested / "song.wav").write_text("user data")
        (nested.parent / "Cargo.toml").write_text("")
        age(repo)
        self.assert_kept(nested / "song.wav")

    def test_nested_repository_inside(self):
        repo = self.checkout()
        (repo / "target" / "vendored" / ".git").mkdir(parents=True)
        age(repo)
        self.assert_kept(repo / "target")

    def test_symlinked_build_dir(self):
        # "target/" would not match a link, so ignore the bare name to get past git.
        repo = self.checkout(ignore="target\n")
        outside = self.tmp / "outside"
        outside.mkdir()
        (outside / "keep").write_text("x")
        shutil.rmtree(repo / "target")
        (repo / "target").symlink_to(outside)
        age(repo)
        self.assert_kept(outside / "keep")
        self.assertTrue((repo / "target").is_symlink())

    def test_tracked_file_under_other_letter_case(self):
        repo = self.checkout()
        (repo / "Target").mkdir(exist_ok=True)
        (repo / "Target" / "kept.txt").write_text("x")
        self.git(repo, "add", "-f", "Target/kept.txt")
        self.git(repo, "commit", "-qm", "track")
        age(repo)
        self.assert_kept(repo / "target")

    def test_broken_git_folder_inside_another_repository(self):
        self.git_init(self.home)
        (self.home / ".gitignore").write_text("*\n")
        repo = self.checkout()
        shutil.rmtree(repo / ".git")
        (repo / ".git").mkdir()
        age(repo)
        self.apply(expected=3)
        self.assertTrue((repo / "target").exists())

    def test_process_working_in_checkout(self):
        repo = self.checkout()
        holder = subprocess.Popen([sys.executable, "-c", "import time; print(1, flush=True); time.sleep(60)"],
                                  cwd=repo, stdout=subprocess.PIPE)
        self.addCleanup(holder.stdout.close)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        holder.stdout.readline()
        self.assert_kept(repo / "target")


class TempTests(Base):
    def test_only_old_matching_entries_go(self):
        old, other, fresh = self.temp_entry("tmp-old"), self.temp_entry("notes"), self.temp_entry("tmp-fresh")
        (fresh / "data").write_text("just written")
        rc, out = self.apply()
        self.assertEqual(rc, 0, out)
        self.assertFalse(old.exists())
        self.assertTrue(other.exists() and fresh.exists())

    def test_deep_recent_write_keeps_entry(self):
        entry = self.temp_entry("tmp-deep")
        (entry / "a" / "b").mkdir(parents=True)
        (entry / "a" / "b" / "log").write_text("x")
        age(entry)
        os.utime(entry / "a" / "b" / "log")
        self.apply()
        self.assertTrue(entry.exists())

    def test_entry_holding_a_repository_is_kept(self):
        entry = self.temp_entry("tmp-repo")
        (entry / "work" / ".git").mkdir(parents=True)
        age(entry)
        _, out = self.apply()
        self.assertTrue(entry.exists(), out)

    def test_entry_holding_a_bare_repository_is_kept(self):
        entry = self.temp_entry("tmp-bare")
        (entry / "project.git").mkdir()
        self.git_init(entry / "project.git", "--bare")
        age(entry)
        _, out = self.apply()
        self.assertTrue(entry.exists(), out)

    @unittest.skipUnless(sys.platform == "linux", "reads /proc/net/unix")
    def test_entry_with_a_listening_socket_is_kept(self):
        entry = self.temp_entry("tmp-sock")
        with socket.socket(socket.AF_UNIX) as server:
            server.bind(str(entry / "s"))
            server.listen()
            age(entry)
            _, out = self.apply()
        self.assertTrue(entry.exists(), out)
        self.assertIn("a process is using it", out)

    def test_entry_that_is_a_mount_point_is_kept(self):
        entry = self.temp_entry("tmp-mount")
        real = Path.lstat

        def other_device(path):
            info = real(path)
            if path != self.temp:
                return info
            fields = list(info)
            fields[2] += 1  # st_dev of the holding folder
            return os.stat_result(fields, {"st_mtime": info.st_mtime, "st_blocks": info.st_blocks})

        run = disk_cleanup.Run(self.home, apply=True)
        with mock.patch.object(Path, "lstat", other_device):
            disk_cleanup.clean_old_entries(run, "temp", self.temp, ["tmp*"], 12, time.time())
        self.assertTrue(entry.exists())
        self.assertEqual([i["verb"] for i in run.items], ["KEEP"])

    def test_symlink_is_not_followed(self):
        outside = self.tmp / "outside"
        outside.mkdir()
        (self.temp / "tmp-link").symlink_to(outside)
        age(self.temp / "tmp-link")
        self.apply()
        self.assertTrue(outside.exists() and (self.temp / "tmp-link").is_symlink())

    def test_linked_root_on_another_device_is_still_cleaned(self):
        entry = self.temp_entry("tmp-linked")
        link = self.tmp / "link"
        link.symlink_to(self.temp)
        real = Path.lstat

        def link_on_other_device(path):
            info = real(path)
            if path != link:
                return info
            fields = list(info)
            fields[2] += 1
            return os.stat_result(fields)

        run = disk_cleanup.Run(self.home, apply=True)
        with mock.patch.object(Path, "lstat", link_on_other_device):
            disk_cleanup.clean_old_entries(run, "temp", link, ["tmp*"], 12, time.time())
        self.assertFalse(entry.exists(), run.items)

    def test_another_users_entry(self):
        entry = self.temp_entry("tmp-theirs")
        run = disk_cleanup.Run(self.home, apply=True)
        with mock.patch.object(disk_cleanup.os, "getuid", return_value=os.getuid() + 1):
            disk_cleanup.clean_old_entries(run, "temp", self.temp, ["tmp*"], 12, time.time())
        self.assertTrue(entry.exists())


class CacheAndConfigTests(Base):
    def fake_uv(self, rc, stderr):
        (self.bin / "uv").write_text(
            f'#!/bin/sh\n[ "$2" = dir ] && {{ echo "{self.tmp}/cache"; exit 0; }}\n'
            f"echo '{stderr}' >&2\nexit {rc}\n")
        (self.bin / "uv").chmod(0o755)
        self.settings = {"caches": ["uv"]}

    def test_busy_uv_cache_is_kept(self):
        self.fake_uv(2, UV_BUSY)
        rc, out = self.apply()
        self.assertEqual(rc, 0, out)
        self.assertEqual(self.record()["items"][0]["verb"], "KEEP")

    def test_failed_prune_is_unknown(self):
        self.fake_uv(2, "error: something else")
        rc, out = self.apply(expected=3)
        self.assertEqual(rc, 3, out)
        self.assertEqual(self.record()["items"][0]["verb"], "UNKNOWN")

    def test_root_is_refused(self):
        with mock.patch.object(disk_cleanup.os, "geteuid", return_value=0):
            with mock.patch.object(disk_cleanup, "sweep") as sweep:
                self.assertEqual(disk_cleanup.main(["--apply"]), 2)
        sweep.assert_not_called()

    def test_one_item_is_one_line(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            disk_cleanup.Run(self.home, apply=False).add("KEEP", "temp", None, "a\nb\udcff", "c\td")
        self.assertEqual(out.getvalue(), "KEEP\ttemp\t\ta\\nb\\udcff\tc\\td\n")

    def test_unusable_state_folder(self):
        self.settings = {}
        (self.home / ".local").write_text("a file where a folder is needed")
        rc, out = self.run_tool()
        self.assertEqual(rc, 4, out)
        self.assertNotIn("Traceback", out)

    def test_missing_config(self):
        proc = subprocess.run(tool_command(), capture_output=True, text=True,
                              env={"HOME": str(self.home)})
        self.assertEqual(proc.returncode, 2)
        self.assertIn("config.example.toml", proc.stderr)

    def test_bad_settings_are_refused(self):
        for settings in ({"typo": 1}, {"code_roots": ["/"]}, {"code_roots": ["~/../x"]},
                         {"code_roots": ["~//srv"]}, {"code_roots": ["~/."]},
                         {"temp_roots": ["/"], "temp_patterns": ["*"]}, {"temp_roots": ["/tmp"]},
                         {"idle_days": 0}, {"caches": ["other"]}):
            with self.subTest(settings=settings):
                self.settings = settings
                self.assertEqual(self.run_tool()[0], 2)

    def test_example_config_loads(self):
        # The example cleans /tmp, so the home used here must not be inside it.
        config = disk_cleanup.load_config(ROOT / "config.example.toml", Path("/home/example"))
        self.assertEqual(config["idle_days"], 14)

    def test_failed_record_write_removes_stale_record(self):
        self.settings = {}
        self.run_tool()
        (self.home / ".local/state/disk-cleanup-af/last-run.json.tmp").mkdir()
        rc, out = self.run_tool()
        self.assertEqual(rc, 4, out)
        self.assertFalse((self.home / ".local/state/disk-cleanup-af/last-run.json").exists())


@unittest.skipUnless(shutil.which("uv"), "needs uv")
class RealUvTests(Base):
    def test_live_uv_run_keeps_the_cache(self):
        (self.bin / "uv").symlink_to(shutil.which("uv"))
        self.settings = {"caches": ["uv"]}
        env = {"HOME": str(self.home), "UV_CACHE_DIR": str(self.tmp / "cache"), "UV_LOCK_TIMEOUT": "2",
               "UV_PYTHON": sys.executable, "UV_PYTHON_DOWNLOADS": "never"}
        with mock.patch.dict(os.environ, env):
            holder = subprocess.Popen(
                [shutil.which("uv"), "run", "--no-project", "python", "-c",
                 "import time; print(1, flush=True); time.sleep(60)"],
                stdout=subprocess.PIPE, start_new_session=True, cwd=self.tmp)
            try:
                self.assertEqual(holder.stdout.readline().strip(), b"1")
                config = self.tmp / "c.toml"
                config.write_text('caches = ["uv"]\n')
                with mock.patch.dict(os.environ, {"PATH": str(self.bin)}):
                    for flag in ("--dry-run", "--apply"):
                        proc = subprocess.run(
                            tool_command("--config", str(config), flag),
                            capture_output=True, text=True, timeout=60)
            finally:
                os.killpg(holder.pid, 9)  # only the holder this test started
                holder.wait()
                holder.stdout.close()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertIn("KEEP\tuv_cache", proc.stdout)


if __name__ == "__main__":
    unittest.main()
