"""Reproducible oracle checks and timing; run with python -m benchmarks.library_search."""

# Primitive integer checks deliberately reject boolean limits and receipts.
# pylint: disable=unidiomatic-typecheck

import argparse
import hashlib
import json
import math
import os
import platform
import random
import time
from dataclasses import dataclass
from importlib import import_module
from pathlib import Path
from uuid import uuid4

import django
from django.conf import settings

from openedx_search import api
from openedx_search.adapters import AdapterNotRegistered, FilterGroup, FilterTerm, WriteReceipt, get_adapter
from openedx_search.adapters import SearchResult as Result
from openedx_search.registry import UseCaseRegistration, register_use_case
from openedx_search.schema import Capabilities, Field, FieldType, IndexSchema, Searchable


class CorrectnessError(RuntimeError):
    """An engine returned missing, duplicated, stale, or unauthorized documents."""


@dataclass(frozen=True)
class Query:
    """Exact trusted library scope plus ANDed authoring filters."""

    libraries: tuple[str, ...]
    kind: str | None = None
    page: int = 1
    page_size: int = 20

    def __post_init__(self):
        """Validate primitive integer pagination bounds."""
        if type(self.page) is not int or self.page < 1:
            raise ValueError("page must be a positive integer")
        if type(self.page_size) is not int or not 1 <= self.page_size <= 250:
            raise ValueError("page_size must be between 1 and 250")


SCHEMA = IndexSchema(
    name="library_benchmark",
    fields=(
        Field("id", FieldType.STRING, required=True),
        Field("library_id", FieldType.STRING, required=True, capabilities=Capabilities(filterable=True)),
        Field("kind", FieldType.STRING, required=True, capabilities=Capabilities(filterable=True)),
        Field("title", FieldType.STRING, required=True, capabilities=Capabilities(searchable=Searchable(order=1))),
    ),
)


def fixtures(libraries, documents_per_library, seed):
    """Generate deterministic flat strings for the registered benchmark schema."""
    if libraries < 1 or documents_per_library < 1:
        raise ValueError("fixture dimensions must be positive")
    rng = random.Random(seed)
    return [
        {
            "id": f"doc_{library}_{offset}",
            "library_id": f"library_{library}",
            "kind": ("problem", "video", "html")[offset % 3],
            "title": f"Synthetic {rng.choice(('algebra', 'biology', 'history'))} lesson {offset}",
        }
        for library in range(libraries)
        for offset in range(documents_per_library)
    ]


def oracle(documents, query):
    """Independent expected set: exact scope membership and conjunctive kind."""
    allowed = frozenset(query.libraries)
    return {
        document["id"]: document
        for document in documents
        if document["library_id"] in allowed and (query.kind is None or document["kind"] == query.kind)
    }


class ReferenceBackend:
    """Linear in-memory implementation; timings are NOT search-engine measurements."""

    mode = "reference"

    def __init__(self):
        """Initialize an empty reference document store."""
        self.documents = {}

    def upsert(self, documents):
        """Immediately apply idempotent writes."""
        for document in documents:
            self.documents[document["id"]] = dict(document)

    def search(self, query):
        """Return exact authorized matches with stable ID pagination."""
        allowed = set(query.libraries)
        matches = sorted(
            (
                dict(document)
                for document in self.documents.values()
                if document["library_id"] in allowed and (query.kind is None or document["kind"] == query.kind)
            ),
            key=lambda document: document["id"],
        )
        start = (query.page - 1) * query.page_size
        return Result(tuple(matches[start : start + query.page_size]), len(matches), True)


def configure_engine(mode, url):
    """Initialize a standalone Django process using only the disposable engine."""
    key = os.environ["BENCHMARK_ENGINE_API_KEY"]
    settings.configure(
        INSTALLED_APPS=["openedx_search"],
        OPENEDX_SEARCH_DEFAULT_BACKEND="benchmark",
        OPENEDX_SEARCH_BACKENDS={"benchmark": {"engine": mode, "url": url, "api_key": key}},
    )
    django.setup()


