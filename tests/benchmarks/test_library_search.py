"""The benchmark must reject incorrect backends rather than merely time them."""

import json
import os
import runpy
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from django.test import SimpleTestCase, override_settings

from benchmarks import library_search
from benchmarks.library_search import (
    CorrectnessError,
    EngineBackend,
    Query,
    ReferenceBackend,
    Result,
    check_all_pages,
    check_page,
    fixtures,
    main,
    oracle,
    percentile,
    run,
)
from openedx_search.adapters import FilterGroup, FilterTerm, WriteReceipt, register_adapter
from openedx_search.api import SearchQuery
from openedx_search.documents import DocumentError
from tests.fakes import FakeAdapter


class BenchmarkTests(unittest.TestCase):
    """Validate reproducibility, failure detection, scope and adapter translation."""

    def setUp(self):
        """Start with a small, fully indexed corpus."""
        self.documents = fixtures(20, 6, 42)
        self.backend = ReferenceBackend()
        self.backend.upsert(self.documents)

    def test_fixture_seed_is_reproducible(self):
        """The seed fixes the payload and every document ID is unique."""
        self.assertEqual(self.documents, fixtures(20, 6, 42))
        self.assertNotEqual(self.documents, fixtures(20, 6, 43))
        self.assertEqual(len({document["id"] for document in self.documents}), 120)

    def test_scope_membership_is_exact_not_prefix(self):
        """Library 1 must not match libraries 10 through 19."""
        matches = oracle(self.documents, Query(("library_1",)))
        self.assertEqual(len(matches), 6)
        self.assertTrue(all(document["library_id"] == "library_1" for document in matches.values()))

    def test_pagination_retrieves_all_without_order_assumption(self):
        """Check all three result pages and the empty page after them."""
        result = check_all_pages(self.backend, self.documents, Query(("library_1", "library_2"), page_size=5))
        self.assertEqual(result["matched"], 12)
        self.assertEqual(result["pages_checked"], 4)

    def test_authorization_and_kind_are_conjunctive(self):
        """A kind filter must narrow the library scope."""
        result = check_all_pages(self.backend, self.documents, Query(("library_1",), "problem", page_size=1))
        self.assertEqual(result["matched"], 2)

    def test_empty_and_unknown_scope(self):
        """Missing grants and unknown libraries must return no results."""
        for scope in ((), ("library_unknown",)):
            self.assertEqual(self.backend.search(Query(scope)), Result((), 0, True))

    def test_rejects_scope_leak(self):
        """A document from a different library invalidates the run."""
        expected = oracle(self.documents, Query(("library_1",)))
        with self.assertRaisesRegex(CorrectnessError, "unauthorized"):
            check_page(Result((self.documents[0],), 6, True), expected, 20)

    def test_rejects_stale_payload(self):
        """The right ID with an old title is still incorrect."""
        expected = oracle(self.documents, Query(("library_0",)))
        with self.assertRaisesRegex(CorrectnessError, "stale"):
            check_page(Result((dict(self.documents[0], title="wrong"),), 6, True), expected, 20)

    def test_rejects_duplicate_pages(self):
        """Reusing a result across pages must fail the run."""
        repeated = Mock()
        repeated.search.return_value = Result((self.documents[0],), 6, True)
        with self.assertRaisesRegex(CorrectnessError, "duplicate"):
            check_all_pages(repeated, self.documents, Query(("library_0",), page_size=1))

    def test_rejects_truncation_even_if_count_estimated(self):
        """An estimated count cannot mask missing documents."""
        truncated = Mock()
        truncated.search.return_value = Result((), 0, False)
        with self.assertRaisesRegex(CorrectnessError, "missing"):
            check_all_pages(truncated, self.documents, Query(("library_0",)))

    def test_detects_meilisearch_style_thousand_hit_cap(self):
        """A clamped engine window must fail even when the reported total looks plausible."""
        documents = fixtures(1, 1100, 42)
        capped = Mock()

        def search(query):
            start = (query.page - 1) * query.page_size
            return Result(tuple(documents[:1000][start : start + query.page_size]), 1100, False)

        capped.search.side_effect = search
        with self.assertRaisesRegex(CorrectnessError, "retrieval cap"):
            check_all_pages(capped, documents, Query(("library_0",), page_size=250))

    def test_rejects_oversized_page(self):
        """A page cannot return more documents than requested."""
        expected = oracle(self.documents, Query(("library_0",)))
        with self.assertRaisesRegex(CorrectnessError, "cap"):
            check_page(Result(tuple(self.documents[:6]), 6, True), expected, 5)

    def test_rejects_false_exact_count(self):
        """An exact total must agree with the fixture."""
        expected = oracle(self.documents, Query(("library_0",)))
        with self.assertRaisesRegex(CorrectnessError, "count"):
            check_page(Result((), 0, True), expected, 20)

    def test_query_validation_caps(self):
        """Page numbers and sizes must be positive integers within bounds."""
        for values in ({"page": 0}, {"page": True}, {"page_size": 251}, {"page_size": 0}):
            with self.assertRaises(ValueError):
                Query(("library_1",), **values)

    def test_reference_report_is_explicit_and_mutations_converge(self):
        """A repeated write moves one item outside the allowed scope."""
        report = run(
            ReferenceBackend(),
            libraries=10,
            documents_per_library=6,
            authorized_libraries=2,
            iterations=4,
            warmup=1,
            page_size=5,
        )
        self.assertEqual(report["measurement_kind"], "in_memory_reference_only")
        self.assertEqual(report["correctness"]["cases"]["mutation_convergence"]["matched"], 11)
        self.assertEqual(len(report["timings"]["search_ms"]["samples"]), 4)

    def test_nearest_rank_percentiles(self):
        """Use observed samples for percentile estimates."""
        self.assertEqual(percentile(list(range(1, 101)), 50), 50)
        self.assertEqual(percentile(list(range(1, 101)), 95), 95)
        with self.assertRaises(ValueError):
            percentile([], 50)

    def test_retried_mutation_does_not_duplicate(self):
        """Repeated writes to one ID replace the existing document."""
        changed = dict(self.documents[0], library_id="library_9")
        self.backend.upsert([changed])
        self.backend.upsert([changed])
        self.assertEqual(len(self.backend.documents), len(self.documents))
        self.assertEqual(len(self.backend.search(Query(("library_0",))).documents), 5)

    def test_reference_cli(self):
        """Running the module directly should produce a labeled reference report."""
        with TemporaryDirectory() as directory:
            report = Path(directory) / "result.json"
            with patch("sys.argv", ["benchmark", "--output", str(report), "--iterations", "1"]):
                runpy.run_path(library_search.__file__, run_name="__main__")
            self.assertEqual(json.loads(report.read_text())["measurement_kind"], "in_memory_reference_only")

    def test_invalid_inputs(self):
        """Reject an empty corpus and a scope larger than the corpus."""
        with self.assertRaises(ValueError):
            fixtures(0, 1, 42)
        with self.assertRaises(ValueError):
            run(self.backend, libraries=1, authorized_libraries=2)

    def test_unexpected_final_page(self):
        """A correct item cannot arrive past the expected last page."""
        backend = Mock()
        backend.search.side_effect = [Result((), 1, True), Result((self.documents[0],), 1, True)]
        with self.assertRaisesRegex(CorrectnessError, "last page"):
            check_all_pages(backend, self.documents[:1], Query(("library_0",)))

    def test_old_library_total_after_move(self):
        """A successful upsert may still leave the old filter matching one extra item."""
        backend = ReferenceBackend()
        search = backend.search

        def stale_total(query):
            result = search(query)
            if backend.documents["doc_0_0"]["library_id"] == "library_revoked":
                return Result(result.documents, result.total + 1, True)
            return result

        with (
            patch.object(backend, "search", side_effect=stale_total),
            self.assertRaisesRegex(CorrectnessError, "expected 5, got 6"),
        ):
            run(backend, libraries=2, authorized_libraries=1, iterations=1, warmup=0)

    def test_preserve_existing_report(self):
        """A new run needs a fresh destination even if the old file is not a report."""
        with TemporaryDirectory() as directory:
            output = Path(directory) / "report.json"
            output.write_text("prior result")
            with (
                patch("sys.argv", ["benchmark", "--output", str(output)]),
                patch("sys.stderr"),
                self.assertRaises(SystemExit),
            ):
                main()
            self.assertEqual(output.read_text(), "prior result")


