import unittest
import os
import requests
from paper_search_mcp.academic_platforms.google_scholar import GoogleScholarSearcher
from paper_search_mcp.errors import SourceError

def check_scholar_accessible():
    """Return True only if the Scholar home page responds.

    This checks reachability, not whether searches succeed: Google challenges
    searches on IP reputation even when the home page loads, so test_search
    handles that block separately.
    """
    try:
        response = requests.get("https://scholar.google.com", timeout=5)
        return response.status_code == 200
    except requests.RequestException:
        return False

class TestGoogleScholarSearcher(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.scholar_accessible = check_scholar_accessible()
        if not cls.scholar_accessible:
            print("\nWarning: Google Scholar is not accessible, some tests will be skipped")

    def setUp(self):
        # Exercise the plain-HTTP path here; the stealth browser engine is not
        # launched during tests (it would open a real Chrome window).
        os.environ["GOOGLE_SCHOLAR_BROWSER"] = "never"
        self.searcher = GoogleScholarSearcher()

    def tearDown(self):
        os.environ.pop("GOOGLE_SCHOLAR_BROWSER", None)

    def test_search(self):
        if not self.scholar_accessible:
            self.skipTest("Google Scholar is not accessible")

        try:
            papers = self.searcher.search("machine learning", max_results=5)
        except SourceError as e:
            # A JavaScript/CAPTCHA challenge is an environmental IP-level block,
            # not a code defect. Skip rather than fail; set GOOGLE_SCHOLAR_PROXY
            # to run this test from a flagged network.
            self.skipTest(f"Google Scholar blocked this network: {e}")
        print(f"\nFound {len(papers)} papers for query 'machine learning':")
        for i, paper in enumerate(papers, 1):
            print(f"\n{i}. {paper.title}")
            print(f"   Authors: {', '.join(paper.authors)}")
            print(f"   Citations: {paper.citations}")
        self.assertTrue(len(papers) > 0)
        self.assertTrue(papers[0].title)

    def test_parse_paper_title_spacing(self):
        """Parsing keeps word spacing around Scholar's <b>-highlighted terms."""
        from bs4 import BeautifulSoup
        html = (
            '<div class="gs_ri">'
            '<h3 class="gs_rt"><span class="gs_ctg2">[PDF]</span>'
            '<a href="https://arxiv.org/abs/1">'
            '<b>Transformer</b> in <b>Transformer</b></a></h3>'
            '<div class="gs_a">A Smith, B Jones - NeurIPS, 2021 - arxiv.org</div>'
            '<div class="gs_rs">We present an architecture...</div>'
            '<div class="gs_fl"><a href="/scholar?cites=123">Cited by 42</a></div>'
            '</div>'
        )
        item = BeautifulSoup(html, 'html.parser').find('div', class_='gs_ri')
        paper = self.searcher._parse_paper(item)
        self.assertEqual(paper.title, "Transformer in Transformer")
        self.assertEqual(paper.authors, ["A Smith", "B Jones"])
        self.assertEqual(paper.published_date.year, 2021)
        self.assertEqual(paper.citations, 42)
        self.assertEqual(paper.paper_id, "123")  # cluster id from the cites link

    def test_classify(self):
        """The page classifier tells results, empty, and blocked pages apart."""
        from bs4 import BeautifulSoup
        S = GoogleScholarSearcher
        results = BeautifulSoup('<div class="gs_ri">x</div>', 'html.parser')
        empty = BeautifulSoup('<div id="gs_res_ccl"></div>', 'html.parser')
        junk = BeautifulSoup('<div>verify</div>', 'html.parser')
        url = "https://scholar.google.com/scholar?q=x"
        self.assertEqual(S._classify(results, url), 'results')
        self.assertEqual(S._classify(empty, url), 'empty')
        self.assertEqual(S._classify(empty, "https://www.google.com/sorry/index"), 'blocked')
        self.assertEqual(S._classify(junk, url), 'blocked')

    @unittest.skipUnless(os.getenv("RUN_SCHOLAR_BROWSER") == "1",
                         "set RUN_SCHOLAR_BROWSER=1 to run the live browser test "
                         "(opens a real Chrome window; needs playwright + Chrome)")
    def test_search_via_browser(self):
        """Opt-in end-to-end test of the stealth browser engine."""
        os.environ["GOOGLE_SCHOLAR_BROWSER"] = "always"
        papers = GoogleScholarSearcher().search("machine learning", max_results=3)
        self.assertTrue(len(papers) > 0)
        self.assertTrue(papers[0].title)

    def test_download_pdf_not_supported(self):
        with self.assertRaises(NotImplementedError):
            self.searcher.download_pdf("some_id", "./downloads")

    def test_read_paper_not_supported(self):
        message = self.searcher.read_paper("some_id")
        self.assertIn("Google Scholar doesn't support direct paper reading", message)

if __name__ == '__main__':
    unittest.main()