class EngineBackend:
    """Use the registered schema and upstream consumer API for all measured work."""

    def __init__(self, mode, timeout):
        """Prepare a unique index outside the timed section."""
        self.mode = mode
        self.timeout = timeout
        self.index = f"library_benchmark_{uuid4().hex}"
        self.submission_seconds = 0.0
        self.wait_seconds = 0.0
        registration = UseCaseRegistration(use_case=self.index, index=self.index, schema=SCHEMA)
        register_use_case(registration)
        # Index provisioning is an adapter operation on the initial public API.
        get_adapter(registration).reconcile()

    def set_ceiling(self, transport, maximum):
        """Set the Meilisearch retrieval window only on this run's new index."""
        response = transport.request(
            "PATCH", f"/indexes/{self.index}/settings", body={"pagination": {"maxTotalHits": maximum}}
        )
        task_id = response.get("taskUid") if isinstance(response, dict) else None
        if type(task_id) is not int or task_id < 0:
            raise ValueError("Invalid Meilisearch settings task receipt")
        self.wait(WriteReceipt(task_id=task_id))

    def wait(self, receipt):
        """Stop at the deadline and propagate failed writes from the engine."""
        deadline = time.monotonic() + self.timeout
        while not receipt.complete:
            if time.monotonic() >= deadline:
                raise TimeoutError("Write did not converge within timeout")
            receipt = api.check_write(self.index, receipt)
            if not receipt.complete:
                time.sleep(0.05)

    def upsert(self, documents):
        """Measure each submission separately from its asynchronous completion."""
        for offset in range(0, len(documents), 1000):
            batch = documents[offset : offset + 1000]
            started = time.perf_counter()
            receipt = api.upsert(self.index, batch)
            submitted = time.perf_counter()
            self.submission_seconds += submitted - started
            if not receipt.complete:
                self.wait(receipt)
                self.wait_seconds += time.perf_counter() - submitted

    def search(self, query):
        """Combine library membership and content type with AND, and deny empty scopes."""
        if not query.libraries:
            return Result((), 0, True)
        groups = [FilterGroup((FilterTerm("library_id", query.libraries),))]
        if query.kind is not None:
            groups.append(FilterGroup((FilterTerm("kind", (query.kind,)),)))
        return api.search(
            self.index,
            api.SearchQuery(
                filters=tuple(groups),
                offset=(query.page - 1) * query.page_size,
                limit=query.page_size,
            ),
        )


def check_page(result, expected, page_size, seen=None):
    """Check zero leaks, correct document payloads, pagination bounds and duplicates."""
    if len(result.documents) > page_size:
        raise CorrectnessError("page-size cap violated")
    if result.total_is_exact and result.total != len(expected):
        raise CorrectnessError(f"exact count disagrees with oracle: expected {len(expected)}, got {result.total}")
    seen = set() if seen is None else seen
    for document in result.documents:
        identifier = document.get("id")
        if identifier not in expected:
            raise CorrectnessError("unauthorized or nonmatching document returned")
        if document != expected[identifier]:
            raise CorrectnessError("stale or incorrect document payload returned")
        if identifier in seen:
            raise CorrectnessError("duplicate document across pagination")
        seen.add(identifier)
    return seen


def check_all_pages(backend, documents, query):
    """Compare retrieved IDs with oracle, independent of backend relevance order."""
    expected = oracle(documents, query)
    seen = set()
    pages = math.ceil(len(expected) / query.page_size)
    exact_counts = True
    for page in range(1, pages + 2):
        result = backend.search(Query(query.libraries, query.kind, page, query.page_size))
        exact_counts &= result.total_is_exact
        check_page(result, expected, query.page_size, seen)
        if page > pages and result.documents:
            raise CorrectnessError("documents returned beyond expected last page")
    if seen != set(expected):
        raise CorrectnessError("missing authorized documents or engine retrieval cap reached")
    return {"matched": len(seen), "pages_checked": pages + 1, "counts_exact": exact_counts}


def percentile(samples, percentage):
    """Nearest-rank percentiles, documented and reproducible."""
    if not samples:
        raise ValueError("percentile needs samples")
    return sorted(samples)[max(0, math.ceil(len(samples) * percentage / 100) - 1)]


def run(
    backend,
    *,
    libraries=1000,
    documents_per_library=6,
    seed=42,
    authorized_libraries=20,
    iterations=30,
    warmup=5,
    page_size=20,
):
    """Run scoped correctness, repeat-query timings and authorization mutation checks."""
    if not 1 <= authorized_libraries <= libraries or iterations < 1 or warmup < 0:
        raise ValueError("invalid scope or iteration count")
    documents = fixtures(libraries, documents_per_library, seed)
    fixture_hash = hashlib.sha256(json.dumps(documents, sort_keys=True).encode()).hexdigest()
    scope = tuple(f"library_{index}" for index in range(authorized_libraries))
    query = Query(scope, "problem", page_size=page_size)
    started = time.perf_counter()
    backend.upsert(documents)
    ingest_seconds = time.perf_counter() - started
    ingest = {"ingest_seconds": ingest_seconds}
    if isinstance(backend, EngineBackend):
        ingest["submission_seconds"] = backend.submission_seconds
        ingest["confirmation_wait_seconds"] = backend.wait_seconds
    correctness = {
        "all_authorized": check_all_pages(backend, documents, Query(scope, page_size=page_size)),
        "kind_and_scope": check_all_pages(backend, documents, query),
        "empty_scope": check_all_pages(backend, documents, Query((), page_size=page_size)),
        "unknown_scope": check_all_pages(backend, documents, Query(("library_unknown",), page_size=page_size)),
        "maximum_page_size": check_all_pages(backend, documents, Query(scope, "problem", page_size=250)),
    }
    expected = oracle(documents, query)
    timings = []
    for iteration in range(warmup + iterations):
        started = time.perf_counter()
        result = backend.search(query)
        elapsed = (time.perf_counter() - started) * 1000
        check_page(result, expected, page_size)
        if iteration >= warmup:
            timings.append(elapsed)
    # Revoke by moving a document outside the trusted scope; also update a payload
    # and retry the identical upsert. This is content convergence, not ACL integration.
    moved = dict(documents[0], library_id="library_revoked", title="Revoked content")
    changed = dict(documents[1] if len(documents) > 1 else documents[0], title="Updated synthetic content")
    mutations = [changed, moved]
    started = time.perf_counter()
    backend.upsert(mutations)
    backend.upsert(mutations)
    current = {document["id"]: document for document in documents}
    current.update({document["id"]: document for document in mutations})
    correctness["mutation_convergence"] = check_all_pages(
        backend,
        list(current.values()),
        Query(scope, page_size=page_size),
    )
    mutation_seconds = time.perf_counter() - started
    return {
        "schema_version": 2,
        "mode": backend.mode,
        "measurement_kind": "in_memory_reference_only" if backend.mode == "reference" else "real_engine_http",
        "performance_claim": (
            "No real-engine scalability claim"
            if backend.mode == "reference"
            else "Client-observed local engine timings; record engine/host metadata before comparison"
        ),
        "runtime": {"python": platform.python_version(), "platform": platform.platform()},
        "parameters": {
            "libraries": libraries,
            "documents_per_library": documents_per_library,
            "documents": len(documents),
            "seed": seed,
            "authorized_libraries": authorized_libraries,
            "iterations": iterations,
            "warmup": warmup,
            "page_size": page_size,
        },
        "fixture_sha256": fixture_hash,
        "correctness": {
            "status": "passed",
            "cases": correctness,
            "authorization_leaks": 0,
            "validation_scope": (
                "Explicit exact query filters with backend/admin credentials; "
                "no signed-token, DB-grant or ACL-revocation enforcement is verified"
            ),
        },
        "timings": {
            **ingest,
            "mutation_and_verification_seconds": mutation_seconds,
            "search_ms": {
                "p50": percentile(timings, 50),
                "p95": percentile(timings, 95),
                "min": min(timings),
                "max": max(timings),
                "samples": timings,
            },
        },
    }


