"""The shared rules' tests: paths, safe file operations, the settings file, and the worker's public key.

    python3 -m unittest discover -s tests -v
"""
import json
import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from support import PEM_HEAD, PEM_TAIL, SKILL, PoolTestCase, config, fake_key, paths
from muse_pool import keys


class PathRuleTests(unittest.TestCase):
    def test_paths_that_are_accepted(self):
        cases = {"a": ["a"], "a/b": ["a", "b"], "dir/sub/file.txt": ["dir", "sub", "file.txt"], ".hidden": [".hidden"],
                 "with space/ü.txt": ["with space", "ü.txt"], "a.b.c": ["a.b.c"], "a" * 255: ["a" * 255],
                 "/".join("d" * 8): ["d"] * 8, "é" * 127: ["é" * 127], "...": ["..."], "a;b$(c)`d`*": ["a;b$(c)`d`*"]}
        for text, parts in cases.items():
            with self.subTest(path=text[:30]):
                self.assertEqual(paths.split_relpath(text), parts)

    def test_paths_that_are_refused(self):
        cases = ["", "/abs", "a//b", "a/", "/", "./a", "a/./b", "../a", "a/../b", "a/..", "..", ".", "x" * 256,
                 "/".join("d" * 9), "a\x00b", "a\nb", "a\tb", "a\x7fb", "\x1b[31m", "a\udc80b", "é" * 128, None, b"x", 5]
        for text in cases:
            with self.subTest(path=repr(text)[:30]):
                with self.assertRaises(paths.Refused):
                    paths.split_relpath(text)

    def test_task_ids(self):
        for good in ("abc", "a-b", "0" * 64, "task-20260115-051102-a1b2c3", "1-2"):
            self.assertEqual(paths.check_id(good), good)
        for bad in ("ab", "a" * 65, "-ab", "Abc", "a_b", "a b", "abc\n", "abc ", "../abc", "", "ab/c", "ä-b", None, 5):
            with self.subTest(task_id=repr(bad)):
                with self.assertRaises(paths.Refused):
                    paths.check_id(bad)

    def test_clean_makes_one_short_line(self):
        self.assertEqual(paths.clean("a\nb\tc\x1b[0m"), "a?b?c?[0m")
        self.assertEqual(len(paths.clean("x" * 500)), 80)
        self.assertEqual(paths.clean("x" * 500, 10), "x" * 9 + "…")


