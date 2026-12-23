"""Offline tests: a failed request must not look like an empty result."""

import asyncio
import logging
import os
import unittest
from unittest import mock

import requests

from paper_search_mcp import server
from paper_search_mcp.academic_platforms.arxiv import ArxivSearcher, build_query
from paper_search_mcp.academic_platforms.biorxiv import BioRxivSearcher
from paper_search_mcp.academic_platforms.crossref import CrossRefSearcher
from paper_search_mcp.academic_platforms.google_scholar import GoogleScholarSearcher
from paper_search_mcp.academic_platforms.iacr import IACRSearcher
from paper_search_mcp.academic_platforms.openalex import OpenAlexSearcher
from paper_search_mcp.academic_platforms.pubmed import PubMedSearcher
from paper_search_mcp.academic_platforms.semantic import SemanticSearcher
from paper_search_mcp.errors import SourceError

KEY = "secret-test-key"


def response(status=200, body="", headers=None, url="https://example.invalid/"):
    r = requests.Response()
    r.status_code = status
    r._content = body.encode()
    r.headers.update(headers or {})
    r.url = url
    return r


def http(*responses, **kwargs):
    """Patch all HTTP GETs, both requests.get and session.get."""
    if len(responses) == 1:
        kwargs["return_value"] = responses[0]
    elif responses:
        kwargs["side_effect"] = list(responses)
    fake = mock.Mock(**kwargs)
    patches = [
        mock.patch("requests.get", fake),
        mock.patch("requests.Session.get", fake),
        mock.patch("time.sleep"),
    ]

    class _Patched:
        def __enter__(self):
            for p in patches:
                p.start()
            return fake

        def __exit__(self, *exc):
            for p in reversed(patches):
                p.stop()

    return _Patched()


ATOM = '<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">{}</feed>'
SCHOLAR_URL = "https://scholar.google.com/scholar?q=x"

SEARCHES = {
    "arXiv": lambda: ArxivSearcher().search("x"),
    "PubMed": lambda: PubMedSearcher().search("x"),
    "bioRxiv": lambda: BioRxivSearcher().search("x"),
    "Google Scholar": lambda: GoogleScholarSearcher().search("x"),
    "IACR": lambda: IACRSearcher().search("x"),
    "Semantic Scholar": lambda: SemanticSearcher().search("x"),
    "CrossRef": lambda: CrossRefSearcher().search("x"),
    "OpenAlex": lambda: OpenAlexSearcher().search("x"),
}

# What each source really answers when nothing matches
EMPTY = {
    "arXiv": [response(body=ATOM.format(""))],
    "PubMed": [response(body="<eSearchResult><Count>0</Count><IdList/></eSearchResult>")],
    "bioRxiv": [response(body='{"messages":[{"status":"no posts found"}],"collection":[]}')],
    "Google Scholar": [response(body='<div id="gs_res_ccl"></div>', url=SCHOLAR_URL)],
    "IACR": [response(body="<main>No results</main>")],
    "Semantic Scholar": [response(body='{"total":0,"offset":0}')],
    "CrossRef": [response(body='{"message":{"items":[]}}')],
    "OpenAlex": [response(body='{"results":[]}')],
}


