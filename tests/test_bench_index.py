from __future__ import annotations

import argparse
import importlib.util
import sys
from pathlib import Path

import pytest

SCRIPT_PATH = Path(__file__).parents[1] / "scripts" / "bench_index.py"
SPEC = importlib.util.spec_from_file_location("bench_index", SCRIPT_PATH)
assert SPEC is not None and SPEC.loader is not None
bench_index = importlib.util.module_from_spec(SPEC)
sys.modules["bench_index"] = bench_index
SPEC.loader.exec_module(bench_index)

_PATH_NAMES = (
    "HAYDAR_DIR",
    "CONFIG_PATH",
    "DB_DIR",
    "LOG_DIR",
    "MODELS_DIR",
    "CACHE_DIR",
    "RIPGREP_DIR",
    "INDEX_LOCK",
)


def _restore_haydar_paths(monkeypatch: pytest.MonkeyPatch) -> None:
    """Undo ``configure_data_dir``'s module-level rebinding after the test."""
    import haydar.config as config_module
    import haydar.indexer.extractors as extractors_module
    import haydar.search.store as store_module

    for name in _PATH_NAMES:
        monkeypatch.setattr(config_module, name, getattr(config_module, name))
    monkeypatch.setattr(extractors_module, "CACHE_DIR", extractors_module.CACHE_DIR)
    monkeypatch.setattr(store_module, "DB_DIR", store_module.DB_DIR)
    monkeypatch.setattr(store_module, "MODELS_DIR", store_module.MODELS_DIR)


def test_percentile_interpolates_and_rejects_empty():
    assert bench_index.percentile([10.0, 20.0, 30.0], 50) == 20.0
    assert bench_index.percentile([10.0, 20.0], 95) == pytest.approx(19.5)
    with pytest.raises(ValueError):
        bench_index.percentile([], 95)


def test_generate_corpus_is_deterministic(tmp_path):
    first = tmp_path / "first"
    second = tmp_path / "second"
    first.mkdir()
    second.mkdir()

    bench_index.generate_corpus(first, files=3, seed=7)
    bench_index.generate_corpus(second, files=3, seed=7)

    assert [path.read_bytes() for path in sorted(first.iterdir())] == [
        path.read_bytes() for path in sorted(second.iterdir())
    ]
    assert bench_index.corpus_stats(first) == bench_index.corpus_stats(second)


def test_load_queries_uses_defaults_and_rejects_empty(tmp_path):
    assert bench_index.load_queries(None) == list(bench_index.DEFAULT_QUERIES)

    query_file = tmp_path / "queries.txt"
    query_file.write_text("first query\n\n second query \n", encoding="utf-8")
    assert bench_index.load_queries(query_file) == ["first query", "second query"]

    query_file.write_text("\n  \n", encoding="utf-8")
    with pytest.raises(ValueError, match="empty"):
        bench_index.load_queries(query_file)


def test_validate_args_requires_isolated_data_dir_for_real_mode():
    parser = bench_index.build_parser()
    args = argparse.Namespace(
        files=10,
        repeat=1,
        embedding_batch_size=100,
        corpus=None,
        queries=None,
        store="real",
        data_dir=None,
    )

    with pytest.raises(SystemExit):
        bench_index.validate_args(args, parser)


def test_mocked_main_writes_machine_readable_result(tmp_path, monkeypatch):
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "one.txt").write_text("word " * 20, encoding="utf-8")
    output = tmp_path / "result.json"

    # ``bench_index.main`` calls ``configure_data_dir``, which rebinds the
    # storage constants with bare ``setattr`` — deliberately, since the harness
    # is a standalone script. Inside pytest that mutation would outlive this test
    # and leave every later test pointing at a deleted temp directory, so the
    # originals are restored on teardown.
    _restore_haydar_paths(monkeypatch)

    monkeypatch.setattr(bench_index, "HAS_PSUTIL", False)
    exit_code = bench_index.main(
        [
            "--store",
            "mocked",
            "--corpus",
            str(corpus),
            "--repeat",
            "1",
            "--output",
            str(output),
        ]
    )

    assert exit_code == 0
    payload = __import__("json").loads(output.read_text(encoding="utf-8"))
    assert payload["mode"] == "mocked"
    assert payload["corpus"]["files"] == 1
    assert payload["runs"][0]["files_indexed"] == 1
    assert payload["runs"][0]["cold_search_ms"] is None


def test_benchmark_owns_only_unique_children(tmp_path, monkeypatch):
    _restore_haydar_paths(monkeypatch)
    corpus = tmp_path / "private-corpus"
    corpus.mkdir()
    (corpus / "a.txt").write_text("searchable document")
    data = tmp_path / "data"
    sentinel = data / "db" / "keep"
    sentinel.parent.mkdir(parents=True)
    sentinel.write_text("existing")
    queries = tmp_path / "queries"
    queries.write_text("private query")
    output = tmp_path / "run.json"
    assert bench_index.main(["--corpus", str(corpus), "--data-dir", str(data),
                             "--queries", str(queries), "--repeat", "2", "--output", str(output)]) == 0
    assert sentinel.read_text() == "existing"
    assert "private query" not in output.read_text()
    assert "private-corpus" not in output.read_text()


