from unittest.mock import patch

import pytest

from haydar.config import HaydarConfig
from haydar.indexer.engine import IndexingEngine


@pytest.mark.slow
def test_index_5k_files_no_exception(tmp_haydar):
    config = HaydarConfig(initialized=True)
    config.excluded_patterns = []
    temp_dir = tmp_haydar.parent / "project"
    temp_dir.mkdir()
    config.folders = [str(temp_dir)]

    # Generate 5000 files
    for i in range(5000):
        file_path = temp_dir / f"file_{i}.txt"
        file_path.write_text("word " * 20, encoding="utf-8")

    with patch("haydar.indexer.engine.VectorStore") as mock_store_cls:
        mock_store = mock_store_cls.return_value

        with IndexingEngine(config, allow_download=False) as engine:
            stats = engine.index_all()

            assert stats["files_indexed"] == 5000
            assert stats.get("files_skipped_error", 0) == 0
            batches = [call.kwargs["ids"] for call in mock_store.add_documents.call_args_list]
            assert batches
            assert max(map(len, batches)) <= config.embedding_batch_size

@pytest.mark.slow
def test_incremental_reindex_skips_unchanged(tmp_haydar):
    config = HaydarConfig(initialized=True)
    config.excluded_patterns = []
    temp_dir = tmp_haydar.parent / "project"
    temp_dir.mkdir()
    config.folders = [str(temp_dir)]

    for i in range(5000):
        file_path = temp_dir / f"file_{i}.txt"
        file_path.write_text("word " * 20, encoding="utf-8")

    with patch("haydar.indexer.engine.VectorStore") as mock_store_cls:
        mock_store = mock_store_cls.return_value

        with IndexingEngine(config, allow_download=False) as engine:
            engine.index_all()  # first run

            mock_store.add_documents.reset_mock()
            engine.index_all()  # second run

            mock_store.add_documents.assert_not_called()

@pytest.mark.slow
def test_deleted_file_invalidation_at_scale(tmp_haydar):
    config = HaydarConfig(initialized=True)
    config.excluded_patterns = []
    temp_dir = tmp_haydar.parent / "project"
    temp_dir.mkdir()
    config.folders = [str(temp_dir)]

    for i in range(5000):
        file_path = temp_dir / f"file_{i}.txt"
        file_path.write_text("word " * 20, encoding="utf-8")

    with patch("haydar.indexer.engine.VectorStore") as mock_store_cls:
        mock_store = mock_store_cls.return_value

        with IndexingEngine(config, allow_download=False) as engine:
            engine.index_all()

            deleted_paths = []
            for i in range(500):
                file_path = temp_dir / f"file_{i}.txt"
                file_path.unlink()
                deleted_paths.append(str(file_path))

            mock_store.delete_by_filepaths.reset_mock()
            engine.index_all()

            pages = [call.args[0] for call in mock_store.delete_by_filepaths.call_args_list]
            assert [len(page) for page in pages] == [256, 244]
            called_paths = [path for page in pages for path in page]
            assert set(called_paths) == set(deleted_paths)