class TestSearchErrors(unittest.TestCase):
    def setUp(self):
        # These tests mock HTTP; keep Google Scholar on the HTTP path so a
        # mocked block does not launch the real stealth browser engine.
        self._prev_browser = os.environ.get("GOOGLE_SCHOLAR_BROWSER")
        os.environ["GOOGLE_SCHOLAR_BROWSER"] = "never"

    def tearDown(self):
        if self._prev_browser is None:
            os.environ.pop("GOOGLE_SCHOLAR_BROWSER", None)
        else:
            os.environ["GOOGLE_SCHOLAR_BROWSER"] = self._prev_browser

    def assert_fails(self, search, source, expected):
        with self.assertRaises(SourceError) as context:
            search()
        message = str(context.exception)
        self.assertTrue(message.startswith(source + ":"), message)
        self.assertIn(expected, message)

    def test_genuine_empty_result(self):
        for source, search in SEARCHES.items():
            with self.subTest(source), http(*EMPTY[source]):
                self.assertEqual(search(), [])

    def test_http_errors(self):
        for status, expected in ((429, "rate limited"), (403, "blocked"), (503, "HTTP 503")):
            for source, search in SEARCHES.items():
                with self.subTest(source, status=status), http(response(status)):
                    self.assert_fails(search, source, expected)

    def test_timeout_and_connection_error(self):
        for error, expected in (
            (requests.Timeout, "timed out"),
            (requests.ConnectionError, "request failed (ConnectionError)"),
        ):
            for source, search in SEARCHES.items():
                with self.subTest(source, error=error.__name__), http(side_effect=error("boom")):
                    self.assert_fails(search, source, expected)

    def test_unreadable_response(self):
        page = "<html><body>Please verify you are human</body></html>"
        for source, search in SEARCHES.items():
            with self.subTest(source), http(response(body=page, url=SCHOLAR_URL)):
                with self.assertRaises(SourceError):
                    search()

    def test_results_that_cannot_be_parsed(self):
        with http(response(body='{"message":{"items":[42]}}')):
            self.assert_fails(SEARCHES["CrossRef"], "CrossRef", "could not parse any")

    def test_google_verification_redirect(self):
        page = response(body="<title>Verifying...</title>", url="https://www.google.com/sgsync")
        with http(page):
            self.assert_fails(SEARCHES["Google Scholar"], "Google Scholar", "blocked")

    def test_arxiv_error_entry(self):
        entry = ("<entry><id>http://arxiv.org/api/errors#bad</id>"
                 "<title>Error</title><summary>incorrect id format</summary></entry>")
        with http(response(body=ATOM.format(entry))):
            self.assert_fails(SEARCHES["arXiv"], "arXiv", "incorrect id format")

    def test_other_lookups_raise(self):
        openalex = OpenAlexSearcher()
        calls = {
            "work by id": lambda: openalex.get_work_by_id("W1"),
            "work by doi": lambda: openalex.get_work_by_doi("10.1/x"),
            "references": lambda: openalex.get_references("W1"),
            "citations": lambda: openalex.get_citing_papers("W1"),
            "authors": lambda: openalex.search_authors("x"),
            "author papers": lambda: openalex.get_author_papers("A1"),
            "crossref doi": lambda: CrossRefSearcher().get_paper_by_doi("10.1/x"),
            "semantic details": lambda: SemanticSearcher().get_paper_details("x"),
            "iacr details": lambda: IACRSearcher().get_paper_details("2025/1"),
        }
        for name, call in calls.items():
            with self.subTest(name), http(response(500)):
                with self.assertRaises(SourceError):
                    call()

    def test_unknown_id_is_not_an_error(self):
        with http(response(404)):
            self.assertIsNone(OpenAlexSearcher().get_work_by_id("W1"))
            self.assertIsNone(CrossRefSearcher().get_paper_by_doi("10.1/x"))
            self.assertIsNone(SemanticSearcher().get_paper_details("x"))
            self.assertIsNone(IACRSearcher().get_paper_details("2025/1"))

    def test_failed_download_writes_no_file(self):
        with http(response(403)), mock.patch("builtins.open") as opened:
            with self.assertRaises(SourceError):
                ArxivSearcher().download_pdf("1234.5678", "/nonexistent")
        opened.assert_not_called()