class FileOperationTests(PoolTestCase):
    def test_open_regular_never_follows_a_symlink_or_opens_a_special_file(self):
        real = self.file("real.txt", b"real")
        os.symlink(real, self.home / "link.txt")
        os.mkfifo(self.home / "pipe")
        with paths.open_regular(real) as stream:
            self.assertEqual(stream.read(), b"real")
        for name in ("link.txt", "pipe", "."):
            with self.subTest(name=name):
                with self.assertRaises(paths.Refused):
                    paths.open_regular(self.home / name)
        with self.assertRaises(FileNotFoundError):
            paths.open_regular(self.home / "missing")

    def test_walk_to_file_checks_every_part(self):
        self.file("in/a/b.txt", b"x")
        base = self.home / "in"
        self.assertEqual(paths.walk_to_file(base, ["a", "b.txt"]), base / "a" / "b.txt")
        os.symlink(base / "a", base / "linked")
        for parts in (["linked", "b.txt"], ["a"], ["a", "missing"], ["nothing", "x"]):
            with self.subTest(parts=parts):
                with self.assertRaises(paths.Refused):
                    paths.walk_to_file(base, parts)
        with self.assertRaises(paths.Refused):
            paths.walk_to_file(self.home / "nonexistent", ["x"])

    def test_files_under_lists_regular_files_in_name_order_and_refuses_anything_else(self):
        self.file("t/b.txt", b"bb")
        self.file("t/a/z.txt", b"z")
        self.file("t/a/y.txt", b"yy")
        found = paths.files_under(self.home / "t")
        self.assertEqual([(relative, size) for relative, _, size in found], [("a/y.txt", 2), ("a/z.txt", 1), ("b.txt", 2)])
        self.assertEqual(paths.files_under(self.home / "none"), [], "a folder that is not there holds no files")
        for label, make in (("symlink to a file", lambda: os.symlink(self.home / "t" / "b.txt", self.home / "t" / "l")),
                            ("symlink to a folder", lambda: os.symlink(self.home / "t" / "a", self.home / "t" / "ld")),
                            ("fifo", lambda: os.mkfifo(self.home / "t" / "pipe"))):
            with self.subTest(label):
                make()
                with self.assertRaises(paths.Refused):
                    paths.files_under(self.home / "t")
                for leftover in ("l", "ld", "pipe"):
                    if os.path.lexists(self.home / "t" / leftover):
                        os.unlink(self.home / "t" / leftover)
        os.symlink(self.home / "t", self.home / "tlink")
        with self.assertRaises(paths.Refused):
            paths.files_under(self.home / "tlink")

    def test_files_under_refuses_names_and_depths_the_gate_could_not_serve(self):
        self.file("d/" + "/".join("x" * 8) + "/f", b"1")                     # 10 levels
        with self.assertRaises(paths.Refused):
            paths.files_under(self.home / "d")
        shutil.rmtree(self.home / "d")
        self.file("e/new\nline", b"1")
        with self.assertRaises(paths.Refused):
            paths.files_under(self.home / "e")

    def test_atomic_write_writes_whole_and_private(self):
        target = self.home / "f.txt"
        paths.atomic_write(target, b"first")
        paths.atomic_write(target, b"second")
        self.assertEqual(target.read_bytes(), b"second")
        self.assertEqual(stat.S_IMODE(os.stat(target).st_mode), 0o600)
        self.assertEqual(sorted(path.name for path in self.home.iterdir() if path.name != "muse-pool-test"), ["f.txt"])

    def test_atomic_write_that_fails_keeps_the_old_file_and_leaves_no_temporary_file(self):
        target = self.home / "f.txt"
        paths.atomic_write(target, b"old")
        with mock.patch("os.replace", side_effect=OSError(28, "No space left on device")):
            with self.assertRaises(OSError):
                paths.atomic_write(target, b"new")
        self.assertEqual(target.read_bytes(), b"old")
        self.assertEqual([path.name for path in self.home.iterdir()], ["f.txt"])

    def test_atomic_write_does_not_write_through_a_symlink_or_over_a_folder(self):
        victim = self.file("victim.txt", b"keep")
        os.symlink(victim, self.home / "link")
        (self.home / "folder").mkdir()
        for name in ("link", "folder"):
            with self.subTest(name=name):
                with self.assertRaises(paths.Refused):
                    paths.atomic_write(self.home / name, b"x")
        self.assertEqual(victim.read_bytes(), b"keep")

    def test_make_private_folders_makes_each_missing_level_with_mode_0700(self):
        paths.make_private_folders(self.home / "a" / "b" / "c")
        for level in ("a", "a/b", "a/b/c"):
            self.assertEqual(stat.S_IMODE(os.stat(self.home / level).st_mode), 0o700, level)
        (self.home / "open").mkdir(mode=0o755)
        paths.make_private_folders(self.home / "open" / "inner")
        self.assertEqual(stat.S_IMODE(os.stat(self.home / "open").st_mode), 0o755, "a folder that is there keeps its mode")
        paths.make_private_folders(self.home / "a")                       # nothing to do, and no error

    def test_sha256_of_reads_a_regular_file_only(self):
        self.file("f", b"abc")
        self.assertEqual(paths.sha256_of(self.home / "f"), "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")
        os.symlink(self.home / "f", self.home / "l")
        with self.assertRaises(paths.Refused):
            paths.sha256_of(self.home / "l")

    def test_task_folders_lists_only_folders_named_like_ids(self):
        queue = self.home / "q"
        queue.mkdir()
        for name in ("task-b", "task-a"):
            (queue / name).mkdir()
        (queue / "task-file").write_text("x")
        (queue / "Bad").mkdir()
        os.symlink(queue / "task-a", queue / "task-link")
        self.assertEqual(paths.task_folders(queue), ["task-a", "task-b"])
        self.assertEqual(paths.task_folders(self.home / "missing"), [])

    def test_last_touch_and_mark_touched_use_task_md(self):
        folder = self.home / "task-one"
        folder.mkdir()
        (folder / "task.md").write_text("x")
        old = 1_700_000_000
        os.utime(folder / "task.md", (old, old))
        self.assertEqual(paths.last_touch(folder), old)
        paths.mark_touched(folder)
        self.assertGreater(paths.last_touch(folder), old + 1000)
        (folder / "task.md").unlink()
        os.utime(folder, (old, old))
        self.assertEqual(paths.last_touch(folder), old, "a task without task.md is dated by its folder")
        paths.mark_touched(folder)
        self.assertGreater(paths.last_touch(folder), old + 1000)


