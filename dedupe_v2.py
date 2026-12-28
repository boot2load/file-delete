#!/usr/bin/env python3
"""
dedupe.py - Find and remove duplicate folders and files (macOS).

Step 0 - empty placeholders: 0-byte files left behind by an interrupted copy
or iCloud sync (greyed out in Finder, e.g. "photo 6.png"). A 0-byte file
counts as a placeholder when its name carries a copy number (" 6", " copy",
" (1)") or Finder has marked it as an unfinished copy. It is removed when a
real (non-empty) version of the file exists in the same folder; otherwise it
is only listed as a warning, because the real file may never have arrived.
Ordinary empty files (e.g. __init__.py) are never touched.

Step 1 - folders: two folders are duplicates when they contain the same files
(same names, same contents) in the same subfolder layout. The folders' own
names may differ ("Photos" vs "Photos copy"). Only the top-most duplicate
folder is reported, not every matching subfolder inside it.

Step 2 - files: remaining files are compared by content (SHA-256) after cheap
pre-filtering by size (and optionally by name). Files inside folders that are
already being removed in step 1 are left out of this step.

Nothing is removed unless you pass --delete, and by default removed items go
to the Trash (so Finder's "Put Back" works).

Examples:
  python3 dedupe.py ~/Downloads                     # dry run: report only
  python3 dedupe.py ~/Downloads --delete            # move duplicates to Trash
  python3 dedupe.py ~/Backups --folders-only        # only whole duplicate folders
  python3 dedupe.py ~/Pictures --no-folders         # only individual files
  python3 dedupe.py ~/Pictures --match name         # files must also have similar names
  python3 dedupe.py ~/Music --prefer ~/Music/Main --delete
  python3 dedupe.py ~/Docs --log dupes.csv          # save a CSV report
  python3 dedupe.py ~/Desktop --empty-orphans       # also remove placeholders with no original

Don't run with --delete while a copy, migration or iCloud sync is still in
progress: unfinished files look exactly like placeholders until they're done.
"""

import argparse
import csv
import hashlib
import os
import re
import shutil
import subprocess
import sys
import time
from collections import defaultdict
from functools import lru_cache
from pathlib import Path

CHUNK = 1024 * 1024        # 1 MB read chunks for full hashing
PARTIAL = 64 * 1024        # first 64 KB for the quick pre-hash
SKIP_NAMES = {".DS_Store", ".localized", "Icon\r"}   # Finder clutter, ignored everywhere

# macOS "packages": look like folders but must never be deduped internally
BUNDLE_EXTS = {
    ".app", ".photoslibrary", ".musiclibrary", ".tvlibrary", ".imovielibrary",
    ".fcpbundle", ".logicx", ".band", ".lrlibrary", ".lrdata", ".bundle",
    ".framework", ".plugin", ".kext", ".pkg", ".mpkg", ".xcodeproj",
    ".xcworkspace", ".rtfd", ".pages", ".numbers", ".key",
}

# "name copy", "name copy 2", "name (1)", "name 2"
COPY_SUFFIX = re.compile(r"(?:\s+copy(?:\s+\d+)?|\s*\(\d+\)|\s+\d+)$", re.IGNORECASE)


# ---------- helpers ----------

def warn(msg):
    print(f"  ! {msg}", file=sys.stderr)


def human(n):
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.1f} {unit}" if unit != "B" else f"{n} B"
        n /= 1024


def sha(obj):
    return hashlib.sha256(repr(obj).encode()).hexdigest()


def strip_copy_suffix(stem):
    prev = None
    while prev != stem:
        prev, stem = stem, COPY_SUFFIX.sub("", stem)
    return stem.strip()


def has_copy_suffix(p):
    return strip_copy_suffix(p.stem) != p.stem.strip()


def normalized_name(p):
    base = strip_copy_suffix(p.stem) or p.stem
    return base.lower() + p.suffix.lower()


def created(p):
    st = p.stat()
    return getattr(st, "st_birthtime", st.st_mtime)


def is_bundle(dirname):
    return Path(dirname).suffix.lower() in BUNDLE_EXTS


def inside(p, dirs):
    """True if p is one of dirs or lies anywhere inside one of them."""
    return p in dirs or any(a in dirs for a in p.parents)


@lru_cache(maxsize=None)
def hash_file(path, limit=None):
    h = hashlib.sha256()
    with open(path, "rb") as f:
        if limit:
            h.update(f.read(limit))
        else:
            for chunk in iter(lambda: f.read(CHUNK), b""):
                h.update(chunk)
    return h.hexdigest()


