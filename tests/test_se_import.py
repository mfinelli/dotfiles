"""Tests for roles/other/files/se-import.py.

Epubs are synthesized (just enough of the OPF for the script to read), so the
suite needs nothing but pytest and the standard library.
"""

# pytest fixtures are used as arguments of the same name
# pylint: disable=redefined-outer-name

import errno
import hashlib
import importlib.util
import os
import stat
import sys
import zipfile
from pathlib import Path

import pytest

SCRIPT = (Path(__file__).resolve().parent.parent / "roles" / "other" /
          "files" / "se-import.py")

IDENT = "https://standardebooks.org/ebooks/a-merritt/the-moon-pool"
REV_OLD = "9abf4a850722b4431fca30a0ee5e24a4a78cbe77"
REV_NEW = "cad396065dc3a40ba96a3957d3fe3a7aa5992a9e"
MOD_OLD = "2026-01-01T00:00:00Z"
MOD_NEW = "2026-06-01T00:00:00Z"
COVER_LINE = "ffffffffffffffffffffffffffffffff *cover.jpg\n"

CONTAINER = """<?xml version="1.0" encoding="utf-8"?>
<container version="1.0"
    xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="epub/content.opf"
        media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>
"""

OPF = """<?xml version="1.0" encoding="utf-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0"
    unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">{ident}</dc:identifier>
    <dc:title>{title}</dc:title>
    <meta property="dcterms:modified">{modified}</meta>
    <meta property="schema:version">{revision}-4.0.3-epub/compatible</meta>
  </metadata>
</package>
"""