def test_benchmark_rejects_incomplete_corpus_before_queries(tmp_path, monkeypatch):
    _restore_haydar_paths(monkeypatch)
    corpus = tmp_path / "corpus"
    corpus.mkdir()
    (corpus / "blank.txt").write_text("  ")
    with pytest.raises(RuntimeError, match="Incomplete benchmark"):
        bench_index.main(["--corpus", str(corpus)])


# -- Phase I.3 durable desktop benchmark tests ------------------------------


def _load_bench_desktop():
    script_path = Path(__file__).parents[1] / "scripts" / "bench_desktop.py"
    spec = importlib.util.spec_from_file_location("bench_desktop", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["bench_desktop"] = module
    spec.loader.exec_module(module)
    return module


def test_atomic_checkpoint_preserves_prior_file_when_interrupted(tmp_path, monkeypatch):
    import json

    bench_desktop = _load_bench_desktop()
    target = tmp_path / "10000-1.partial.json"
    bench_desktop.atomic_write_json(target, {"status": "running", "sample": 1})
    assert json.loads(target.read_text(encoding="utf8")) == {
        "status": "running",
        "sample": 1,
    }

    def boom(_src, _dst):
        raise OSError("simulated interruption")

    monkeypatch.setattr(bench_desktop.os, "replace", boom)
    with pytest.raises(OSError, match="simulated interruption"):
        bench_desktop.atomic_write_json(target, {"status": "running", "sample": 2})

    assert json.loads(target.read_text(encoding="utf8")) == {
        "status": "running",
        "sample": 1,
    }
    assert list(tmp_path.glob("*.tmp")) == []


def test_failure_during_soak_retains_partial_metrics_and_no_final_json(tmp_path):
    import json

    bench_desktop = _load_bench_desktop()
    paths = bench_desktop.artifact_paths(tmp_path, "10000-1")
    report = {
        "status": "running",
        "run_id": "10000-1",
        "desktop": {
            "elapsed_seconds": 120.0,
            "completion_percent": 50.0,
            "growth": [{"seconds": 60.0, "rss": 100, "disk": 50, "cpu": 1.0}],
        },
    }
    bench_desktop.atomic_write_json(paths["partial"], report)
    bench_desktop.record_failure(
        paths,
        report,
        stage="soak",
        exc=RuntimeError("Watcher missed a soak edit"),
        extra={
            "expected_hash": "a" * 64,
            "actual_hash": "b" * 64,
            "deadline_seconds": 60.0,
        },
    )

    partial = json.loads(paths["partial"].read_text(encoding="utf8"))
    failure = json.loads(paths["failure"].read_text(encoding="utf8"))
    assert partial["status"] == "failed"
    assert len(partial["desktop"]["growth"]) == 1
    assert failure["status"] == "failed"
    assert failure["expected_hash"] == "a" * 64
    assert failure["actual_hash"] == "b" * 64
    assert failure["deadline_seconds"] == 60.0
    assert failure["sample_count"] == 1
    assert paths["events"].exists()
    assert not paths["final"].exists()


def test_resource_summary_reports_normalized_cpu_medians_and_thresholds():
    bench_desktop = _load_bench_desktop()
    mib = 1024 * 1024
    growth = [
        {"seconds": 0.0, "rss": 500 * mib, "disk": 40 * mib, "cpu": 12.0, "cpu_normalized": 1.0, "phase": "idle"},
        {"seconds": 3600.0, "rss": 520 * mib, "disk": 41 * mib, "cpu": 36.0, "cpu_normalized": 3.0, "phase": "idle"},
        {"seconds": 7200.0, "rss": 540 * mib, "disk": 42 * mib, "cpu": 36.0, "cpu_normalized": 3.0, "phase": "watcher_recovery"},
    ]
    summary = bench_desktop.compute_resource_summary(
        growth,
        logical_cpus=12,
        idle_cpu_normalized_percent=3.0,
        unexpected_watcher_drops=0,
        missed_scheduled_edits=0,
        unhandled_exceptions=0,
        stuck_processes_after_shutdown=0,
    )
    assert summary["window_label"] == "hour"
    assert summary["rss_growth_mib_per_hour"] == pytest.approx(20.0)
    assert summary["disk_growth_mib_per_hour"] == pytest.approx(1.0)
    assert summary["thresholds"]["sustained_rss_growth_mib_per_hour"]["triggered"] is True
    assert summary["thresholds"]["steady_state_normalized_cpu_percent"]["triggered"] is True
    assert summary["thresholds"]["unexpected_watcher_drops"]["triggered"] is False
    assert "idle" in summary["phase_medians"]
    assert "watcher_recovery" in summary["phase_medians"]
