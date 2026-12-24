# Performance

Use the benchmark harness to measure indexing time, memory, database size and
semantic query latency. The historical runs below document tuning decisions.
They do not establish a latency guarantee for this checkout.

## Benchmark modes

[`scripts/bench_index.py`](https://github.com/sumitk-2908/haydar/blob/master/scripts/bench_index.py) has two explicit modes:

- **Mocked store** (the default) measures filesystem crawl, extraction, chunking,
  and batching. It excludes embeddings and ChromaDB writes, so its output must
  not support an end-to-end indexing or search claim.
- **Real store** uses the configured sentence-transformers model and persistent
  ChromaDB. It measures clean indexing runs, resulting database size, and one
  cold plus 30 warm semantic first-result queries.

Peak RSS is sampled every 20 ms with `psutil` when available. If `psutil` is not
installed, the script labels the value as Python heap measured by `tracemalloc`;
that fallback is not comparable to process RSS.

## Historical test environment

The earlier tuning runs recorded the following environment. Include the same details with any new results.

| Property | Value |
|----------|-------|
| Haydar version/commit | `0.8.0` (`381ecc0`) |
| Windows version | `Windows-11-10.0.26300-SP0` |
| Python version | `3.12.10` |
| CPU | `Intel64 Family 6 Model 186 Stepping 2, GenuineIntel` (12 logical CPUs) |
| Installed RAM | `15.6 GB` |
| GPU used | No (CPU only) |
| Embedding model | `all-MiniLM-L6-v2` |
| Power mode and background workload | Phase 0 isolated-subprocess sweep (note: hybrid P/E-core clock variance observed between ~7.4 s and ~24 s model load) |

Use a fixed, representative and non-sensitive corpus. Record its file-type mix,
total bytes, and the exact query file. Do not compare runs made from different
corpora as though corpus size were the only variable.

## Reproduction

Install the project and optional RSS sampler in a clean environment:

```powershell
python -m pip install -e ".[dev,ocr]"
python -m pip install psutil
```

Start with a small pipeline check. The generator creates random text files
from 1 KiB to 512 KiB each, so a large matrix can use substantial space.

```powershell
python scripts/bench_index.py --store mocked --files 10 --repeat 1
```

For a larger comparison, vary the batch target across 64, 128 and 256.
The engine caps its ramp at 256, so higher values do not test a higher
steady-state target. A single large file may exceed that target.

Run the publishable end-to-end matrix against a read-only corpus. The data
directory must be dedicated to benchmarking; each repeat clears its database and
file cache but retains the downloaded model:

```powershell
python scripts/bench_index.py --store real `
  --corpus C:\benchmarks\haydar-corpus-10000 `
  --data-dir C:\benchmarks\haydar-data `
  --queries C:\benchmarks\queries.txt `
  --embedding-batch-size 256 --repeat 3 `
  --output benchmark-real-10000.json
```

For the required corpus-size matrix, use fixed 1,000-, 5,000-, and 10,000-file
subsets and run each configuration at least three times. The script emits a
machine-readable JSON record containing machine metadata, corpus bytes, Haydar
configuration, methodology, and every raw run. Publish medians from the raw runs;
retain the JSON as release evidence.

!!! warning "Isolated data directory"
    Never point `--data-dir` at a normal `~/.haydar` directory. Both modes clear
    the benchmark directory's `db` and `cache` children between repeats. The
    script rejects a data directory that contains, or is contained by, the
    corpus. A user-provided corpus is never modified or deleted.

## Indexing results

Historical measurements from the original test machine (`Intel64 Family 6 Model 186 Stepping 2`, 12 logical CPUs, 15.6 GB RAM, Python 3.12.10, CPU only, `all-MiniLM-L6-v2`). Each configuration ran in its own isolated subprocess so ChromaDB HNSW mmaps and cold-start RSS did not contaminate subsequent runs.

### Phase 0 batch-size sweep (real store, 200 synthetic docs, ~1.6 KB avg, 223 chunks, 8 workers)

| Batch size | Model load (s) | Index wall time (s) | Chunks/s | Peak RSS (MB) | Cold (ms) | Warm median (ms) | Warm p95 (ms) |
|------------|----------------|---------------------|----------|---------------|-----------|------------------|---------------|
| 64 | 7.63 | 6.68 | 33.4 | 825.6 | 22.7 | 13.5 | 17.2 |
| 128 | 7.43 | 6.54 | 34.1 | 830.3 | 23.0 | 14.2 | 16.7 |
| 256 | 7.23 | 6.58 | 33.9 | 819.4 | 38.6 | 13.8 | 23.9 |
| 512 | 22.07* | 24.53* | 9.1* | 776.6 | 72.0* | 49.8* | 84.4* |
| 1000 | 24.30* | 24.97* | 8.9* | 781.9 | 77.2* | 47.2* | 85.0* |

*\*Power/hybrid P/E-core clock throttling shifted mid-sweep (visible in `model_load_s` jumping from ~7.4 s to ~22–24 s).*

### Phase 0 worker-count sweep (mocked store, 1,000 synthetic docs, 1,092 chunks, batch size 128)

| Workers | Wall time (s) | Files/min | Peak RSS (MB) |
|---------|---------------|-----------|---------------|
| 4 | 4.82 | 12,448 | 179.8 |
| 8 | 4.96 | 12,101 | 257.4 |
| 16 (`min(32, cpu+4)`) | 6.27 | 9,569 | 393.9 |

**Chosen Phase 0 defaults:** ramp embedding batches `64 → 128 → 256` (steady-state cap `256`, no throughput gain at `1000` and faster first commits/ETA) and cap extraction workers at `min(4, max(1, os.cpu_count() or 1))` (fastest extraction and ~214 MB lower peak RSS than 16 threads).

### Mocked pipeline, 1,000 files

The 1,000-file default-generator (`~256 KB` random text, 76,824 chunks) probe measured `50.19 s`, `481.9 MB` peak RSS, `19.9 files/s`, `4.96 MB/s` (`batch_size=128`, 1 repeat). The full 10,000-file 3-repeat matrix remains pending.

### Real end-to-end indexing

| Corpus | Wall time (s) | Files/min | Peak RSS (MB) | Index size (MB) |
|--------|----------------------|-----------|---------------|-----------------|
| 1,000 realistic docs (1.5 KB avg, 1,092 chunks, 1 run) | 87.39 | 686.6 | 843.0 | 18.84 |

## Semantic search latency

Latency is measured inside the process from calling semantic search until the
first non-empty result batch. The first query is labelled cold within the same process after indexing. It does not measure application startup. The harness
then reports median and p95 across 30 warm queries. This excludes UI typing and
debounce time and fails the run if any benchmark query returns no result.

| Corpus | Cold first result (ms) | Warm median (ms) | Warm p95 (ms) | Idle search RSS (MB) | Queries |
|--------|-------------------------|------------------|---------------|----------------------|---------|
| 1,000 realistic docs (1,092 chunks, 1 run) | 20.9 | 13.2 | 17.0 | 649.9 | `DEFAULT_QUERIES` (5 cycled to 31) |

## Publication rule

Reserve claims about end-to-end throughput, memory or latency for runs with
the real store. Before publishing a speed claim in the README, commit the
benchmark JSON for the 10,000-file run. Report the latency statistic, corpus
size, CPU and RAM alongside a link to this methodology.
