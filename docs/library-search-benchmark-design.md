# Library search benchmark

Run this benchmark to check whether a search engine returns every matching document across pages.
The same seeded data also lets you measure how long a client spends submitting writes, waiting for
indexing, and searching. Run it from the repository root with Python 3.12 or later.

## Check the fixture locally

```sh
uv sync --frozen --group test
.venv/bin/python -m pytest tests/benchmarks
.venv/bin/python -m benchmarks.library_search --engine reference --output reference.json
```

Reference mode scans an in-memory list. Use it to check the fixture and expected results.
Only live runs measure a search engine. Choose a new output path for each run. The command
writes a report only after all checks pass and refuses to overwrite an existing file.

## Run against a disposable engine

Each live run creates a randomly named index. Use a dedicated local engine you can discard
afterward. Supply its write key through `BENCHMARK_ENGINE_API_KEY` and provide the server
version in `BENCHMARK_ENGINE_VERSION`. The report records the index name and version, never the key.
For Typesense, use a key that can also manage collections and aliases.

The [write API](https://github.com/openedx/openedx-search/pull/32) and
[search API](https://github.com/openedx/openedx-search/pull/34) are on `main`.
Live runs also require a revision that registers the selected engine. If your installed version
already includes it, set `BENCHMARK_ADAPTER_REVISION` to that revision and skip this step.

To try both proposed adapters before they land, use the following pinned snapshot of the
[upstream conformance work](https://github.com/openedx/openedx-search/pull/55).
This selects just the library source for the current shell and keeps the benchmark from this checkout.
The snapshot is under review and its behavior may differ from the final release.

```sh
export BENCHMARK_ADAPTER_REVISION=54a9bd1839e78406b7d97714f6706c3e28ea43a3
git fetch --no-tags https://github.com/openedx/openedx-search.git "$BENCHMARK_ADAPTER_REVISION"
adapter_dir=$(mktemp -d)
git archive "$BENCHMARK_ADAPTER_REVISION" src/openedx_search | tar -xf - -C "$adapter_dir"
export PYTHONPATH="$adapter_dir/src"
```

Start with 20 libraries and grant access to 12. The first query should return 72 documents.
After moving one document outside the selected libraries and repeating the write, expect 71.

```sh
# Set BENCHMARK_ENGINE_API_KEY for the running Meilisearch instance first.
export BENCHMARK_ENGINE_VERSION=v1.56.2
.venv/bin/python -m benchmarks.library_search --engine meilisearch --url http://127.0.0.1:7700 \
  --libraries 20 --authorized-libraries 12 --page-size 250 \
  --meilisearch-max-total-hits 9500 --output meili-small.json

# Switch BENCHMARK_ENGINE_API_KEY to the Typesense instance before running this command.
export BENCHMARK_ENGINE_VERSION=30.2
.venv/bin/python -m benchmarks.library_search --engine typesense --url http://127.0.0.1:8108 \
  --libraries 20 --authorized-libraries 12 --page-size 250 --output typesense-small.json
```

For 60,000 documents, repeat each command with `--libraries 10000 --authorized-libraries 1501`
and a new output file. The default six documents per library yield 9,006 matches before the move
and 9,005 afterward. With pages of 250, the 37th page contains the final six matches and the
38th must be empty. Meilisearch checks the entire requested window, so the example sets
`maxTotalHits` to 9,500 on the new index before ingest. The setting is optional and applies
only to Meilisearch. A smaller ceiling can cause a page request to fail.

## Read the report

- Compare `fixture_sha256`, the seed, the corpus size and the number of selected libraries.
  Increasing corpus size and increasing the number of libraries in the filter are different experiments.
- The benchmark registers `id`, `library_id`, `kind` and `title`. A separate scan computes the
  expected documents. The benchmark compares full payloads and IDs across pages regardless of order.
  It rejects stale, missing, duplicate and unexpected hits. Exact totals must agree with the scan.
- The scope filter and the content type filter must both match. An empty scope returns no hits
  without querying the engine. The benchmark uses a backend key and synthetic filters.
  It does not exercise Studio permissions, signed credentials or the publication pipeline.
- `submission_seconds` includes validation and write calls for the initial batches of up to 1,000
  documents. `confirmation_wait_seconds` includes polling and time between polls. A synchronous
  write contributes no polling time. The timeout applies to each pending receipt.
- `search_ms` measures the first page of the scoped problem query. The report includes raw samples
  and nearest-rank p50 and p95 values after warmup. Verification runs outside the search timer.
  `mutation_and_verification_seconds` includes the update, retry and final scan.

Record the engine version and hardware alongside the timings. A passing run establishes correctness
for this dataset and configuration. It sets no performance threshold.
