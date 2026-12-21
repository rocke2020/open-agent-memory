import io
import zipfile

import pytest

from oam.resources.collections import ArchiveLimits, prepare_archive


def archive(entries):
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as zipped:
        for name, body in entries:
            zipped.writestr(name, body)
    return output.getvalue()


def test_archive_preserves_original_bytes_and_stable_child_paths():
    children = prepare_archive(
        archive([("repo/readme.md", b"# Original\r\n"), ("repo/main.py", b"print(1)")])
    )
    assert [(child.key, child.content) for child in children] == [
        ("repo/main.py", b"print(1)"),
        ("repo/readme.md", b"# Original\r\n"),
    ]
    changed = prepare_archive(archive([("repo/main.py", b"print(2)")]))[0]
    assert changed.key == children[0].key
    assert changed.sha256 != children[0].sha256


@pytest.mark.parametrize(
    "path", ["../escape.py", "/absolute.py", "a/../../escape.py", "a\\escape.py", "C:/escape.py"]
)
def test_archive_rejects_unsafe_paths(path):
    with pytest.raises(ValueError):
        prepare_archive(archive([(path, b"x")]))


def test_archive_limits_apply_before_reading_children():
    with pytest.raises(ValueError, match="limit"):
        prepare_archive(archive([("large.txt", b"x" * 100)]), ArchiveLimits(max_total_bytes=50))


def test_archive_rejects_duplicate_paths():
    with pytest.raises(ValueError, match="duplicate"):
        prepare_archive(archive([("a.txt", b"one"), ("a.txt", b"two")]))


def test_archive_rejects_symlink_without_extracting():
    output = io.BytesIO()
    with zipfile.ZipFile(output, "w") as zipped:
        info = zipfile.ZipInfo("link")
        info.create_system = 3
        info.external_attr = 0o120777 << 16
        zipped.writestr(info, "../../private")
    with pytest.raises(ValueError, match="member"):
        prepare_archive(output.getvalue())


def test_archive_bounds_member_count_even_for_empty_files():
    with pytest.raises(ValueError, match="limit"):
        prepare_archive(archive([("a", b""), ("b", b"")]), ArchiveLimits(max_files=1))


def test_url_identity_preserves_query_and_rejects_unsafe_targets():
    from oam.resources.collections import collection_url_identity

    assert collection_url_identity("https://example.org/page?id=1") != collection_url_identity(
        "https://example.org/page?id=2"
    )
    with pytest.raises(ValueError):
        collection_url_identity("http://127.0.0.1/a")
    with pytest.raises(ValueError):
        collection_url_identity("https://user:secret@example.org/a")


def test_archive_leaves_audio_members_unsupported_without_probing(monkeypatch):
    from oam.resources import collection_imports, formats

    def unexpected_probe(*args):
        pytest.fail("Collection admission started audio probing")

    monkeypatch.setattr(formats, "validate_audio", unexpected_probe)
    monkeypatch.setattr(collection_imports, "_accept_prepared", lambda *args, **kwargs: args[6])
    audio_header = b"RIFF\x00\x00\x00\x00WAVE"
    content = archive(
        [("note.wav", audio_header), ("no-extension", audio_header), ("readme.md", b"# Keep me")]
    )
    received = collection_imports.accept_archive(None, None, None, "mixed", content, None)
    assert {entry.key: (media, error) for entry, media, error in received} == {
        "note.wav": ("application/octet-stream", "unsupported_format"),
        "no-extension": ("application/octet-stream", "unsupported_format"),
        "readme.md": ("text/plain", None),
    }
