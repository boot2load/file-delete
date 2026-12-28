"""Tests for the dedupe scripts. No third-party packages:

    python3 -m unittest discover tests

Every test works in its own temporary folder. The home folder is replaced by a
temporary one and Finder is never called, so the real Trash is never touched.
"""

import contextlib
import csv
import importlib.util
import io
import os
import random
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO = Path(__file__).resolve().parent.parent
sys.dont_write_bytecode = True


def load(name):
    spec = importlib.util.spec_from_file_location(name, REPO / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class Base(unittest.TestCase):
    """Runs a script's main() on a temporary folder."""

    script = None               # set by the classes at the end of this file

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        top = Path(tmp.name).resolve()
        self.root, self.home = top / "root", top / "home"
        self.root.mkdir()
        (self.home / ".Trash").mkdir(parents=True)
        self.d = load(self.script)
        self.finder_calls = []

        real_run = subprocess.run

        def run(cmd, *args, **kwargs):
            if cmd[0] == "osascript":       # Finder says no: the fallback is used
                self.finder_calls.append(cmd)
                return subprocess.CompletedProcess(cmd, 1, "", "not allowed")
            return real_run(cmd, *args, **kwargs)

        for patch in (mock.patch.object(self.d.subprocess, "run", run),
                      mock.patch.object(self.d.Path, "home", lambda: self.home)):
            patch.start()
            self.addCleanup(patch.stop)

    def put(self, files):
        for name, text in files.items():
            p = self.root / name
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(text)

    def dedupe(self, *args, answer=None):
        """Returns the printed output; .code holds the exit code."""
        out, self.code = io.StringIO(), 0
        ask = mock.Mock(side_effect=AssertionError("asked for confirmation")
                        if answer is None else None, return_value=answer)
        self.d.hash_file.cache_clear()
        with mock.patch.object(sys, "argv", ["dedupe", str(self.root), *map(str, args)]), \
                mock.patch("builtins.input", ask), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            try:
                self.d.main()
            except SystemExit as e:
                self.code = e.code
        return out.getvalue()

    def delete(self, *args):
        return self.dedupe("--delete", "--permanent", "--yes", *args)

    def left(self):
        return {str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file()}

    def contents(self):
        return {p.read_bytes() for p in self.root.rglob("*")
                if p.is_file() and p.stat().st_size}


class CommonTests:
    """What every version of the script must do."""

    # ----- nothing happens by accident -----

    def test_reports_only_without_delete(self):
        self.put({"a.txt": "same", "b.txt": "same", "X/f.txt": "1", "Y/f.txt": "1"})
        before = self.left()
        out = self.dedupe()
        self.assertIn("REMOVE", out)
        self.assertIn("Dry run", out)
        self.assertEqual(self.left(), before)

    def test_only_yes_confirms(self):
        self.put({"a.txt": "same", "b.txt": "same"})
        for answer in ("", "y", "no"):
            self.assertIn("Cancelled", self.dedupe("--delete", "--permanent", answer=answer))
            self.assertEqual(self.left(), {"a.txt", "b.txt"})
        self.dedupe("--delete", "--permanent", answer="yes")
        self.assertEqual(len(self.left()), 1)

    def test_rejects_options_that_do_not_go_together(self):
        for args in (["--fast"], ["--no-folders", "--folders-only"],
                     ["--folders-only", "--no-recursive"]):
            self.dedupe(*args)
            self.assertEqual(self.code, 2, args)

    # ----- files -----

    def test_keeps_the_name_without_a_copy_number(self):
        self.put({"photo copy.jpg": "p", "photo (1).jpg": "p", "photo.jpg": "p", "photo 2.jpg": "p"})
        self.delete()
        self.assertEqual(self.left(), {"photo.jpg"})

    def test_same_size_but_different_content_stays(self):
        self.put({"a.txt": "abc", "b.txt": "abd"})
        self.assertIn("No duplicates found", self.delete())
        self.assertEqual(self.left(), {"a.txt", "b.txt"})

    def test_difference_after_the_quick_hash_is_noticed(self):
        start = "x" * self.d.PARTIAL
        self.put({"a.bin": start + "1", "b.bin": start + "2", "c.bin": start + "1"})
        self.delete()
        self.assertEqual(self.left(), {"a.bin", "b.bin"})

    def test_match_name_leaves_unrelated_names(self):
        self.put({"a.txt": "same", "a copy.txt": "same", "other.txt": "same"})
        self.delete("--match", "name")
        self.assertEqual(self.left(), {"a.txt", "other.txt"})

    def test_keep_oldest_and_newest(self):
        for strategy, kept in (("oldest", "z.txt"), ("newest", "a.txt")):
            self.put({"a.txt": "same", "z.txt": "same"})
            with mock.patch.object(self.d, "created", lambda p: {"z.txt": 1, "a.txt": 2}[p.name]):
                self.delete("--keep", strategy)
            self.assertEqual(self.left(), {kept})

    def test_min_size_and_no_recursive(self):
        self.put({"a.txt": "12", "b.txt": "12", "sub/c.txt": "12"})
        self.assertIn("No duplicates found", self.delete("--min-size", "3"))
        self.delete("--no-recursive")
        self.assertEqual(self.left(), {"a.txt", "sub/c.txt"})

    # ----- folders -----

    def test_duplicate_folder_is_removed_whole(self):
        self.put({"Photos/a.jpg": "1", "Photos/in/b.jpg": "2",
                  "Photos copy/a.jpg": "1", "Photos copy/in/b.jpg": "2"})
        out = self.delete()
        self.assertEqual(self.left(), {"Photos/a.jpg", "Photos/in/b.jpg"})
        self.assertFalse((self.root / "Photos copy").exists())
        self.assertEqual(out.count("REMOVE"), 1)        # only the top-most folder is listed

    def test_folders_with_one_difference_stay(self):
        self.put({"A/a.txt": "1", "A/b.txt": "2", "B/a.txt": "1", "B/b.txt": "3"})
        self.assertIn("No duplicates found", self.delete("--folders-only"))

    def test_folder_with_something_unseen_is_never_removed_whole(self):
        def hidden(d):
            (d / ".secret").write_text("only here")

        def symlink(d):
            (d / "link").symlink_to(self.root)

        def package(d):
            (d / "Tool.app").mkdir()
            (d / "Tool.app" / "run").write_text("only here")

        for i, add in enumerate((hidden, symlink, package)):
            with self.subTest(add.__name__):
                self.put({f"{i}/A/a.txt": f"{i}", f"{i}/A copy/a.txt": f"{i}"})
                add(self.root / f"{i}/A copy")
                self.delete("--folders-only")
                self.assertTrue((self.root / f"{i}/A copy/a.txt").exists())

    def test_packages_are_not_deduplicated_inside(self):
        files = {"One.app/run": "same", "One.app/run 2": "same", "Lib.photoslibrary/x": "same"}
        self.put(files)
        self.delete()
        self.assertEqual(self.left(), set(files))

    # ----- --prefer -----

    def test_prefer_wins_over_the_name(self):
        self.put({"a.txt": "f", "Main/a copy 2.txt": "f", "D/x.txt": "d", "Main/D copy/x.txt": "d"})
        self.delete("--prefer", self.root / "Main")
        self.assertEqual(self.left(), {"Main/a copy 2.txt", "Main/D copy/x.txt"})

    def test_prefer_inside_a_duplicate_folder_keeps_the_last_copy(self):
        # Used to remove every copy of song.txt: Main and Music/Main in favour of
        # Old Music/Main, and then Old Music as a duplicate of Music.
        self.put({"Main/song.txt": "song",
                  "Music/Main/song.txt": "song", "Music/x.txt": "x",
                  "Old Music/Main/song.txt": "song", "Old Music/x.txt": "x"})
        out = self.delete("--prefer", self.root / "Old Music" / "Main")
        self.assertEqual(self.left(), {"Old Music/Main/song.txt", "Old Music/x.txt"})
        self.assertNotIn("could not remove", out)

    def test_random_trees_never_lose_the_last_copy(self):
        """Whatever the layout and options, one copy of each content survives."""
        top = self.root
        for seed in range(400):
            rng = random.Random(seed)
            self.root = top / str(seed)
            self.root.mkdir()
            self.put(random_tree(rng))
            folders = sorted(p for p in self.root.rglob("*") if p.is_dir())
            args = rng.choice([[], ["--keep", "oldest"], ["--keep", "newest"],
                               ["--folders-only"], ["--no-folders"], ["--match", "name"]])
            if rng.random() < 0.7:
                args = args + ["--prefer", rng.choice(folders)]
            before = self.contents()
            out = self.delete(*args)
            self.assertEqual(self.contents(), before, f"seed {seed}, {args}\n{out}")
            self.assertNotIn("could not remove", out)

    # ----- removal and report -----

    def test_trash_fallback_never_overwrites(self):
        (self.home / ".Trash" / "a copy.txt").write_text("older item")
        self.put({"a.txt": "same", "a copy.txt": "same"})
        self.dedupe("--delete", "--yes")
        self.assertEqual(self.left(), {"a.txt"})
        self.assertEqual(len(self.finder_calls), 1)     # Finder is always tried first
        self.assertEqual({p.name: p.read_text() for p in (self.home / ".Trash").iterdir()},
                         {"a copy.txt": "older item", "a copy 1.txt": "same"})

    def test_log_lists_what_is_kept_and_removed(self):
        self.put({"a.txt": "same", "a copy.txt": "same"})
        log = self.home / "report.csv"
        self.dedupe("--log", log)
        with open(log, newline="") as f:
            rows = [(r["kind"], r["action"], Path(r["path"]).name) for r in csv.DictReader(f)]
        self.assertEqual(rows, [("file", "keep", "a.txt"), ("file", "remove", "a copy.txt")])


class PlaceholderTests:
    """Empty leftovers of an interrupted copy (dedupe_v2 and later)."""

    def test_empty_copy_goes_when_the_real_file_is_there(self):
        self.put({"photo.jpeg": "data", "photo 6.jpeg": "", "photo (1).jpeg": ""})
        self.delete()
        self.assertEqual(self.left(), {"photo.jpeg"})

    def test_placeholder_without_a_real_file_is_only_reported(self):
        self.put({"scan 6.pdf": ""})
        self.assertIn("KEEP", self.delete())
        self.assertEqual(self.left(), {"scan 6.pdf"})
        self.delete("--empty-orphans")
        self.assertEqual(self.left(), set())

    def test_ordinary_empty_files_stay(self):
        files = {"notes.txt": "", "pkg/__init__.py": ""}
        self.put(files)
        self.delete("--empty-orphans")
        self.assertEqual(self.left(), set(files))

    def test_no_empty_skips_the_step(self):
        self.put({"photo.jpeg": "data", "photo 6.jpeg": ""})
        self.delete("--no-empty")
        self.assertEqual(self.left(), {"photo.jpeg", "photo 6.jpeg"})


class V3PlaceholderTests:
    """Empty copies of folders and apps, and numbers after the extension (dedupe_v3)."""

    def test_copy_number_after_the_extension(self):
        self.put({"x.torrent": "data", "x.torrent 6": ""})
        self.delete()
        self.assertEqual(self.left(), {"x.torrent"})

    def test_empty_copies_of_folders_and_apps_go(self):
        self.put({"Work/a.txt": "1", "Tool.app/run": "1", "Tool 6.app/run": ""})
        (self.root / "Work 6" / "sub").mkdir(parents=True)
        self.delete()
        self.assertEqual({p.name for p in self.root.iterdir()}, {"Work", "Tool.app"})

    def test_copied_folder_with_any_data_stays(self):
        self.put({"Work/a.txt": "1", "Work 6/b.txt": "2", "Tool.app/run": "1", "Tool 6.app/run": "2"})
        self.delete()
        self.assertEqual({p.name for p in self.root.iterdir()},
                         {"Work", "Work 6", "Tool.app", "Tool 6.app"})

    @unittest.skipIf(os.geteuid() == 0, "root can read everything")
    def test_unreadable_folder_is_not_taken_for_empty(self):
        self.put({"Work/a.txt": "1", "Work 6/b.txt": "2"})
        locked = self.root / "Work 6"
        locked.chmod(0)
        self.addCleanup(lambda: locked.chmod(0o755) if locked.exists() else None)
        self.delete("--empty-orphans")
        self.assertTrue(locked.exists())


def random_tree(rng):
    """Nests earlier folders inside later ones, so that duplicate folders contain
    duplicate folders."""
    def files():
        return {rng.choice(["a", "b", "a 2"]) + ".txt": rng.choice("123")
                for _ in range(rng.randint(1, 2))}

    pool = [files(), files()]
    for _ in range(4):
        tree = files() if rng.random() < 0.5 else {}
        for _ in range(rng.randint(1, 2)):
            name = rng.choice(["p", "q", "p copy", "q 2"])
            tree = {k: v for k, v in tree.items() if not k.startswith(name + "/")}
            tree.update({f"{name}/{k}": v for k, v in rng.choice(pool).items()})
        pool.append(tree)
    return {f"{top}/{k}": v for top in "ABCD" for k, v in rng.choice(pool).items()}


class DedupeTest(CommonTests, Base):
    script = "dedupe"


class DedupeV2Test(CommonTests, PlaceholderTests, Base):
    script = "dedupe_v2"


class DedupeV3Test(CommonTests, PlaceholderTests, V3PlaceholderTests, Base):
    script = "dedupe_v3"


if __name__ == "__main__":
    unittest.main()