def group_by(items, keyfunc):
    groups = defaultdict(list)
    for item in items:
        try:
            groups[keyfunc(item)].append(item)
        except OSError as e:
            warn(f"skipping {item}: {e}")
    return [g for g in groups.values() if len(g) > 1]


# ---------- scanning ----------

def scan(root, args):
    """Walk the folder once. Returns (sizes, tree).

    sizes: {file: size}
    tree:  {folder: {"files": [...], "dirs": [...], "pure": bool}}

    A folder is "pure" when nothing in it was skipped (hidden items, packages,
    symlinks, unreadable entries). Only folders whose whole subtree is pure can
    count as duplicate folders, so a folder is never removed because of content
    the script didn't look at.
    """
    sizes, tree = {}, {}
    recursive = not args.no_recursive

    def on_error(e):
        warn(f"cannot read {e.filename}: {e.strerror}")

    for dirpath, dirnames, filenames in os.walk(root, onerror=on_error):
        d = Path(dirpath)
        node = {"files": [], "dirs": [], "pure": True}
        tree[d] = node

        keep = []
        for name in dirnames:
            hidden = name.startswith(".") and not args.include_hidden
            if hidden or is_bundle(name) or (d / name).is_symlink():
                node["pure"] = False
            else:
                keep.append(name)
        dirnames[:] = sorted(keep) if recursive else []
        node["dirs"] = [d / n for n in dirnames]

        for name in sorted(filenames):
            if name in SKIP_NAMES:
                continue
            p = d / name
            if name.startswith(".") and not args.include_hidden:
                node["pure"] = False
                continue
            try:
                if p.is_symlink() or not p.is_file():
                    node["pure"] = False
                    continue
                sizes[p] = p.stat().st_size
                node["files"].append(p)
            except OSError as e:
                warn(f"skipping {p}: {e}")
                node["pure"] = False
    return sizes, tree


# ---------- empty placeholders ----------

def is_finder_busy(p):
    """Finder marks an in-progress copy with creation date 24 Jan 1984 and
    file type 'brok'; that's what makes such files appear greyed out."""
    try:
        bt = getattr(p.stat(), "st_birthtime", None)
    except OSError:
        return False
    if bt is not None and time.localtime(bt)[:3] == (1984, 1, 24):
        return True
    if sys.platform != "darwin":
        return False
    try:
        r = subprocess.run(["xattr", "-px", "com.apple.FinderInfo", str(p)],
                           capture_output=True, text=True)
        if r.returncode != 0:
            return False
        return bytes.fromhex("".join(r.stdout.split()))[:4] == b"brok"
    except (OSError, ValueError):
        return False


def find_placeholders(tree, sizes):
    """Returns [(path, original_or_None, busy)] for empty leftover files."""
    found = []
    for node in tree.values():
        by_name = defaultdict(list)
        for p in node["files"]:
            by_name[normalized_name(p)].append(p)
        for p in node["files"]:
            if sizes[p] != 0:
                continue
            busy = is_finder_busy(p)
            if not (busy or has_copy_suffix(p)):
                continue                      # an ordinary empty file: leave it
            originals = sorted((q for q in by_name[normalized_name(p)]
                                if q != p and sizes[q] > 0),
                               key=lambda q: (has_copy_suffix(q), len(q.name), q.name))
            found.append((p, originals[0] if originals else None, busy))
    return sorted(found, key=lambda e: str(e[0]))


# ---------- duplicate folders ----------

def folder_summaries(tree, sizes):
    """Bottom-up pass: cheap signature (names + sizes), file count, total bytes."""
    sig, nfiles, nbytes = {}, {}, {}
    for d in sorted(tree, key=lambda p: len(p.parts), reverse=True):
        node, kids = tree[d], tree[d]["dirs"]
        if not node["pure"] or any(sig.get(c) is None for c in kids):
            sig[d] = None
            continue
        entries = sorted([("f", p.name, sizes[p]) for p in node["files"]] +
                         [("d", c.name, sig[c]) for c in kids])
        sig[d] = sha(entries)
        nfiles[d] = len(node["files"]) + sum(nfiles[c] for c in kids)
        nbytes[d] = sum(sizes[p] for p in node["files"]) + sum(nbytes[c] for c in kids)
    return sig, nfiles, nbytes


def content_signature(d, tree, memo):
    """Same as the cheap signature, but with file content hashes instead of sizes."""
    if d not in memo:
        node = tree[d]
        entries = sorted([("f", p.name, hash_file(p)) for p in node["files"]] +
                         [("d", c.name, content_signature(c, tree, memo)) for c in node["dirs"]])
        memo[d] = sha(entries)
    return memo[d]


