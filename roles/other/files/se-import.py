#!/usr/bin/env python3
"""Import freshly downloaded Standard Ebooks epubs into an existing library.

Each downloaded epub is matched to a library epub by its dc:identifier (the
canonical standardebooks.org URL), so folder and file names in the library do
not need to follow any pattern. The library file is replaced in place (keeping
its own name and location) and the matching line in the sums.md5 file next to
it is updated.

Dry run by default; pass --apply to change anything.

Exit status: 0 = ok, 2 = some files could not be processed.
"""

import argparse
import errno
import hashlib
import os
import re
import shutil
import stat
import sys
import tempfile
import zipfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path

NS = {
    "c": "urn:oasis:names:tc:opendocument:xmlns:container",
    "opf": "http://www.idpf.org/2007/opf",
    "dc": "http://purl.org/dc/elements/1.1/",
}
SUMS_NAME = "sums.md5"
SUMS_RE = re.compile(r"^([0-9a-fA-F]{32})( [ *])(.+)$")
# Other download flavours share the identifier of the compatible epub, so they
# must never replace it.
VARIANT_SUFFIXES = ("_advanced.epub", ".kepub.epub")


class ImportProblem(Exception):
    """A single file could not be processed; the run continues."""


@dataclass
class Book:
    """The metadata of one epub that matters for matching and comparing."""

    path: Path
    title: str
    ident: str
    modified: str
    revision: str


def read_book(path):
    """Return a Book for an epub, or None if it is not a Standard Ebooks epub."""
    try:
        with zipfile.ZipFile(path) as z:
            container = ET.fromstring(z.read("META-INF/container.xml"))
            rootfile = container.find(".//c:rootfile", NS)
            if rootfile is None:
                raise ImportProblem("no rootfile in container.xml")
            opf = ET.fromstring(z.read(rootfile.get("full-path")))
    except (zipfile.BadZipFile, KeyError, ET.ParseError, OSError) as e:
        raise ImportProblem(f"cannot read epub: {e}") from e

    ident = opf.findtext(".//dc:identifier", namespaces=NS)
    if not ident or "standardebooks.org/ebooks/" not in ident:
        return None
    title = opf.findtext(".//dc:title", namespaces=NS) or path.stem

    modified = revision = None
    for meta in opf.iterfind(".//opf:meta", NS):
        prop = meta.get("property")
        if prop == "dcterms:modified":
            modified = (meta.text or "").strip()
        elif prop == "schema:version":
            revision = (meta.text or "").strip().split("-", 1)[0]
    return Book(path, title, ident, modified, revision)


def index_library(library):
    """Map identifier -> list of Books for every Standard Ebooks epub found."""
    index = {}
    for path in sorted(library.rglob("*.epub")):
        try:
            book = read_book(path)
        except ImportProblem as e:
            print(f"WARN   library file skipped, {path}: {e}", file=sys.stderr)
            continue
        if book is not None:
            index.setdefault(book.ident, []).append(book)
    return index


def md5_of(path):
    """Return the hex MD5 digest of a file."""
    digest = hashlib.md5(usedforsecurity=False)
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def build_sums(sums_path, filename, digest):
    """Return (new_text, action) for sums.md5 with filename's hash updated.

    Only the matching line is changed; all other lines and the separator
    style of the matching line are kept. action is 'updated', 'added' or
    'created'.
    """
    if not sums_path.exists():
        return f"{digest} *{filename}\n", "created"

    with open(sums_path, "r", encoding="utf-8", newline="") as f:
        lines = f.read().splitlines(keepends=True)

    for i, line in enumerate(lines):
        stripped = line.rstrip("\r\n")
        match = SUMS_RE.match(stripped)
        if match and match.group(3) == filename:
            ending = line[len(stripped):]
            lines[i] = f"{digest}{match.group(2)}{filename}{ending}"
            return "".join(lines), "updated"

    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    lines.append(f"{digest} *{filename}\n")
    return "".join(lines), "added"


def best_effort(func, *args):
    """Run an optional filesystem step, ignoring 'not supported' errors.

    Some network and FUSE filesystems (such as gvfs SMB mounts) reject chmod
    or fsync even though writing and renaming files works.
    """
    try:
        func(*args)
    except OSError as e:
        if e.errno not in (errno.ENOTSUP, errno.ENOSYS):
            raise


def write_atomic(dest, writer, mode=None):
    """Write dest via a temp file in the same directory, then rename over it.

    The temp name does not end in .epub, so library scanners ignore it.
    Failures name the step that failed.
    """
    step = "create temp file"
    tmp = None
    try:
        fd, tmp = tempfile.mkstemp(dir=dest.parent,
                                   prefix=".se-import-",
                                   suffix=".tmp")
        step = "write temp file"
        with os.fdopen(fd, "wb") as f:
            writer(f)
            f.flush()
            step = "fsync"
            best_effort(os.fsync, f.fileno())
        if mode is not None:
            step = "chmod"
            best_effort(os.chmod, tmp, mode)
        step = "rename over original"
        os.replace(tmp, dest)
    except BaseException as e:
        if tmp is not None and os.path.exists(tmp):
            try:
                os.unlink(tmp)
            except OSError:
                pass
        if isinstance(e, OSError):
            raise ImportProblem(f"{step} failed for {dest}: {e}") from e
        raise