@override_settings(
    OPENEDX_SEARCH_DEFAULT_BACKEND="benchmark",
    OPENEDX_SEARCH_BACKENDS={"benchmark": {"engine": "fake", "url": "http://localhost", "api_key": "fake"}},
)
class EngineTests(SimpleTestCase):
    """Exercise the registered schema, validation and API using the repository's test adapter."""

    def setUp(self):
        """Exercise the real registry with a recording adapter."""
        self.adapter = Mock(spec=FakeAdapter)
        register_adapter("fake", lambda registration, config: self.adapter)
        self.backend = EngineBackend("fake", timeout=5)

    def test_scoped_offset_and_empty_scope(self):
        """An empty scope must make no request, and page three starts at offset 40."""
        self.adapter.reconcile.assert_called_once_with()
        self.assertEqual(self.backend.search(Query(())), Result((), 0, True))
        self.adapter.search.assert_not_called()
        self.backend.search(Query(("library_1", "library_10"), "problem", page=3, page_size=20))
        self.adapter.search.assert_called_once_with(
            SearchQuery(
                filters=(
                    FilterGroup((FilterTerm("library_id", ("library_1", "library_10")),)),
                    FilterGroup((FilterTerm("kind", ("problem",)),)),
                ),
                offset=40,
                limit=20,
            )
        )

    def test_schema_rejects_invalid_documents_before_writing(self):
        """Required fields are enforced before the engine sees an update."""
        with self.assertRaises(DocumentError):
            self.backend.upsert([{"id": "missing_fields"}])
        self.adapter.upsert.assert_not_called()

    def test_batched_upserts_wait_until_complete(self):
        """Poll only pending receipts and bound each submission to 1,000 documents."""
        pending = WriteReceipt(task_id=1)
        complete = WriteReceipt(complete=True)
        self.adapter.upsert.side_effect = [pending, complete]
        self.adapter.check_write.side_effect = [pending, complete]
        with patch("benchmarks.library_search.time.sleep") as sleep:
            self.backend.upsert(fixtures(1, 1001, 42))
        self.assertEqual([len(call.args[0]) for call in self.adapter.upsert.call_args_list], [1000, 1])
        self.assertEqual(self.adapter.check_write.call_count, 2)
        sleep.assert_called_once()

    def test_failed_task_stops_the_run(self):
        """A failed first batch prevents submission of the second one."""
        self.adapter.upsert.return_value = WriteReceipt(task_id=1)
        self.adapter.check_write.side_effect = RuntimeError("indexing failed")
        with self.assertRaisesRegex(RuntimeError, "indexing failed"):
            self.backend.upsert(fixtures(1, 1001, 42))
        self.adapter.upsert.assert_called_once()

    def test_pending_write_has_a_deadline(self):
        """An expired deadline stops polling."""
        with patch("benchmarks.library_search.time.monotonic", side_effect=[0, 6]), self.assertRaises(TimeoutError):
            self.backend.wait(WriteReceipt(task_id=1))
        self.adapter.check_write.assert_not_called()

    def test_meilisearch_ceiling_waits_for_settings_task(self):
        """The settings task must finish before the first query, even with task ID zero."""
        transport = Mock()
        transport.request.return_value = {"taskUid": 0}
        self.adapter.check_write.return_value = WriteReceipt(complete=True)
        self.backend.set_ceiling(transport, 9500)
        transport.request.assert_called_once_with(
            "PATCH", f"/indexes/{self.backend.index}/settings", body={"pagination": {"maxTotalHits": 9500}}
        )
        self.adapter.check_write.assert_called_once_with(WriteReceipt(task_id=0))

    def test_malformed_settings_task_is_rejected(self):
        """A missing or malformed task ID must stop setup."""
        transport = Mock()
        for response in (None, {}, {"taskUid": True}, {"taskUid": -1}, {"taskUid": "35"}):
            transport.request.return_value = response
            with self.assertRaisesRegex(ValueError, "receipt"):
                self.backend.set_ceiling(transport, 9500)
        self.adapter.check_write.assert_not_called()

    @patch.dict(os.environ, BENCHMARK_ENGINE_API_KEY="test")
    def test_invalid_configuration_fails_before_engine_setup(self):
        """Reject invalid options without touching the engine."""
        with TemporaryDirectory() as directory, patch("benchmarks.library_search.configure_engine") as setup:
            output = Path(directory) / "result.json"
            for flags in (
                ["--engine", "typesense", "--meilisearch-max-total-hits", "1000"],
                ["--engine", "meilisearch", "--meilisearch-max-total-hits", "0"],
                ["--engine", "typesense"],
                ["--engine", "meilisearch", "--url", "http://localhost", "--write-timeout", "nan"],
            ):
                with (
                    patch("sys.argv", ["benchmark", "--output", str(output), *flags]),
                    patch("sys.stderr"),
                    self.assertRaises(SystemExit),
                ):
                    main()
            setup.assert_not_called()

    @patch.dict(os.environ, BENCHMARK_ENGINE_API_KEY="test")
    @override_settings(
        OPENEDX_SEARCH_BACKENDS={"benchmark": {"engine": "missing", "url": "http://localhost", "api_key": "test"}}
    )
    def test_missing_adapter_writes_no_report(self):
        """A missing installation must never silently select the reference backend."""
        with TemporaryDirectory() as directory:
            output = Path(directory) / "report.json"
            args = ["benchmark", "--engine", "typesense", "--url", "http://localhost", "--output", str(output)]
            with (
                patch("sys.argv", args),
                patch("benchmarks.library_search.configure_engine"),
                patch("sys.stderr"),
                self.assertRaises(SystemExit),
            ):
                main()
            self.assertFalse(output.exists())

    @patch.dict(os.environ, BENCHMARK_ENGINE_API_KEY="test")
    def test_engine_report(self):
        """Drive the CLI through Django and the consumer API without an HTTP server."""
        store = ReferenceBackend()

        def write(documents):
            store.upsert(documents)
            return WriteReceipt(complete=True)

        def read(query):
            scope, *kind = [group.terms[0].values for group in query.filters]
            return store.search(
                Query(scope, kind[0][0] if kind else None, query.offset // query.limit + 1, query.limit)
            )

        self.adapter.upsert.side_effect = write
        self.adapter.search.side_effect = read
        self.adapter.check_write.return_value = WriteReceipt(complete=True)
        with (
            TemporaryDirectory() as directory,
            patch("benchmarks.library_search.settings") as config,
            patch("benchmarks.library_search.django.setup") as setup,
            patch("benchmarks.library_search.import_module") as module,
        ):
            transport = module.return_value.HTTPTransport.return_value
            transport.request.return_value = {"taskUid": 1}
            for engine, options in (("meilisearch", ["--meilisearch-max-total-hits", "9500"]), ("typesense", [])):
                output = Path(directory) / f"{engine}.json"
                args = [
                    "benchmark",
                    "--engine",
                    engine,
                    "--url",
                    "http://localhost",
                    "--libraries",
                    "2",
                    "--authorized-libraries",
                    "1",
                    "--iterations",
                    "1",
                    "--output",
                    str(output),
                    *options,
                ]
                with patch("sys.argv", args):
                    main()
                report = json.loads(output.read_text())
                self.assertEqual(report["mode"], engine)
                self.assertEqual(report["correctness"]["cases"]["mutation_convergence"]["matched"], 5)
                self.assertGreaterEqual(report["timings"]["submission_seconds"], 0)
                self.assertEqual(report["timings"]["confirmation_wait_seconds"], 0)
                self.assertEqual(
                    config.configure.call_args.kwargs["OPENEDX_SEARCH_BACKENDS"]["benchmark"]["engine"], engine
                )
            self.assertEqual(setup.call_count, 2)
            transport.request.assert_called_once()