def find_duplicate_folders(root, tree, sizes, fast):
    sig, nfiles, nbytes = folder_summaries(tree, sizes)
    by_sig = defaultdict(list)
    for d, s in sig.items():
        if s is not None and d != root and nfiles[d] > 0:   # ignore empty folders
            by_sig[s].append(d)
    groups = [g for g in by_sig.values() if len(g) > 1]
    if groups and not fast:
        print(f"Verifying {len(groups)} candidate folder groups by content...")
        memo = {}
        groups = [g2 for g in groups
                  for g2 in group_by(g, lambda d: content_signature(d, tree, memo))]
    return groups, nfiles, nbytes


def plan_folder_removals(groups, keep, prefer):
    """Decide top-down which folders to remove.

    Groups are handled shallowest first, and folders already inside a folder
    being removed are dropped, so only top-most duplicates are reported.
    Copies inside a folder that is being kept are preferred as keepers (so kept
    folders stay intact), and copies nested inside other duplicates are avoided.

    A folder that contains an already chosen keeper is never removed: the other
    copies of that keeper are on the list, so it may be the last one left.
    """
    all_dup = {d for g in groups for d in g}
    plan, removed, kept = [], set(), set()
    holds_keeper = set()        # every folder above a kept one

    def nest_rank(d):
        if any(a in kept for a in d.parents):
            return 0        # inside a folder we're keeping: keep it intact
        if any(a in all_dup for a in d.parents):
            return 2        # inside another duplicate folder that may be removed
        return 1

    for g in sorted(groups, key=lambda g: (min(len(d.parts) for d in g), str(min(g)))):
        live = [d for d in g if not inside(d, removed)]
        if len(live) < 2:
            continue
        live.sort(key=lambda d: (d not in holds_keeper,
                                 keeper_key(d, keep, prefer, nested=nest_rank(d))))
        dups = [d for d in live[1:] if d not in holds_keeper]
        plan.append((live[0], dups))
        kept.add(live[0])
        holds_keeper.update(live[0].parents)
        removed.update(dups)

    # a folder removed on its own may later turn out to sit inside a removed one
    plan = [(k, [d for d in dups if not inside(d.parent, removed)]) for k, dups in plan]
    return [(k, dups) for k, dups in plan if dups], removed


# ---------- duplicate files ----------

def find_duplicate_files(sizes, match, fast):
    if match == "name":
        candidates = group_by(sizes, lambda p: (sizes[p], normalized_name(p)))
    elif match == "exact-name":
        candidates = group_by(sizes, lambda p: (sizes[p], p.name))
    else:
        candidates = group_by(sizes, lambda p: sizes[p])

    if fast:
        return candidates

    n = sum(len(g) for g in candidates)
    if n:
        print(f"Hashing {n} candidate files...")
    result = []
    for group in candidates:
        for g2 in group_by(group, lambda p: hash_file(p, PARTIAL)):
            if sizes[g2[0]] <= PARTIAL:      # partial hash already covered whole file
                result.append(g2)
            else:
                result.extend(group_by(g2, hash_file))
    return result


# ---------- choosing what to keep ----------

def keeper_key(p, strategy, prefer, nested=False):
    in_preferred = 0 if (prefer and (p == prefer or prefer in p.parents)) else 1
    try:
        c = created(p)
    except OSError:
        c = float("inf")
    if strategy == "oldest":
        rank = (c,)
    elif strategy == "newest":
        rank = (-c,)
    else:  # auto: avoid "copy"/"(1)" names, prefer shorter names, then oldest
        rank = (has_copy_suffix(p), len(p.name), c)
    return (in_preferred, nested, *rank, len(p.parts), str(p))


# ---------- removal ----------

TRASH_SCRIPT = """on run argv
    set theItems to {}
    repeat with p in argv
        set end of theItems to (POSIX file (contents of p)) as alias
    end repeat
    tell application "Finder" to delete theItems
end run"""


def move_to_trash_fallback(p):
    trash = Path.home() / ".Trash"
    dest, i = trash / p.name, 1
    while dest.exists():
        dest = trash / f"{p.stem} {i}{p.suffix}"
        i += 1
    shutil.move(str(p), str(dest))