def install(src, dest):
    """Replace dest with src and update the sums.md5 beside it."""
    digest = md5_of(src)
    sums_path = dest.with_name(SUMS_NAME)
    sums_text, action = build_sums(sums_path, dest.name, digest)

    def copy_epub(f):
        with open(src, "rb") as s:
            shutil.copyfileobj(s, f)

    try:
        epub_mode = stat.S_IMODE(dest.stat().st_mode)
        sums_mode = stat.S_IMODE(
            sums_path.stat().st_mode) if sums_path.exists() else None
    except OSError as e:
        raise ImportProblem(f"cannot stat library files: {e}") from e
    write_atomic(dest, copy_epub, epub_mode)
    write_atomic(sums_path, lambda f: f.write(sums_text.encode("utf-8")),
                 sums_mode)
    return action


def classify(incoming, index):
    """Return (status, library_book) for one downloaded Book."""
    matches = index.get(incoming.ident, [])
    if not matches:
        return "nomatch", None
    if len(matches) > 1:
        return "ambiguous", None
    current = matches[0]
    if incoming.revision and incoming.revision == current.revision:
        return "current", current
    if incoming.modified and current.modified and incoming.modified < current.modified:
        return "older", current
    return "update", current


def overlaps(a, b):
    """Return True if either directory is inside the other."""
    return a == b or a in b.parents or b in a.parents


def short(revision):
    """Return an abbreviated revision hash for display."""
    return (revision or "?")[:7]


def report_update(book, current, args):
    """Import one matched download (or just describe it on a dry run)."""
    suffix = ""
    if args.apply:
        action = install(book.path, current.path)
        if args.remove_imported:
            book.path.unlink()
        if action != "updated":
            suffix = f" [sums.md5 {action}]"
    label = "UPDATE" if args.apply else "WOULD UPDATE"
    print(f"{label} {book.title}: {short(current.revision)} -> "
          f"{short(book.revision)}  {current.path}{suffix}")


def handle_download(path, index, args):
    """Process one downloaded epub; return (status, is_error)."""
    if path.name.endswith(VARIANT_SUFFIXES):
        print(f"SKIP   {path.name}: advanced/kepub variant")
        return "variant", False
    book = read_book(path)
    if book is None:
        print(f"SKIP   {path.name}: not a Standard Ebooks epub")
        return "foreign", False

    status, current = classify(book, index)
    if status == "update":
        report_update(book, current, args)
    elif status == "current":
        print(f"SKIP   {book.title}: library copy is already this revision")
    elif status == "older":
        print(f"REFUSE {book.title}: download ({book.modified}) is older than "
              f"library copy ({current.modified})")
    elif status == "ambiguous":
        paths = ", ".join(str(b.path) for b in index[book.ident])
        print(
            f"AMBIG  {book.title}: several library files share its "
            f"identifier: {paths}",
            file=sys.stderr)
        return status, True
    else:
        print(f"NOMATCH {book.title}: not in library  ({path.name})")
    return status, False


def parse_args():
    """Parse command line arguments."""
    ap = argparse.ArgumentParser(
        description=__doc__.split("\n\n", maxsplit=1)[0])
    ap.add_argument("incoming",
                    type=Path,
                    help="directory containing the downloaded epubs")
    ap.add_argument("library",
                    type=Path,
                    help="library root, scanned recursively")
    ap.add_argument("--apply",
                    action="store_true",
                    help="actually replace files (default is a dry run)")
    ap.add_argument(
        "--remove-imported",
        action="store_true",
        help="with --apply, delete each download after it was imported")
    return ap.parse_args()


def main():
    """Match downloads to library books, replace them and update sums.md5."""
    args = parse_args()

    for directory in (args.incoming, args.library):
        if not directory.is_dir():
            print(f"error: {directory} is not a directory", file=sys.stderr)
            return 2
    if overlaps(args.incoming.resolve(), args.library.resolve()):
        print("error: incoming and library directories must not overlap",
              file=sys.stderr)
        return 2

    index = index_library(args.library)
    counts = {}
    errors = 0

    for path in sorted(args.incoming.rglob("*.epub")):
        try:
            status, is_error = handle_download(path, index, args)
        except ImportProblem as e:
            errors += 1
            counts["error"] = counts.get("error", 0) + 1
            print(f"ERROR  {path}: {e}", file=sys.stderr)
            continue
        counts[status] = counts.get(status, 0) + 1
        errors += is_error

    summary = ", ".join(f"{n} {k}"
                        for k, n in sorted(counts.items())) or "nothing found"
    mode = "applied" if args.apply else "dry run"
    print(f"{mode}: {summary}; {errors} errors", file=sys.stderr)
    return 2 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