class TestApiKeys(unittest.TestCase):
    def test_openalex_key_sent_and_never_reported(self):
        body = '{"message":"bad key %s"}' % KEY
        with mock.patch.dict(os.environ, {"OPENALEX_API_KEY": KEY}), http(response(403, body)) as get:
            with self.assertRaises(SourceError) as context:
                OpenAlexSearcher().search("x")
        self.assertEqual(get.call_args.kwargs["params"]["api_key"], KEY)
        self.assertNotIn(KEY, str(context.exception))

    def test_semantic_key_sent_and_never_reported(self):
        body = '{"message":"bad key %s"}' % KEY
        with mock.patch.dict(os.environ, {"SEMANTIC_SCHOLAR_API_KEY": KEY}), http(response(403, body)) as get:
            with self.assertRaises(SourceError) as context:
                SemanticSearcher().search("x")
        self.assertEqual(get.call_args.kwargs["headers"], {"x-api-key": KEY})
        self.assertNotIn(KEY, str(context.exception))

    def test_exception_text_with_key_is_dropped(self):
        error = requests.ConnectionError(f"/works?api_key={KEY}")
        with mock.patch.dict(os.environ, {"OPENALEX_API_KEY": KEY}), http(side_effect=error):
            with self.assertRaises(SourceError) as context:
                OpenAlexSearcher().search("x")
        self.assertNotIn(KEY, str(context.exception))
        self.assertIsNone(context.exception.__cause__)
        self.assertTrue(context.exception.__suppress_context__)

    def test_urllib3_debug_log_is_redacted(self):
        with self.assertLogs("urllib3.connectionpool", logging.DEBUG) as logs:
            logging.getLogger("urllib3.connectionpool").debug(
                '"GET %s HTTP/1.1" 200', f"/works?api_key={KEY}&per_page=1"
            )
        self.assertNotIn(KEY, logs.output[0])
        self.assertIn("per_page=1", logs.output[0])


class TestArxivQuery(unittest.TestCase):
    def test_words_are_all_required_and_stopwords_dropped(self):
        self.assertEqual(
            build_query("localization of the UAV"), "all:localization AND all:UAV"
        )

    def test_quoted_phrase_kept(self):
        self.assertEqual(
            build_query('"visual odometry" drone'), 'all:"visual odometry" AND all:drone'
        )

    def test_arxiv_syntax_passed_through(self):
        for query in ("ti:drone", "drone OR uav", "cat:cs.CV AND abs:aerial"):
            self.assertEqual(build_query(query), query)

    def test_date_filter_does_not_make_the_query_a_phrase(self):
        with http(response(body=ATOM.format(""))) as get:
            ArxivSearcher().search("aerial localization", date_from="2024-01-01")
        self.assertEqual(
            get.call_args.kwargs["params"]["search_query"],
            "(all:aerial AND all:localization) AND submittedDate:[202401010000 TO 209912312359]",
        )


class TestServerErrors(unittest.TestCase):
    def test_tool_call_reports_error(self):
        with http(response(429, headers={"Retry-After": "40"})):
            with self.assertRaises(Exception) as context:
                asyncio.run(server.mcp.call_tool("search_openalex", {"query": "x"}))
        self.assertIn("retry after 40s", str(context.exception))

    def test_download_tool_reports_error(self):
        with http(response(500)):
            with self.assertRaises(SourceError):
                asyncio.run(server.download_paper("1234.5678", "arxiv", "/nonexistent"))

    def test_doi_lookup_falls_back_to_crossref(self):
        item = '{"message":{"DOI":"10.1/x","title":["Found"]}}'
        with http(response(429), response(body=item)):
            paper = asyncio.run(server.get_paper_by_doi("10.1/x"))
        self.assertEqual(paper["title"], "Found")

    def test_doi_lookup_errors_are_not_not_found(self):
        for responses in ((response(429), response(404)),
                          (response(404), response(500)),
                          (response(429), response(500))):
            with self.subTest([r.status_code for r in responses]), http(*responses):
                with self.assertRaises(SourceError):
                    asyncio.run(server.get_paper_by_doi("10.1/x"))

    def test_doi_not_found_anywhere(self):
        with http(response(404), response(404)):
            self.assertEqual(asyncio.run(server.get_paper_by_doi("10.1/x")), {})


if __name__ == "__main__":
    unittest.main()