def remove(paths, permanent):
    removed, failed = [], []
    if permanent:
        for p in paths:
            try:
                if p.is_dir() and not p.is_symlink():
                    shutil.rmtree(p)
                else:
                    p.unlink()
                removed.append(p)
            except OSError as e:
                failed.append((p, e))
        return removed, failed

    for i in range(0, len(paths), 100):
        batch = paths[i:i + 100]
        r = subprocess.run(["osascript", "-e", TRASH_SCRIPT, *map(str, batch)],
                           capture_output=True, text=True)
        if r.returncode == 0:
            removed.extend(batch)
            continue
        # Finder failed (e.g. no Automation permission): move items one by one
        for p in batch:
            if not p.exists():
                removed.append(p)
                continue
            try:
                move_to_trash_fallback(p)
                removed.append(p)
            except OSError as e:
                failed.append((p, e))
    return removed, failed


# ---------- main ----------

def main():
    ap = argparse.ArgumentParser(
        description="Find and remove duplicate folders and files (dry run unless --delete).")
    ap.add_argument("folder", help="folder to scan")
    ap.add_argument("--match", choices=["content", "name", "exact-name"], default="content",
                    help="how FILES are matched. content: identical bytes, any name (default); "
                         "name: also similar names ('x.jpg' = 'x copy.jpg' = 'x (1).jpg'); "
                         "exact-name: also identical names")
    ap.add_argument("--fast", action="store_true",
                    help="trust names+sizes and skip content hashing (risky); "
                         "for files requires --match name/exact-name")
    ap.add_argument("--no-folders", action="store_true", help="don't look for duplicate folders")
    ap.add_argument("--folders-only", action="store_true",
                    help="only look for duplicate folders, not individual files")
    ap.add_argument("--no-empty", action="store_true",
                    help="don't look for empty placeholder files")
    ap.add_argument("--empty-orphans", action="store_true",
                    help="also remove placeholders that have no real original next to them")
    ap.add_argument("--keep", choices=["auto", "oldest", "newest"], default="auto",
                    help="which copy to keep (default: auto)")
    ap.add_argument("--prefer", metavar="DIR",
                    help="always keep the copy inside this folder when there is one")
    ap.add_argument("--no-recursive", action="store_true",
                    help="don't scan subfolders (disables folder comparison)")
    ap.add_argument("--include-hidden", action="store_true", help="include dotfiles/folders")
    ap.add_argument("--min-size", type=int, default=1, metavar="BYTES",
                    help="ignore FILES smaller than this (default 1 = skip empty files)")
    ap.add_argument("--delete", action="store_true", help="actually remove duplicates")
    ap.add_argument("--permanent", action="store_true",
                    help="delete permanently instead of moving to Trash")
    ap.add_argument("-y", "--yes", action="store_true", help="don't ask for confirmation")
    ap.add_argument("--log", metavar="CSV", help="write a CSV report of all groups")
    args = ap.parse_args()

    root = Path(args.folder).expanduser().resolve()
    if not root.is_dir():
        ap.error(f"not a folder: {root}")
    if args.fast and args.match == "content" and not args.folders_only:
        ap.error("--fast requires --match name or exact-name (or --folders-only)")
    if args.no_folders and args.folders_only:
        ap.error("--no-folders and --folders-only can't be combined")
    if args.folders_only and args.no_recursive:
        ap.error("--folders-only needs subfolders; drop --no-recursive")
    prefer = Path(args.prefer).expanduser().resolve() if args.prefer else None

    print(f"Scanning {root} ...")
    sizes, tree = scan(root, args)
    print(f"Found {len(sizes)} files in {len(tree)} folders.")

    # Step 0: empty placeholders
    empty_plan, empty_orphans = [], []
    if not args.no_empty and not args.folders_only:
        for entry in find_placeholders(tree, sizes):
            (empty_plan if entry[1] or args.empty_orphans else empty_orphans).append(entry)
        # placeholders being removed shouldn't stop folders from matching
        drop = {p for p, _, _ in empty_plan}
        for node in tree.values():
            node["files"] = [p for p in node["files"] if p not in drop]
        sizes = {p: s for p, s in sizes.items() if p not in drop}

    # Step 1: duplicate folders
    folder_plan, removed_dirs, nfiles, nbytes = [], set(), {}, {}
    if not args.no_folders and not args.no_recursive:
        print("Comparing folders...")
        groups, nfiles, nbytes = find_duplicate_folders(root, tree, sizes, args.fast)
        folder_plan, removed_dirs = plan_folder_removals(groups, args.keep, prefer)

    # placeholders inside folders that are removed anyway need no separate entry
    empty_plan = [e for e in empty_plan if not inside(e[0].parent, removed_dirs)]
    empty_orphans = [e for e in empty_orphans if not inside(e[0].parent, removed_dirs)]

    # Step 2: duplicate files (outside folders already being removed)
    file_plan = []
    if not args.folders_only:
        print("Comparing files...")
        eligible = {p: s for p, s in sizes.items()
                    if s >= args.min_size and not inside(p.parent, removed_dirs)}
        for g in find_duplicate_files(eligible, args.match, args.fast):
            g.sort(key=lambda p: keeper_key(p, args.keep, prefer))
            file_plan.append((g[0], g[1:]))
        file_plan.sort(key=lambda kd: str(kd[0]))

    if not (folder_plan or file_plan or empty_plan or empty_orphans):
        print("No duplicates found.")
        return

    def rel(p):
        try:
            return str(p.relative_to(root))
        except ValueError:
            return str(p)

    folders_to_remove, files_to_remove = [], []
    folder_bytes = file_bytes = 0

    if empty_plan or empty_orphans:
        print("\n=== Empty placeholder files (0 bytes) ===")
        for p, orig, busy in empty_plan:
            note = f"real file: {orig.name}" if orig else "no original found"
            if busy:
                note += "; unfinished Finder copy"
            print(f"   REMOVE  {rel(p)}   ({note})")
        for p, orig, busy in empty_orphans:
            print(f"   KEEP    {rel(p)}   (no real copy found here - the file may not "
                  f"have finished copying; --empty-orphans removes it)")

    if folder_plan:
        print("\n=== Duplicate folders ===")
        for keeper, dups in folder_plan:
            print(f"[{nfiles[keeper]} files, {human(nbytes[keeper])}]")
            print(f"   KEEP    {rel(keeper)}/")
            for d in dups:
                print(f"   REMOVE  {rel(d)}/")
            folders_to_remove.extend(dups)
            folder_bytes += nbytes[keeper] * len(dups)

    if file_plan:
        print("\n=== Duplicate files ===")
        for keeper, dups in file_plan:
            print(f"[{human(sizes[keeper])}]")
            print(f"   KEEP    {rel(keeper)}")
            for d in dups:
                print(f"   REMOVE  {rel(d)}")
            files_to_remove.extend(dups)
            file_bytes += sizes[keeper] * len(dups)

    if args.log:
        with open(Path(args.log).expanduser(), "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["kind", "group", "action", "size_bytes", "path"])
            for p, orig, busy in empty_plan:
                w.writerow(["empty", "", "remove", 0, p])
            for p, orig, busy in empty_orphans:
                w.writerow(["empty", "", "keep (no original)", 0, p])
            for i, (keeper, dups) in enumerate(folder_plan, 1):
                w.writerow(["folder", i, "keep", nbytes[keeper], keeper])
                for d in dups:
                    w.writerow(["folder", i, "remove", nbytes[d], d])
            for i, (keeper, dups) in enumerate(file_plan, 1):
                w.writerow(["file", i, "keep", sizes[keeper], keeper])
                for d in dups:
                    w.writerow(["file", i, "remove", sizes[d], d])
        print(f"\nReport written to {args.log}")

    print()
    if empty_plan:
        print(f"Empty:   {len(empty_plan)} placeholder files to remove.")
    if empty_orphans:
        print(f"Warning: {len(empty_orphans)} empty files have no real copy next to them "
              f"(listed as KEEP above).")
    if folder_plan:
        print(f"Folders: {len(folder_plan)} groups, {len(folders_to_remove)} folders to remove "
              f"({human(folder_bytes)}).")
    if file_plan:
        print(f"Files:   {len(file_plan)} groups, {len(files_to_remove)} files to remove "
              f"({human(file_bytes)}).")
    print(f"Total to reclaim: {human(folder_bytes + file_bytes)}")

    if not args.delete:
        print("Dry run - nothing was changed. Re-run with --delete to remove them.")
        return

    empties_to_remove = [p for p, _, _ in empty_plan]
    to_remove = folders_to_remove + files_to_remove + empties_to_remove
    if not to_remove:
        print("Nothing to remove.")
        return
    where = "PERMANENTLY DELETE" if args.permanent else "move to Trash"
    if not args.yes:
        answer = input(f"\n{where} {len(folders_to_remove)} folders and "
                       f"{len(files_to_remove)} files and {len(empties_to_remove)} empty placeholders? "
                       f"Type 'yes' to continue: ")
        if answer.strip().lower() != "yes":
            print("Cancelled.")
            return

    removed, failed = remove(to_remove, args.permanent)
    print(f"\nDone: {len(removed)} items removed.")
    for p, e in failed:
        warn(f"could not remove {p}: {e}")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit("\nInterrupted.")
