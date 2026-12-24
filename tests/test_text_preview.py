"""Read-only preview limits and decoding, independent of Qt."""

from haydar.search.preview import load_text_preview


def test_text_preview_handles_unindexed_suffix_and_bom(tmp_path):
    path = tmp_path / "notes.custom"
    path.write_text("résumé", encoding="utf-8-sig")
    assert load_text_preview(path) == ("Text preview", "résumé")


def test_binary_and_blank_files_have_no_preview_body(tmp_path):
    path = tmp_path / "sample.txt"
    path.write_bytes(b"one\x00two")
    assert load_text_preview(path) == ("Binary file. Text preview unavailable.", "")
    path.write_text("   \n", encoding="utf-8")
    assert load_text_preview(path) == ("This file contains no visible text.", "")


def test_large_document_skips_extraction(tmp_path, monkeypatch):
    path = tmp_path / "sample.PDF"
    with path.open("wb") as stream:
        stream.truncate(20 * 1024 * 1024 + 1)

    def unexpected(*args):
        raise AssertionError("Oversized documents should not be extracted")

    monkeypatch.setattr("haydar.indexer.extractors.extract_text", unexpected)
    assert load_text_preview(path) == ("Document exceeds the 20 MB preview limit.", "")