@pytest.fixture(scope="module")
def si():
    """Load the hyphenated script as a module."""
    spec = importlib.util.spec_from_file_location("se_import", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules["se_import"] = module
    spec.loader.exec_module(module)
    return module


def make_epub(path,
              ident=IDENT,
              title="The Moon Pool",
              modified=MOD_OLD,
              revision=REV_OLD):
    """Write a minimal epub; the revision is embedded so bytes differ."""
    path.parent.mkdir(parents=True, exist_ok=True)
    opf = OPF.format(ident=ident,
                     title=title,
                     modified=modified,
                     revision=revision)
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("META-INF/container.xml", CONTAINER)
        z.writestr("epub/content.opf", opf)
    return path


def md5(path):
    """Hex MD5 of a file."""
    return hashlib.md5(path.read_bytes()).hexdigest()


@pytest.fixture
def tree(tmp_path):
    """A library with one old book plus an incoming dir with the new build."""
    lib_dir = tmp_path / "lib" / "A. Merritt" / "The Moon Pool"
    book = make_epub(lib_dir / "The Moon Pool.epub")
    (lib_dir / "sums.md5").write_text(f"{md5(book)} *The Moon Pool.epub\n" +
                                      COVER_LINE)
    download = make_epub(tmp_path / "in" / "a-merritt_the-moon-pool.epub",
                         modified=MOD_NEW,
                         revision=REV_NEW)
    return {
        "root": tmp_path,
        "library": tmp_path / "lib",
        "incoming": tmp_path / "in",
        "book": book,
        "sums": lib_dir / "sums.md5",
        "download": download,
    }


def run(si, monkeypatch, *args):
    """Run main() with the given command line arguments."""
    monkeypatch.setattr(sys, "argv", ["se-import", *map(str, args)])
    return si.main()



def test_read_book_fields(si, tmp_path):
    """Identifier, title, modified date and revision hash are extracted."""
    book = si.read_book(make_epub(tmp_path / "x.epub"))
    assert book.ident == IDENT
    assert book.title == "The Moon Pool"
    assert book.modified == MOD_OLD
    assert book.revision == REV_OLD


def test_read_book_foreign_epub_is_none(si, tmp_path):
    """An epub that is not from Standard Ebooks is not an error."""
    path = make_epub(tmp_path / "x.epub", ident="urn:uuid:1234")
    assert si.read_book(path) is None


def test_read_book_corrupt(si, tmp_path):
    """A file that is not a zip raises ImportProblem."""
    path = tmp_path / "x.epub"
    path.write_text("junk")
    with pytest.raises(si.ImportProblem, match="cannot read epub"):
        si.read_book(path)


def test_read_book_missing_container(si, tmp_path):
    """A zip without META-INF/container.xml raises ImportProblem."""
    path = tmp_path / "x.epub"
    with zipfile.ZipFile(path, "w") as z:
        z.writestr("hello.txt", "hi")
    with pytest.raises(si.ImportProblem):
        si.read_book(path)



def book_of(si, ident=IDENT, modified=MOD_OLD, revision=REV_OLD):
    """Build a Book without touching the filesystem."""
    return si.Book(Path("x.epub"), "T", ident, modified, revision)


@pytest.mark.parametrize(
    "incoming_kwargs, expected",
    [
        ({
            "revision": REV_NEW,
            "modified": MOD_NEW
        }, "update"),
        ({
            "revision": REV_OLD,
            "modified": MOD_NEW
        }, "current"),
        ({
            "revision": REV_NEW,
            "modified": "2025-01-01T00:00:00Z"
        }, "older"),
        ({
            "ident": "https://standardebooks.org/ebooks/x/y"
        }, "nomatch"),
    ],
)
def test_classify(si, incoming_kwargs, expected):
    """Each combination of identifier, revision and date gets its status."""
    library_book = book_of(si)
    index = {library_book.ident: [library_book]}
    status, _ = si.classify(book_of(si, **incoming_kwargs), index)
    assert status == expected


def test_classify_ambiguous(si):
    """Two library files with the same identifier are never guessed between."""
    index = {IDENT: [book_of(si), book_of(si)]}
    assert si.classify(book_of(si, revision=REV_NEW), index)[0] == "ambiguous"


DIGEST = "0" * 32


def test_build_sums_replaces_only_matching_line(si, tmp_path):
    """Other lines are untouched; the separator style is preserved."""
    sums = tmp_path / "sums.md5"
    sums.write_text("a" * 32 + "  Other.epub\n" + "b" * 32 + " *Book.epub\n" +
                    COVER_LINE)
    text, action = si.build_sums(sums, "Book.epub", DIGEST)
    assert action == "updated"
    assert text == ("a" * 32 + "  Other.epub\n" + DIGEST + " *Book.epub\n" +
                    COVER_LINE)


def test_build_sums_text_mode_separator(si, tmp_path):
    """A two-space (text mode) separator stays two spaces."""
    sums = tmp_path / "sums.md5"
    sums.write_text("b" * 32 + "  Book.epub\n")
    assert si.build_sums(sums, "Book.epub",
                         DIGEST)[0] == (DIGEST + "  Book.epub\n")


def test_build_sums_crlf_and_no_trailing_newline(si, tmp_path):
    """CRLF endings and a missing final newline are preserved."""
    sums = tmp_path / "sums.md5"
    sums.write_bytes(b"a" * 32 + b"  Other.epub\r\n" + b"b" * 32 +
                     b"  Book.epub")
    text, _ = si.build_sums(sums, "Book.epub", DIGEST)
    assert text == "a" * 32 + "  Other.epub\r\n" + DIGEST + "  Book.epub"


def test_build_sums_adds_missing_line(si, tmp_path):
    """A file without a line for the epub gets one appended."""
    sums = tmp_path / "sums.md5"
    sums.write_text("a" * 32 + " *Other.epub")  # no trailing newline
    text, action = si.build_sums(sums, "Book.epub", DIGEST)
    assert action == "added"
    assert text == "a" * 32 + " *Other.epub\n" + DIGEST + " *Book.epub\n"


def test_build_sums_creates_file(si, tmp_path):
    """A missing sums.md5 is created."""
    text, action = si.build_sums(tmp_path / "sums.md5", "Book.epub", DIGEST)
    assert action == "created"
    assert text == DIGEST + " *Book.epub\n"


def test_build_sums_filename_must_match_exactly(si, tmp_path):
    """A different book whose name merely contains ours is left alone."""
    sums = tmp_path / "sums.md5"
    sums.write_text("a" * 32 + " *My Book.epub\n")
    text, action = si.build_sums(sums, "Book.epub", DIGEST)
    assert action == "added"
    assert text.startswith("a" * 32 + " *My Book.epub\n")



def test_dry_run_changes_nothing(si, tree, monkeypatch, capsys):
    """Without --apply nothing is written or removed."""
    before = (tree["book"].read_bytes(), tree["sums"].read_text())
    rc = run(si, monkeypatch, tree["incoming"], tree["library"],
             "--remove-imported")
    assert rc == 0
    assert "WOULD UPDATE" in capsys.readouterr().out
    assert (tree["book"].read_bytes(), tree["sums"].read_text()) == before
    assert tree["download"].exists()


def test_apply_replaces_epub_at_library_path(si, tree, monkeypatch, capsys):
    """The library keeps its own file name and location, with new content."""
    rc = run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert rc == 0
    assert "UPDATE" in capsys.readouterr().out
    assert tree["book"].read_bytes() == tree["download"].read_bytes()
    assert tree["download"].exists()  # not removed without the flag


def test_apply_updates_only_the_matching_sums_line(si, tree, monkeypatch):
    """The epub's hash changes and the cover.jpg line stays as it was."""
    run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert tree["sums"].read_text() == (f"{md5(tree['book'])} *The Moon "
                                        "Pool.epub\n" + COVER_LINE)


def test_apply_preserves_file_mode(si, tree, monkeypatch):
    """The replacement has the permissions of the file it replaced."""
    os.chmod(tree["book"], 0o640)
    run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert stat.S_IMODE(tree["book"].stat().st_mode) == 0o640


def test_apply_leaves_no_temp_files(si, tree, monkeypatch):
    """Temp files from the atomic write are gone afterwards."""
    run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert not list(tree["library"].rglob(".se-import-*"))


def test_apply_is_idempotent(si, tree, monkeypatch, capsys):
    """A second run sees the same revision and does nothing."""
    run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    capsys.readouterr()
    snapshot = (tree["book"].read_bytes(), tree["sums"].read_text())
    rc = run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert rc == 0
    assert "already this revision" in capsys.readouterr().out
    assert (tree["book"].read_bytes(), tree["sums"].read_text()) == snapshot


def test_remove_imported(si, tree, monkeypatch):
    """--remove-imported deletes the download after a successful import."""
    run(si, monkeypatch, tree["incoming"], tree["library"], "--apply",
        "--remove-imported")
    assert not tree["download"].exists()


def test_sums_created_when_missing(si, tree, monkeypatch, capsys):
    """A directory without sums.md5 gets one, and the output says so."""
    tree["sums"].unlink()
    run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert "sums.md5 created" in capsys.readouterr().out
    assert tree["sums"].read_text(
    ) == f"{md5(tree['book'])} *The Moon Pool.epub\n"


def test_older_download_is_refused(si, tree, monkeypatch, capsys):
    """A download older than the library copy never replaces it."""
    make_epub(tree["book"], modified="2027-01-01T00:00:00Z")
    before = tree["book"].read_bytes()
    rc = run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert rc == 0
    assert "REFUSE" in capsys.readouterr().out
    assert tree["book"].read_bytes() == before


def test_download_not_in_library(si, tree, monkeypatch, capsys):
    """An unknown book is reported and nothing else happens."""
    make_epub(tree["incoming"] / "other.epub",
              ident="https://standardebooks.org/ebooks/x/y")
    rc = run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert rc == 0
    assert "NOMATCH" in capsys.readouterr().out


@pytest.mark.parametrize("name", ["moon_advanced.epub", "moon.kepub.epub"])
def test_variants_are_skipped(si, tree, monkeypatch, capsys, name):
    """Advanced and kepub builds share the identifier but must not import."""
    tree["download"].rename(tree["incoming"] / name)
    before = tree["book"].read_bytes()
    rc = run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert rc == 0
    assert "variant" in capsys.readouterr().out
    assert tree["book"].read_bytes() == before


def test_foreign_download_is_skipped(si, tree, monkeypatch, capsys):
    """A non-Standard-Ebooks epub in the incoming dir is skipped."""
    make_epub(tree["incoming"] / "other.epub", ident="urn:uuid:1")
    rc = run(si, monkeypatch, tree["incoming"], tree["library"])
    assert rc == 0
    assert "not a Standard Ebooks epub" in capsys.readouterr().out


def test_ambiguous_library_is_an_error(si, tree, monkeypatch, capsys):
    """Duplicate identifiers in the library: report, exit 2, write nothing."""
    duplicate = make_epub(tree["library"] / "Dup" / "Copy.epub")
    before = (tree["book"].read_bytes(), duplicate.read_bytes())
    rc = run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert rc == 2
    assert "AMBIG" in capsys.readouterr().err
    assert (tree["book"].read_bytes(), duplicate.read_bytes()) == before


def test_corrupt_download_does_not_stop_the_run(si, tree, monkeypatch, capsys):
    """One bad file gives exit 2 but the good one is still imported."""
    (tree["incoming"] / "broken.epub").write_text("junk")
    rc = run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert rc == 2
    assert "ERROR" in capsys.readouterr().err
    assert tree["book"].read_bytes() == tree["download"].read_bytes()


def test_corrupt_library_file_is_a_warning(si, tree, monkeypatch, capsys):
    """An unreadable library epub is warned about, not fatal."""
    (tree["library"] / "junk.epub").write_text("junk")
    rc = run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert rc == 0
    assert "WARN" in capsys.readouterr().err
    assert tree["book"].read_bytes() == tree["download"].read_bytes()


def test_foreign_library_epub_is_ignored(si, tree, monkeypatch):
    """Non-Standard-Ebooks epubs in the library are not matched or touched."""
    other = make_epub(tree["library"] / "Other" / "x.epub", ident="urn:uuid:1")
    before = other.read_bytes()
    rc = run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert rc == 0
    assert other.read_bytes() == before


def test_directories_must_not_overlap(si, tree, monkeypatch, capsys):
    """Incoming inside the library (or vice versa) is rejected."""
    rc = run(si, monkeypatch, tree["library"] / "A. Merritt", tree["library"])
    assert rc == 2
    assert "must not overlap" in capsys.readouterr().err


def test_missing_directory(si, tree, monkeypatch, capsys):
    """A path that is not a directory is rejected."""
    rc = run(si, monkeypatch, tree["root"] / "nope", tree["library"])
    assert rc == 2
    assert "not a directory" in capsys.readouterr().err



def unsupported(*_args, **_kwargs):
    """Stand-in for a filesystem call that a mount does not support."""
    raise OSError(errno.ENOTSUP, "Operation not supported")


def test_unsupported_chmod_and_fsync_are_tolerated(si, tree, monkeypatch):
    """Mounts like gvfs reject chmod/fsync; the import must still work."""
    monkeypatch.setattr(os, "chmod", unsupported)
    monkeypatch.setattr(os, "fsync", unsupported)
    rc = run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert rc == 0
    assert tree["book"].read_bytes() == tree["download"].read_bytes()
    assert tree["sums"].read_text().startswith(md5(tree["book"]))


def test_other_chmod_errors_are_not_swallowed(si, tree, monkeypatch, capsys):
    """Only 'not supported' is tolerated; a real error names its step."""

    def denied(*_args, **_kwargs):
        raise PermissionError(errno.EPERM, "Operation not permitted")

    before = tree["book"].read_bytes()
    monkeypatch.setattr(os, "chmod", denied)
    rc = run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert rc == 2
    assert "chmod failed" in capsys.readouterr().err
    assert tree["book"].read_bytes() == before


def test_failed_rename_names_step_and_cleans_up(si, tree, monkeypatch, capsys):
    """If the final rename fails, the original is intact and no temp stays."""
    before = tree["book"].read_bytes()
    monkeypatch.setattr(os, "replace", unsupported)
    rc = run(si, monkeypatch, tree["incoming"], tree["library"], "--apply")
    assert rc == 2
    assert "rename over original failed" in capsys.readouterr().err
    assert tree["book"].read_bytes() == before
    assert not list(tree["library"].rglob(".se-import-*"))