class SettingsTests(PoolTestCase):
    def load(self, *entries):
        return self.settings(*entries)

    def test_a_worker_with_only_a_name_is_a_gate_worker_with_a_root_in_the_home_folder(self):
        worker, = self.load("muse-2")
        self.assertEqual((worker.name, worker.kind, worker.enabled, worker.files), ("muse-2", "gate", True, None))
        self.assertEqual(worker.root, self.home / "muse-pool" / "muse-2")

    def test_roots_may_start_with_a_tilde_or_be_absolute(self):
        a, b = self.load({"name": "w-one", "root": "~/queues/one"}, {"name": "w-two", "root": str(self.home / "queues" / "two")})
        self.assertEqual((a.root, b.root), (self.home / "queues" / "one", self.home / "queues" / "two"))

    def test_a_shell_worker_needs_a_root_and_has_files(self):
        worker, = self.load({"name": "legacy", "kind": "shell", "root": "~/legacy-queue"})
        self.assertEqual((worker.kind, worker.files), ("shell", self.home / "muse-pool" / "legacy"))
        worker, = self.load({"name": "legacy", "kind": "shell", "root": "~/legacy-queue", "files": "~/legacy-files"})
        self.assertEqual(worker.files, self.home / "legacy-files")
        with self.assertRaisesRegex(config.SettingsError, "needs a root"):
            self.load({"name": "legacy", "kind": "shell"})

    def test_settings_that_are_refused(self):
        cases = {
            "an unknown key": ({"name": "muse-2", "color": "red"}, "not one of"),
            "a bad name": ({"name": "Muse 2"}, "name matches"),
            "a name with a newline": ({"name": "muse-2\n"}, "name matches"),
            "no name": ({"kind": "gate"}, "name matches"),
            "a bad kind": ({"name": "muse-2", "kind": "ssh"}, "kind is one of"),
            "enabled as text": ({"name": "muse-2", "enabled": "yes"}, "enabled is true or false"),
            "a note that is not text": ({"name": "muse-2", "note": 5}, "note is text"),
            "files on a gate worker": ({"name": "muse-2", "files": "~/f"}, "only a shell worker has files"),
            "a relative root": ({"name": "muse-2", "root": "queues/two"}, "absolute path"),
            "a root that is not text": ({"name": "muse-2", "root": 5}, "is a path"),
            "a worker that is not an object": (5, "a worker is an object"),
        }
        for label, (entry, message) in cases.items():
            with self.subTest(label):
                with self.assertRaisesRegex(config.SettingsError, message):
                    self.load(entry)

    def test_a_pool_with_no_workers_or_the_wrong_shape_is_refused(self):
        for data in ({"workers": []}, {"workers": "x"}, {}, [], "x"):
            with self.subTest(data=data):
                with self.assertRaises(config.SettingsError):
                    config.workers_from(data)

    def test_two_workers_may_not_share_a_name_or_a_folder(self):
        with self.assertRaisesRegex(config.SettingsError, "listed twice"):
            self.load("muse-2", "muse-2")
        cases = [({"name": "a-one", "root": "~/q"}, {"name": "b-one", "root": "~/q"}),
                 ({"name": "a-one", "root": "~/q"}, {"name": "b-one", "root": "~/q/inner"}),
                 ({"name": "a-one", "root": "~/q/inner"}, {"name": "b-one", "root": "~/q"}),
                 ({"name": "a-one", "kind": "shell", "root": "~/s", "files": "~/f"}, {"name": "b-one", "root": "~/f/x"}),
                 ({"name": "a-one", "kind": "shell", "root": "~/s", "files": "~/s2"}, {"name": "b-one", "kind": "shell", "root": "~/t", "files": "~/s2"})]
        for first, second in cases:
            with self.subTest(first=first, second=second):
                with self.assertRaisesRegex(config.SettingsError, "same or inside one another"):
                    self.load(first, second)
        self.load({"name": "a-one", "root": "~/q"}, {"name": "b-one", "root": "~/q2"})       # siblings are fine

    def test_the_settings_file_is_read_from_the_environment_or_the_default_place(self):
        self.assertEqual(config.settings_path(), self.home / ".config" / "muse-pool" / "workers.json")
        other = self.home / "elsewhere.json"
        other.write_text(json.dumps({"workers": [{"name": "muse-9"}]}))
        with mock.patch.dict(os.environ, {"MUSE_POOL_CONFIG": str(other)}):
            self.assertEqual(config.settings_path(), other)
            self.assertEqual([worker.name for worker in config.load_settings()], ["muse-9"])
        with mock.patch.dict(os.environ, {"MUSE_POOL_CONFIG": "~/tilde.json"}):
            self.assertEqual(config.settings_path(), self.home / "tilde.json")

    def test_a_missing_or_unreadable_file_says_so_without_quoting_it(self):
        with self.assertRaises(config.SettingsError) as caught:
            config.load_settings()
        self.assertTrue(caught.exception.missing)
        self.assertIn("muse-task init", str(caught.exception))
        config.settings_path().parent.mkdir(parents=True)
        config.settings_path().write_text('{"workers": [ "secret-text-in-the-file"')
        with self.assertRaises(config.SettingsError) as caught:
            config.load_settings()
        self.assertFalse(caught.exception.missing)
        self.assertNotIn("secret-text", str(caught.exception))

    def test_read_raw_is_an_empty_pool_when_there_is_no_file(self):
        self.assertEqual(config.read_raw(), {"workers": []})

    def test_ids_are_matched_whole(self):
        self.assertTrue(config.is_id("muse-2"))
        for bad in ("muse-2\n", "muse-2 ", "\nmuse-2", "Muse-2", None, 2):
            self.assertFalse(config.is_id(bad), repr(bad))

    def test_times_are_utc_to_the_second(self):
        moment = config.parse_iso("2026-01-15T05:11:02Z")
        self.assertEqual(config.iso(moment), "2026-01-15T05:11:02Z")
        for bad in ("2026-01-15T05:11:02", "2026-01-15 05:11:02Z", "2026-01-15T05:11:02+00:00", "2026-01-15T05:11:02.5Z",
                    "2026-01-15T05:11:02Z\n", "yesterday", "", None, 5):
            self.assertIsNone(config.parse_iso(bad), repr(bad))

    def test_the_example_settings_load_and_hold_nothing_personal(self):
        example = SKILL / "workers.example.json"
        data = json.loads(example.read_text())
        workers = config.workers_from(data)
        self.assertGreaterEqual(len(workers), 2)
        self.assertIn("shell", [worker.kind for worker in workers], "the example shows the shell kind too")
        for worker in workers:
            for folder in worker.folders():
                self.assertTrue(str(folder).startswith(str(self.home)), "folders in the example are under ~/")