def main():
    """Write report only after every correctness check succeeds."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--engine", choices=("reference", "meilisearch", "typesense"), default="reference")
    parser.add_argument("--url")
    parser.add_argument("--write-timeout", type=float, default=60)
    parser.add_argument(
        "--meilisearch-max-total-hits",
        type=int,
        help="Explicit retrieval ceiling for this disposable Meilisearch index only",
    )
    parser.add_argument("--libraries", type=int, default=1000)
    parser.add_argument("--documents-per-library", type=int, default=6)
    parser.add_argument("--authorized-libraries", type=int, default=20)
    parser.add_argument("--seed", type=int, default=42)
    parser.add_argument("--iterations", type=int, default=30)
    parser.add_argument("--warmup", type=int, default=5)
    parser.add_argument("--page-size", type=int, default=20)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if args.output.exists():
        parser.error("choose a new --output path for each run")
    if args.meilisearch_max_total_hits is not None and (
        args.engine != "meilisearch" or args.meilisearch_max_total_hits < 1
    ):
        parser.error("meilisearch-max-total-hits requires Meilisearch and a positive integer")
    if args.engine == "reference":
        backend = ReferenceBackend()
    else:
        if not args.url or not os.environ.get("BENCHMARK_ENGINE_API_KEY"):
            parser.error("live engines require --url and BENCHMARK_ENGINE_API_KEY")
        if not math.isfinite(args.write_timeout) or args.write_timeout <= 0:
            parser.error("write-timeout must be finite and positive")
        configure_engine(args.engine, args.url)
        try:
            backend = EngineBackend(args.engine, args.write_timeout)
        except AdapterNotRegistered:
            parser.error(f"install an openedx-search revision with the {args.engine} adapter or use --engine reference")
        if args.meilisearch_max_total_hits is not None:
            # Only installations with the Meilisearch adapter ship the engine transport.
            transport = import_module("openedx_search.transport").HTTPTransport(
                args.url, {"Authorization": f"Bearer {os.environ['BENCHMARK_ENGINE_API_KEY']}"}
            )
            backend.set_ceiling(transport, args.meilisearch_max_total_hits)
    report = run(
        backend,
        libraries=args.libraries,
        documents_per_library=args.documents_per_library,
        authorized_libraries=args.authorized_libraries,
        seed=args.seed,
        iterations=args.iterations,
        warmup=args.warmup,
        page_size=args.page_size,
    )
    if args.engine != "reference":
        report["index_name"] = backend.index
        report["engine_version"] = os.environ.get("BENCHMARK_ENGINE_VERSION", "unrecorded")
        report["host_notes"] = os.environ.get("BENCHMARK_HOST_NOTES", "unrecorded")
        report["meilisearch_max_total_hits"] = args.meilisearch_max_total_hits
        report["adapter_revision"] = os.environ.get("BENCHMARK_ADAPTER_REVISION", "unrecorded")
    args.output.parent.mkdir(parents=True, exist_ok=True)
    with args.output.open("x", encoding="utf-8") as output:
        output.write(json.dumps(report, indent=2) + "\n")
    print(f"{args.engine}: correctness passed; {report['parameters']['documents']} documents; report {args.output}")


if __name__ == "__main__":
    main()
