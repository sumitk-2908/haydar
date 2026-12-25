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
steady-state target. Larger files use multiple requests under one journal entry.

Run the backend benchmark against a read-only corpus. Use a dedicated data
directory. Each repeat uses a fresh child directory and can copy a preloaded
model cache from the supplied directory.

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
    Both modes clean up only their own temporary directories. The
    script rejects a data directory that contains, or is contained by, the
    corpus. A user-provided corpus is never modified or deleted.

## Frozen retrieval comparison

The [synthetic answer key](https://github.com/sumitk-2908/haydar/blob/master/scripts/relevance.psv) contains one row per file. The columns are the relative name, passage and zero or more meaning queries, separated by pipes. Only document content goes into the temporary corpus. The runner adds surrounding text to the late passage and renders four signs for OCR. It uses a separate profile, the local MiniLM snapshot, the development ripgrep binary, Arial and installed English Tesseract. Run from the repository root with Pillow and the OCR dependencies installed.

```powershell
python scripts/bench_relevance.py --tokens 160 --compare docs/benchmarks/beta.json --output results/160.json
python scripts/bench_relevance.py --tokens 224 --compare docs/benchmarks/beta.json --output results/224.json
```

For a baseline, omit `--tokens` and set `PYTHONPATH` to that checkout's `src` directory before invoking the same runner. The recorded release used tag v0.8.0 (381ecc0). The beta used the pre-H working tree based on 8ff0624 with phases A through G. The runner rejects comparisons across different answer keys or model revisions.

| Report | English Hit@1 | Hit@5 | MRR@5 | Wrong top folder | Missed English passages |
|---|---:|---:|---:|---:|---:|
| [Release](benchmarks/release.json) | 94% | 96% | 0.95 | 3 | 2 |
| [Beta](benchmarks/beta.json) | 94% | 96% | 0.95 | 3 | 2 |
| [160 tokens](benchmarks/tokens160.json) | 96% | 100% | 0.98 | 2 | 0 |
| [224 tokens](benchmarks/tokens224.json) | 96% | 100% | 0.98 | 2 | 0 |

Rank is the first matching file in the top five. A miss contributes zero reciprocal rank. The reports identify queries by zero-based order and list every worsened rank. The 50 English queries are two per target file. Both token settings recovered queries 44 and 45 without a loss. The 224-token preset used 57 chunks compared with 61 at 160 tokens. All five multilingual queries ranked first on this small set. OCR ranked three of four first and missed query 57 in every run. The release also returned the excluded keyword in case 3. Both token runs passed the scope, keyword and stored-passage checks.

The six unrelated semantic queries returned top similarities up to 0.406. The provisional weak-match label starts below 0.42 and keeps the results visible. Retest on a larger independent set before treating this as a reliable cutoff.

## Desktop measurements

Use a dedicated Windows desktop with 16 GB RAM, a local SSD, the model already cached and `psutil` installed. Keep other workloads and power settings stable. The benchmark opens and hides a real search window, so leave the desktop idle. Each run starts separate indexing and GUI interpreters under a new temporary profile with network model access disabled. The deterministic 1k and 5k subsets are prefixes of the 10k mix of text, Markdown, CSV, Python and JSON files. These short documents do not represent large PDF or OCR workloads.

```powershell
python scripts/bench_desktop.py --output results/matrix
python scripts/bench_desktop.py --sizes 10000 --repeat 1 --hours 8 --output results/soak
```

The default matrix runs each size three times. It requires a completed index and matching file counts. Cold focus starts at process launch. Native Windows focus latency starts at the hotkey listener callback and excludes OS key delivery. The Qt probe times the final key through the first result row paint, including debounce. It measures 100 warm queries, 100 previews and 100 queries during repeated forced indexing. Pause starts after the concurrent queries. Quit includes interpreter exit. The soak edits one file each minute and verifies the watcher's stored hash. Offscreen runs omit native activation and only exercise the Qt pipeline.

### Offscreen smoke measurements

Both runs used the same 1,000 files, local MiniLM and persistent Chroma on Windows 11. Each condition includes 100 samples. The working tree included uncommitted changes on top of 8ff0624. Other tests ran during the first measurement. Workloads differed, so these runs cannot isolate the effect of the code change.

| Run | Warm p95 | During indexing p95 | Preview p95 | Quit |
|---|---:|---:|---:|---:|
| [Before limiting inference slices](benchmarks/offscreen-before.json) | 357 ms | 2,173 ms | 107 ms | 2.27 s |
| [16 chunks per inference call](benchmarks/offscreen-after.json) | 291 ms | 586 ms | 103 ms | 2.12 s |

The second run took 16.52 seconds to index, committed the first batch at 8.72 seconds and peaked at 678 MiB RSS during indexing. The first semantic query after a fresh GUI launch took 7.80 seconds.

### Native Windows measurements, 25 December 2026

Windows 11 x64, 15.65 GiB RAM, Intel family 6 model 186, 12 logical CPUs, Python 3.12.10, CPU-only MiniLM revision `1110a243fdf4706b3f48f1d95db1a4f5529b4d41` and persistent Chroma. The working tree included changes on top of `4165295`. All nine runs indexed the expected file count and exited cleanly. Each latency column gives the median of three per-run p95 values in milliseconds, with 100 observations per run.

| Files | Focus | Warm result | Preview | During indexing | Index time (s) | Indexing peak RSS (MiB) | Desktop RSS (MiB) | Database after load (MiB) |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1,000 | 24.15 | 327.23 | 105.38 | 659.00 | 14.62 | 672.02 | 830.53 | 22.41 |
| 5,000 | 23.73 | 302.88 | 104.58 | 667.93 | 48.73 | 693.78 | 845.48 | 38.02 |
| 10,000 | 18.37 | 292.27 | 105.26 | 638.43 | 89.86 | 708.06 | 860.21 | 57.58 |

At 10k the median cold focus took 783 ms and the first query took 9.01 s. First commit took 6.16 s, pause acknowledgement 939 ms and quit 1.32 s. Before the watcher changes, median warm and concurrent p95 were 309 and 672 ms, and indexing took 88.05 s. Idle CPU samples now follow a 15-second settling period, so they cannot isolate the effect of the watcher change.

For this exact 10k corpus and machine, investigate a three-run median above 91 s indexing, 710 MiB peak indexing RSS, 861 MiB desktop RSS or 58 MiB loaded database size. These review thresholds round the largest observed post-change run up to the next whole unit. They are sensitive to machine load. Repeat the matrix before treating an overage as a regression.

The 15-minute and three-hour runs verified 15/15 and 180/180 edits respectively. The longer run had zero queue drops, OS overflows or writer failures. Verification averaged 2.06 s and peaked at 4.55 s. Median normalized idle CPU was 0.14%. The fitted RSS trend was +3.21 MiB/hour and database growth was zero. The eight-hour check is still pending.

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