class KeyTests(unittest.TestCase):
    def test_a_good_key_gives_its_base64_a_comment_and_its_fingerprint(self):
        line = fake_key(seed=7, comment="muse-2")
        key, comment, fingerprint = keys.parse_public_key(line, "muse-2", "2026-01-15")
        self.assertEqual(line.split()[1], key)
        self.assertEqual(comment, "muse-2")
        self.assertRegex(fingerprint, r"^SHA256:[A-Za-z0-9+/]{43}$")

    def test_the_comment_is_the_workers_own_or_a_made_up_one(self):
        cases = {"muse-2": "muse-2", "muse-2-laptop": "muse-2-laptop", "muse-2@example.com": "muse-2@example.com",
                 "someone@elsewhere": "muse-2-2026-01-15", "muse-3": "muse-2-2026-01-15", "": "muse-2-2026-01-15",
                 "muse-2 two words": "muse-2-2026-01-15", "muse-2;rm": "muse-2-2026-01-15", 'muse-2"x': "muse-2-2026-01-15",
                 "muse-2" + "x" * 100: "muse-2-2026-01-15"}
        for given, expected in cases.items():
            with self.subTest(comment=given):
                self.assertEqual(keys.parse_public_key(fake_key(comment=given), "muse-2", "2026-01-15")[1], expected)

    def test_windows_line_endings_and_blank_lines_are_fine(self):
        line = fake_key(comment="muse-2").strip()
        for text in (line + "\r\n", "\n\n" + line + "\n\n", "  " + line + "  "):
            self.assertEqual(keys.parse_public_key(text, "muse-2", "d")[0], line.split()[1])

    def test_keys_and_texts_that_are_refused(self):
        good = fake_key().strip()
        blob = good.split()[1]
        cases = {
            "nothing": "",
            "blank": "  \n\n",
            "two keys": good + "\n" + fake_key(seed=9).strip(),
            "an rsa key": "ssh-rsa " + blob + " x",
            "an ecdsa key": "ecdsa-sha2-nistp256 " + blob + " x",
            "a security key": "sk-ssh-ed25519" + chr(64) + "openssh.com " + blob + " x",       # chr(64): no address-like text in a file
            "options before the key": 'restrict,command="x" ' + good,
            "a bare option": "restrict " + good,
            "only a type": "ssh-ed25519",
            "base64 with junk": "ssh-ed25519 " + blob[:10] + "!!" + blob[10:],
            "base64 that is not whole": "ssh-ed25519 " + blob[:-3],
            "a blob that is too short": "ssh-ed25519 " + "AAAA" * 5,
            "a blob of another type": "ssh-ed25519 AAAAB3NzaC1yc2EAAAADAQABAAABAQ",
            "a private key": PEM_HEAD + "\nb3BlbnNzaC1rZXktdjEAAAAA\n" + PEM_TAIL,
        }
        for label, text in cases.items():
            with self.subTest(label):
                with self.assertRaises(paths.Refused) as caught:
                    keys.parse_public_key(text, "muse-2", "d")
                self.assertNotIn(blob, str(caught.exception), "the key is never echoed")

    def test_a_private_key_is_refused_without_quoting_any_of_it(self):
        secret = "b3BlbnNzaC1rZXktdjEAAAAABG5vbmUAAAAEbm9uZQAAAAAAAAABAAAAMwAAAAtzc2gtZW"
        with self.assertRaises(paths.Refused) as caught:
            keys.parse_public_key(f"{PEM_HEAD}\n{secret}\n{PEM_TAIL}\n", "muse-2", "d")
        self.assertNotIn(secret[:20], str(caught.exception))
        self.assertIn("private key", str(caught.exception))

    @unittest.skipUnless(shutil.which("ssh-keygen"), "needs ssh-keygen to make a real key")
    def test_the_fingerprint_is_the_one_ssh_keygen_shows(self):
        with tempfile.TemporaryDirectory() as folder:
            subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", "muse-2", "-f", os.path.join(folder, "k")], check=True)
            public = Path(folder, "k.pub").read_text()
            shown = subprocess.run(["ssh-keygen", "-l", "-f", os.path.join(folder, "k.pub")], capture_output=True, text=True, check=True).stdout
        key, comment, fingerprint = keys.parse_public_key(public, "muse-2", "d")
        self.assertEqual(fingerprint, shown.split()[1])
        self.assertEqual(comment, "muse-2")

    def test_the_authorized_keys_line(self):
        line = keys.authorized_line("muse-2", "/opt/pool/bin/muse-gate", "AAAA", "muse-2-d")
        self.assertEqual(line, 'restrict,command="/opt/pool/bin/muse-gate muse-2" ssh-ed25519 AAAA muse-2-d')
        self.assertNotIn("\n", line)

    def test_the_line_sets_the_settings_path_when_it_is_not_the_default_place(self):
        line = keys.authorized_line("muse-2", "/opt/pool/bin/muse-gate", "AAAA", "c", config_path="/etc/pool.json")
        self.assertEqual(line, 'restrict,command="env MUSE_POOL_CONFIG=/etc/pool.json /opt/pool/bin/muse-gate muse-2" ssh-ed25519 AAAA c')

    def test_a_path_with_a_space_is_quoted_for_the_shell_and_a_path_with_a_quote_is_refused(self):
        line = keys.authorized_line("muse-2", "/opt/my pool/bin/muse-gate", "AAAA", "c")
        self.assertIn("command=\"'/opt/my pool/bin/muse-gate' muse-2\"", line)
        for bad in ('/opt/a"b/muse-gate', "/opt/a\\b/muse-gate", "/opt/a\nb/muse-gate", "/opt/it's/muse-gate"):
            with self.subTest(path=bad):
                with self.assertRaises(paths.Refused):
                    keys.authorized_line("muse-2", bad, "AAAA", "c")


if __name__ == "__main__":
    unittest.main()
