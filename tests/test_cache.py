from haydar.indexer.cache import FileCache


def test_cache_set_get_remove(tmp_haydar):
    cache = FileCache()
    try:
        cache.set("C:/a.txt", 123.0, 10, "hash1", 3)
        row = cache.get("C:/a.txt")
        assert row is not None
        assert row["mtime"] == 123.0
        assert row["size"] == 10
        assert row["file_hash"] == "hash1"
        assert row["chunk_count"] == 3

        assert "C:/a.txt" in cache.get_all_filepaths()

        cache.remove("C:/a.txt")
        assert cache.get("C:/a.txt") is None
    finally:
        cache.close()


def test_cache_remove_many_and_clear(tmp_haydar):
    cache = FileCache()
    try:
        for i in range(5):
            cache.set(f"C:/f{i}.txt", float(i), i, f"h{i}", 1)
        cache.remove_many([f"C:/f{i}.txt" for i in range(3)])
        remaining = cache.get_all_filepaths()
        assert remaining == {"C:/f3.txt", "C:/f4.txt"}

        cache.clear()
        assert cache.get_all_filepaths() == set()
    finally:
        cache.close()


def test_cache_quarantines_proven_corruption(tmp_haydar):
    import pytest

    from haydar.indexer.cache import CacheWriteError

    cache = FileCache()
    cache.close()
    path = cache.db_path
    path.write_bytes(b"not a sqlite database")
    with pytest.raises(CacheWriteError, match="quarantined"):
        FileCache()
    assert next(path.parent.glob("*.corrupt-*")).read_bytes() == b"not a sqlite database"
    assert (path.parent / "pending.json").is_file()
