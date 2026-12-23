"""Offline tests for the Semantic Scholar client: throttling, retries and paging."""

import asyncio
import json
import os
import unittest
from unittest import mock

import requests

from paper_search_mcp import server
from paper_search_mcp.academic_platforms.semantic import SemanticSearcher
from paper_search_mcp.errors import SourceError


def response(status=200, payload=None):
    r = requests.Response()
    r.status_code = status
    r._content = json.dumps(payload if payload is not None else {}).encode()
    r.url = "https://example.invalid/"
    return r


def paper(i=1, **fields):
    return {"paperId": f"p{i}", "title": f"Paper {i}", **fields}


def search_page(start, count, next_offset=None):
    data = {"total": 5000, "offset": start, "data": [paper(i) for i in range(start, start + count)]}
    if next_offset is not None:
        data["next"] = next_offset
    return response(payload=data)


def link_page(offset, count, next_offset=None, key="citingPaper"):
    data = {"offset": offset, "data": [
        {"contexts": [f"context {i}"], "intents": ["methodology"], "isInfluential": i % 2 == 0,
         key: paper(i)}
        for i in range(offset, offset + count)
    ]}
    if next_offset is not None:
        data["next"] = next_offset
    return response(payload=data)


class Clock:
    """Stands in for time.monotonic and time.sleep."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps = []

    def monotonic(self):
        return self.now

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.now += seconds


class MockedHttp(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.get = mock.Mock()
        for patcher in (
            mock.patch("requests.Session.get", self.get),
            mock.patch("time.monotonic", self.clock.monotonic),
            mock.patch("time.sleep", self.clock.sleep),
            mock.patch.object(SemanticSearcher, "_next_request_at", 0.0),
            mock.patch.dict(os.environ, {"SEMANTIC_SCHOLAR_API_KEY": "test-key"}),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)
        self.searcher = SemanticSearcher()

    def params(self, call=0):
        return self.get.call_args_list[call].kwargs["params"]


class TestThrottleAndRetry(MockedHttp):
    def test_requests_are_spaced_across_instances(self):
        self.get.return_value = response(payload=paper())
        self.searcher.get_paper_details("a")
        SemanticSearcher().get_paper_details("b")
        self.assertEqual(len(self.clock.sleeps), 1)
        self.assertAlmostEqual(self.clock.sleeps[0], SemanticSearcher.MIN_INTERVAL)

    def test_no_wait_when_already_spaced(self):
        self.get.return_value = response(payload=paper())
        self.searcher.get_paper_details("a")
        self.clock.now += 5
        self.searcher.get_paper_details("b")
        self.assertEqual(self.clock.sleeps, [])

    def test_retries_rate_limit_and_gateway_errors(self):
        self.get.side_effect = [response(429), response(504), response(payload=paper())]
        self.assertEqual(self.searcher.get_paper_details("a").title, "Paper 1")
        self.assertEqual(self.get.call_count, 3)
        self.assertEqual(self.clock.sleeps, [2, 4])

    def test_gives_up_after_max_attempts(self):
        self.get.return_value = response(429)
        with self.assertRaises(SourceError) as context:
            self.searcher.get_paper_details("a")
        self.assertEqual(context.exception.status, 429)
        self.assertEqual(self.get.call_count, SemanticSearcher.MAX_ATTEMPTS)
        self.assertEqual(self.clock.sleeps, [2, 4, 8, 8, 8, 8, 8])

    def test_other_errors_are_not_retried(self):
        self.get.return_value = response(400, {"error": "bad"})
        with self.assertRaises(SourceError):
            self.searcher.get_paper_details("a")
        self.assertEqual(self.get.call_count, 1)


class TestParsing(MockedHttp):
    def test_paper_with_null_fields_is_kept(self):
        item = paper(publicationDate=None, authors=None, abstract=None, externalIds=None,
                     citationCount=None, openAccessPdf=None, year=2025, venue="")
        self.get.return_value = response(payload={"total": 1, "data": [item]})
        [result] = self.searcher.search("x")
        self.assertIsNone(result.published_date)
        self.assertEqual(result.extra, {"year": 2025})

    def test_pdf_url_and_identifiers(self):
        item = paper(openAccessPdf={"url": "https://example.invalid/a.pdf"},
                     externalIds={"ArXiv": "2402.00001", "DOI": "10.1/x"})
        self.get.return_value = response(payload=item)
        result = self.searcher.get_paper_details("ARXIV:2402.00001")
        self.assertIn("openAccessPdf", self.params()["fields"])
        self.assertEqual(result.pdf_url, "https://example.invalid/a.pdf")
        self.assertEqual(result.doi, "10.1/x")
        self.assertEqual(result.extra["arxiv_id"], "2402.00001")

    def test_id_is_escaped(self):
        self.get.return_value = response(payload=paper())
        self.searcher.get_paper_details("DOI:10.1/a#b?c")
        self.assertTrue(self.get.call_args.args[0].endswith("/paper/DOI:10.1/a%23b%3Fc"))


class TestSearchPaging(MockedHttp):
    def test_pages_beyond_100(self):
        self.get.side_effect = [search_page(0, 100, 100), search_page(100, 50, 150)]
        self.assertEqual(len(self.searcher.search("x", max_results=150)), 150)
        self.assertEqual((self.params(1)["offset"], self.params(1)["limit"]), (100, 50))

    def test_stops_below_the_result_window(self):
        self.get.side_effect = [
            search_page(start, min(100, 999 - start), min(start + 100, 999))
            for start in range(0, 999, 100)
        ]
        self.assertEqual(len(self.searcher.search("x", max_results=5000)), 999)
        self.assertEqual((self.params(9)["offset"], self.params(9)["limit"]), (900, 99))
        self.assertEqual(self.get.call_count, 10)


class TestCitationsAndReferences(MockedHttp):
    def test_all_pages_are_fetched(self):
        self.get.side_effect = [link_page(0, 1000, 1000), link_page(1000, 200)]
        papers, next_offset, capped = self.searcher.get_citations("a", max_results=5000, year="2024:")
        self.assertEqual(len(papers), 1200)
        self.assertIsNone(next_offset)
        self.assertFalse(capped)
        self.assertEqual(self.params(1)["offset"], 1000)
        self.assertEqual(self.params(1)["publicationDateOrYear"], "2024:")
        self.assertIn("contexts,intents,isInfluential", self.params()["fields"])
        self.assertEqual(papers[0].extra["contexts"], ["context 0"])
        self.assertEqual(papers[0].extra["intents"], ["methodology"])
        self.assertTrue(papers[0].extra["is_influential"])
        self.assertFalse(papers[1].extra["is_influential"])

    def test_next_offset_allows_continuing(self):
        self.get.return_value = link_page(20, 10, 30)
        _, next_offset, capped = self.searcher.get_citations("a", max_results=10, offset=20)
        self.assertEqual((next_offset, capped), (30, False))
        self.assertEqual(self.get.call_count, 1)

    def test_api_window_is_reported(self):
        self.get.return_value = link_page(9000, 999, 9999)
        papers, next_offset, capped = self.searcher.get_citations("a", max_results=2000, offset=9000)
        self.assertEqual(len(papers), 999)
        self.assertEqual(self.params()["limit"], 999)
        self.assertIsNone(next_offset)
        self.assertTrue(capped)

    def test_references_use_cited_paper(self):
        self.get.return_value = link_page(0, 2, key="citedPaper")
        papers, _, _ = self.searcher.get_references("a")
        self.assertEqual([p.title for p in papers], ["Paper 0", "Paper 1"])
        self.assertTrue(self.get.call_args.args[0].endswith("/paper/a/references"))

    def test_unresolved_paper_is_kept(self):
        self.get.return_value = response(payload={"offset": 0, "data": [
            {"citedPaper": {"paperId": None, "title": "Unresolved"}}]})
        [result], _, _ = self.searcher.get_references("a")
        self.assertEqual((result.paper_id, result.title), ("", "Unresolved"))

    def test_withheld_list_is_an_error(self):
        self.get.return_value = response(payload={"data": None})
        with self.assertRaisesRegex(SourceError, "not available"):
            self.searcher.get_references("a")

    def test_no_citations(self):
        self.get.return_value = response(payload={"offset": 0, "data": []})
        self.assertEqual(self.searcher.get_citations("a"), ([], None, False))


class TestTools(MockedHttp):
    def test_citations_tool(self):
        self.get.return_value = link_page(0, 1, 1)
        result = asyncio.run(server.get_semantic_citations("a", max_results=1))
        self.assertEqual(result["next_offset"], 1)
        self.assertEqual(result["results"][0]["contexts"], ["context 0"])
        self.assertTrue(result["results"][0]["is_influential"])
        self.assertNotIn("note", result)

    def test_references_tool(self):
        self.get.return_value = link_page(0, 1, key="citedPaper")
        result = asyncio.run(server.get_semantic_references("a"))
        self.assertEqual(result["results"][0]["id"], "p0")

    def test_paper_tool(self):
        self.get.side_effect = [response(payload=paper(year=2024)), response(404)]
        self.assertEqual(asyncio.run(server.get_semantic_paper("a"))["year"], 2024)
        self.assertEqual(asyncio.run(server.get_semantic_paper("b")), {})

    def test_tools_are_registered(self):
        names = {tool.name for tool in asyncio.run(server.mcp.list_tools())}
        self.assertLessEqual(
            {"get_semantic_paper", "get_semantic_citations", "get_semantic_references"}, names
        )


if __name__ == "__main__":
    unittest.main()
