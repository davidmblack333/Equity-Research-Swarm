"""Workspace path sanitisation and write/append/listing semantics. Every write
must be confined to the run root, whatever an agent puts in a path."""
import pytest

from swarm import Workspace


def test_parent_traversal_is_blocked(tmp_path):
    ws = Workspace(tmp_path / "run")
    with pytest.raises(ValueError):
        ws.write("../escape.md", "x")
    with pytest.raises(ValueError):
        ws.write("../../etc/passwd", "x")


def test_absolute_path_is_contained(tmp_path):
    ws = Workspace(tmp_path / "run")
    key = ws.write("/etc/passwd", "x")               # leading slash stripped, not escaped
    resolved = (ws.root / key).resolve()
    assert str(resolved).startswith(str(ws.root))
    assert not (tmp_path.parent / "etc" / "passwd").exists()


def test_null_byte_is_sanitised(tmp_path):
    ws = Workspace(tmp_path / "run")
    key = ws.write("a\x00b.md", "x")
    assert "\x00" not in key
    assert (ws.root / key).exists()


def test_write_overwrites_append_adds(tmp_path):
    ws = Workspace(tmp_path / "run")
    ws.write("f.md", "first")
    ws.write("f.md", "second")                       # overwrite
    assert ws.read("f.md").strip() == "second"
    ws.write("f.md", "b", append=True)               # append
    body = ws.read("f.md")
    assert "second" in body and "b" in body


def test_listing_reports_sizes(tmp_path):
    ws = Workspace(tmp_path / "run")
    ws.write("x.md", "hello")
    items = dict(ws.listing())
    assert "x.md" in items
    # listing() reports the true on-disk byte size (>= the content; text-mode
    # writes may add a trailing newline, and \n -> \r\n on Windows).
    assert items["x.md"] == (ws.root / "x.md").stat().st_size
    assert items["x.md"] >= len("hello")
