from typing import List, Optional
from datetime import datetime
import os
import requests
from bs4 import BeautifulSoup
import time
import random
from urllib.parse import urlparse
from ..errors import SourceError, parse_items, request
from ..paper import Paper
from . import _scholar_browser
import logging

logger = logging.getLogger(__name__)


def _supported_encodings() -> str:
    """Advertise only content encodings we can actually decode.

    A browser-like ``Accept-Encoding`` is pointless if the client then fails to
    decode the body: ``requests`` decodes gzip/deflate always, brotli and zstd
    only when the matching package is installed. Advertising ``br`` without a
    brotli decoder yields unreadable bytes, so we probe first.
    """
    encodings = ["gzip", "deflate"]
    try:
        import brotli  # noqa: F401
        encodings.append("br")
    except ImportError:
        try:
            import brotlicffi  # noqa: F401
            encodings.append("br")
        except ImportError:
            pass
    try:
        import zstandard  # noqa: F401
        encodings.append("zstd")
    except ImportError:
        pass
    return ", ".join(encodings)

class PaperSource:
    """Abstract base class for paper sources"""
    def search(self, query: str, **kwargs) -> List[Paper]:
        raise NotImplementedError

    def download_pdf(self, paper_id: str, save_path: str) -> str:
        raise NotImplementedError

    def read_paper(self, paper_id: str, save_path: str) -> str:
        raise NotImplementedError
    

class GoogleScholarSearcher(PaperSource):
    """Custom implementation of Google Scholar paper search.

    Google Scholar has no public API and actively blocks automated clients. To
    look like an ordinary browser rather than a script, each session picks one
    consistent browser profile (a full, current User-Agent with matching
    client-hint headers), sends the header set a real browser sends on a
    top-level navigation, and warms up on the Scholar home page to collect the
    session and consent cookies before searching.

    None of this defeats Google's JavaScript challenge (the ``/sgsync`` "scife"
    interstitial) or the ``/sorry`` CAPTCHA, which are served on IP reputation,
    not on request shape: once an IP is flagged, every search is challenged no
    matter how valid the request looks. For a flagged network, route the session
    through a residential/rotating proxy by setting ``GOOGLE_SCHOLAR_PROXY``
    (or the standard ``HTTPS_PROXY``). When a request is challenged anyway, the
    searcher raises :class:`SourceError` rather than returning an empty result.
    """

    HOME_URL = "https://scholar.google.com/"
    SCHOLAR_URL = "https://scholar.google.com/scholar"

    # Each profile is a self-consistent browser identity: a full, current
    # User-Agent together with the client-hint headers that exact browser sends.
    # A Chrome User-Agent paired with absent or Safari client hints is itself a
    # bot signal, so Chromium profiles carry their Sec-CH-UA headers and the
    # Firefox/Safari profiles carry none.
    BROWSER_PROFILES = [
        {
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/131.0.0.0 Safari/537.36",
            "Sec-CH-UA": '"Google Chrome";v="131", "Chromium";v="131", '
                         '"Not_A Brand";v="24"',
            "Sec-CH-UA-Mobile": "?0",
            "Sec-CH-UA-Platform": '"Windows"',
        },
        {
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/131.0.0.0 Safari/537.36",
            "Sec-CH-UA": '"Google Chrome";v="131", "Chromium";v="131", '
                         '"Not_A Brand";v="24"',
            "Sec-CH-UA-Mobile": "?0",
            "Sec-CH-UA-Platform": '"macOS"',
        },
        {
            "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) "
                          "AppleWebKit/537.36 (KHTML, like Gecko) "
                          "Chrome/130.0.0.0 Safari/537.36",
            "Sec-CH-UA": '"Chromium";v="130", "Google Chrome";v="130", '
                         '"Not_A Brand";v="99"',
            "Sec-CH-UA-Mobile": "?0",
            "Sec-CH-UA-Platform": '"Linux"',
        },
        {
            # Firefox sends no User-Agent client hints.
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10.15; "
                          "rv:133.0) Gecko/20100101 Firefox/133.0",
        },
        {
            # Safari sends no User-Agent client hints.
            "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                          "AppleWebKit/605.1.15 (KHTML, like Gecko) "
                          "Version/17.6 Safari/605.1.15",
        },
    ]

    def __init__(self):
        self._warmed_up = False
        self._setup_session()

    def _setup_session(self):
        """Initialize a session with one consistent browser profile.

        Honors ``GOOGLE_SCHOLAR_PROXY`` (an ``http(s)://`` or ``socks5://`` URL)
        for routing around an IP-level block; ``requests`` also honors the
        standard ``HTTP_PROXY``/``HTTPS_PROXY`` environment variables.
        """
        self.session = requests.Session()

        profile = random.choice(self.BROWSER_PROFILES)
        headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                      "image/avif,image/webp,image/apng,*/*;q=0.8,"
                      "application/signed-exchange;v=b3;q=0.7",
            "Accept-Language": "en-US,en;q=0.9",
            "Accept-Encoding": _supported_encodings(),
            "Upgrade-Insecure-Requests": "1",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-Site": "none",
            "Sec-Fetch-User": "?1",
        }
        headers.update(profile)
        self.session.headers.update(headers)

        proxy = os.getenv("GOOGLE_SCHOLAR_PROXY", "").strip()
        if proxy:
            self.session.proxies.update({"http": proxy, "https": proxy})
            logger.info("Google Scholar: routing requests through a proxy")

    def _warmup(self):
        """Visit the Scholar home page once to collect session cookies.

        A browser arrives at a search with cookies already set from the home
        page (and with consent recorded). We pre-set a consent cookie so the EU
        consent wall does not intercept the home request, then make a best-effort
        GET; failures here are not fatal — the search itself reports any block.
        """
        if self._warmed_up:
            return
        self._warmed_up = True
        # Record consent so Google does not redirect to its consent interstitial.
        self.session.cookies.set("SOCS", "CAISNQgQEitib3Ff", domain=".google.com")
        self.session.cookies.set("CONSENT", "YES+", domain=".google.com")
        try:
            request(
                "Google Scholar", self.session.get, self.HOME_URL,
                headers={"Sec-Fetch-Site": "none"},
            )
        except SourceError as e:
            logger.debug("Google Scholar warmup failed (non-fatal): %s", e)

    def _extract_year(self, text: str) -> Optional[int]:
        """Extract year from publication info"""
        for word in text.split():
            if word.isdigit() and 1900 <= int(word) <= datetime.now().year:
                return int(word)
        return None

    def _extract_cluster_id(self, item) -> Optional[str]:
        """Extract Google Scholar cluster ID from result item"""
        import re
        # Look for cluster/cites ID in the links (gs_fl div contains "Cited by", "All versions", etc.)
        links_div = item.find('div', class_='gs_fl')
        if links_div:
            for a in links_div.find_all('a', href=True):
                href = a['href']
                # Match cluster=ID or cites=ID
                match = re.search(r'(?:cluster|cites)=(\d+)', href)
                if match:
                    return match.group(1)

        # Also check data-cid attribute on the result container
        if item.get('data-cid'):
            return item['data-cid']

        return None

    def _extract_citations(self, item) -> int:
        """Extract citation count from result item"""
        import re
        links_div = item.find('div', class_='gs_fl')
        if links_div:
            for a in links_div.find_all('a'):
                text = a.get_text()
                if 'Cited by' in text:
                    match = re.search(r'Cited by (\d+)', text)
                    if match:
                        return int(match.group(1))
        return 0

    def _parse_paper(self, item) -> Optional[Paper]:
        """Parse single paper entry from HTML"""
        try:
            # Extract main paper elements
            title_elem = item.find('h3', class_='gs_rt')
            info_elem = item.find('div', class_='gs_a')
            abstract_elem = item.find('div', class_='gs_rs')

            if not title_elem or not info_elem:
                return None

            # Process title and URL. Scholar wraps matched query terms in <b>,
            # so strip=True would drop the spaces between text nodes and fuse
            # words ("Transformer in Transformer" -> "Transformerintransformer").
            # Keep the node spacing, then collapse runs of whitespace.
            title = title_elem.get_text().replace('[PDF]', '').replace('[HTML]', '')
            title = ' '.join(title.split())
            link = title_elem.find('a', href=True)
            url = link['href'] if link else ''

            # Extract cluster ID (Google Scholar's unique paper identifier)
            cluster_id = self._extract_cluster_id(item)

            # Fallback to URL hash if no cluster ID found
            paper_id = cluster_id if cluster_id else f"gs_{abs(hash(url))}"

            # Note: DOI not available in GS search results (would require extra requests)

            # Process author info
            info_text = info_elem.get_text()
            authors = [a.strip() for a in info_text.split('-')[0].split(',')]
            year = self._extract_year(info_text)

            # Extract citation count
            citations = self._extract_citations(item)

            # Create paper object
            return Paper(
                paper_id=paper_id,
                title=title,
                authors=authors,
                abstract=abstract_elem.get_text() if abstract_elem else "",
                url=url,
                pdf_url="",
                published_date=datetime(year, 1, 1) if year else None,
                updated_date=None,
                source="google_scholar",
                categories=[],
                keywords=[],
                doi="",  # Not available in GS search results
                citations=citations
            )
        except Exception as e:
            logger.warning(f"Failed to parse paper: {e}")
            return None

    # Advice shown when Google serves a challenge that nothing here can clear.
    _BLOCK_HINT = (
        "Google gates searches behind a JavaScript/CAPTCHA challenge served on "
        "IP reputation. The bundled stealth browser engine clears it best from "
        "a residential connection with Google Chrome installed; from a "
        "datacenter IP, route through a residential proxy via GOOGLE_SCHOLAR_PROXY"
    )

    def _build_params(self, query: str, start: int,
                      date_from: Optional[str], date_to: Optional[str]) -> dict:
        """Build the Scholar query parameters for one result page."""
        params = {
            'q': query,
            'start': start,
            'hl': 'en',
            'as_sdt': '0,5',  # Include articles and citations
        }
        # Year filters (Scholar uses only the year from a YYYY-MM-DD date).
        if date_from:
            try:
                params['as_ylo'] = int(date_from.split('-')[0])
            except (ValueError, IndexError):
                logger.warning(f"Invalid date_from format: {date_from}")
        if date_to:
            try:
                params['as_yhi'] = int(date_to.split('-')[0])
            except (ValueError, IndexError):
                logger.warning(f"Invalid date_to format: {date_to}")
        return params

    @staticmethod
    def _classify(soup, final_url: str) -> str:
        """Classify a fetched page as 'results', 'empty', or 'blocked'.

        A challenge never reaches scholar.google.com/scholar: it lands on the
        "scife" interstitial (/sgsync) or the CAPTCHA (/sorry). A real result
        page, even an empty one, carries the gs_res_ccl results container.
        """
        if soup.find_all('div', class_='gs_ri'):
            return 'results'
        path = urlparse(final_url).path
        if path.startswith('/sorry') or 'sgsync' in final_url:
            return 'blocked'
        if (path != '/scholar'
                or soup.find(id='gs_captcha_ccl')
                or not soup.find(id='gs_res_ccl')):
            return 'blocked'
        return 'empty'

    def _fetch_results(self, params: dict) -> list:
        """Fetch one result page via plain HTTP and return its result elements.

        Raises SourceError if Google answers with a challenge rather than a
        real (possibly empty) result page.
        """
        # A browser reaches the search from the Scholar home page; mirror that.
        response = request(
            'Google Scholar', self.session.get, self.SCHOLAR_URL, params=params,
            headers={
                'Referer': self.HOME_URL,
                'Sec-Fetch-Site': 'same-origin',
            },
        )
        soup = BeautifulSoup(response.text, 'html.parser')
        kind = self._classify(soup, response.url)
        if kind == 'results':
            return soup.find_all('div', class_='gs_ri')
        if kind == 'empty':
            return []
        raise SourceError(
            'Google Scholar',
            f'blocked by a JavaScript/CAPTCHA challenge; {self._BLOCK_HINT}'
        )

    def search(self, query: str, max_results: int = 10, date_from: str = None, date_to: str = None) -> List[Paper]:
        """Search Google Scholar.

        Tries plain HTTP first. When Google answers with its JavaScript/CAPTCHA
        challenge, falls back to a stealth browser engine that runs the
        challenge and, if a CAPTCHA appears, opens a visible window for the user
        to solve it (the solved session is then reused). Set the environment
        variable GOOGLE_SCHOLAR_BROWSER to control this:

            auto    (default) HTTP first, browser only when blocked
            always  skip HTTP and always use the browser
            never   HTTP only; raise SourceError when blocked

        Args:
            query: Search query string.
            max_results: Maximum number of papers to return.
            date_from: Start date in YYYY-MM-DD format (only the year is used).
            date_to: End date in YYYY-MM-DD format (only the year is used).

        Raises:
            SourceError: If results could not be fetched by any enabled path.
        """
        mode = (os.getenv('GOOGLE_SCHOLAR_BROWSER', 'auto') or 'auto').strip().lower()

        if mode == 'always':
            return self._search_via_browser(query, max_results, date_from, date_to)

        try:
            return self._search_via_requests(query, max_results, date_from, date_to)
        except SourceError as e:
            if mode == 'never':
                raise
            if not _scholar_browser.is_available():
                raise SourceError(
                    'Google Scholar',
                    f'{e} (the browser engine is not installed)'
                ) from None
            logger.info(
                "Google Scholar: HTTP blocked, falling back to the browser engine"
            )
            return self._search_via_browser(query, max_results, date_from, date_to)

    def _search_via_requests(self, query: str, max_results: int,
                             date_from: Optional[str], date_to: Optional[str]) -> List[Paper]:
        """Paginate the search over plain HTTP.

        Raises SourceError if the first page is blocked; a failure on a later
        page returns the papers collected so far.
        """
        papers: List[Paper] = []
        start = 0
        results_per_page = min(10, max_results)

        # Arrive at the search with session/consent cookies, like a browser.
        self._warmup()

        while len(papers) < max_results:
            try:
                params = self._build_params(query, start, date_from, date_to)
                time.sleep(random.uniform(1.0, 3.0))  # random delay
                results = self._fetch_results(params)
                if not results:
                    break
                papers.extend(
                    parse_items('Google Scholar', results, self._parse_paper)
                )
                start += results_per_page
            except SourceError as e:
                if not papers:
                    raise
                logger.warning(f"Returning partial results: {e}")
                break

        return papers[:max_results]

    def _search_via_browser(self, query: str, max_results: int,
                            date_from: Optional[str], date_to: Optional[str]) -> List[Paper]:
        """Paginate the search by driving a stealth Chrome.

        The browser runs Google's JavaScript challenge and surfaces a CAPTCHA
        for the user when needed. Playwright's sync API cannot run inside an
        asyncio event loop (which the MCP server uses), so the browser work runs
        on a dedicated worker thread.
        """
        import concurrent.futures as cf
        import math

        n_pages = max(1, math.ceil(max_results / 10))
        page_params = [
            self._build_params(query, i * 10, date_from, date_to)
            for i in range(n_pages)
        ]
        captcha_timeout = float(os.getenv('GOOGLE_SCHOLAR_CAPTCHA_TIMEOUT', '180'))
        headless = os.getenv('GOOGLE_SCHOLAR_BROWSER_HEADLESS', '').strip().lower() \
            in ('1', 'true', 'yes')

        def run():
            return _scholar_browser.fetch_pages(
                self.SCHOLAR_URL, self.HOME_URL, page_params,
                headless=headless, captcha_timeout=captcha_timeout,
            )

        try:
            with cf.ThreadPoolExecutor(max_workers=1) as ex:
                html_pages = ex.submit(run).result()
        except _scholar_browser.BrowserUnavailable as e:
            raise SourceError('Google Scholar', str(e)) from None
        except TimeoutError as e:
            raise SourceError('Google Scholar', str(e)) from None

        papers: List[Paper] = []
        for html in html_pages:
            soup = BeautifulSoup(html, 'html.parser')
            kind = self._classify(soup, self.SCHOLAR_URL)
            if kind == 'blocked':
                if not papers:
                    raise SourceError(
                        'Google Scholar',
                        f'still blocked after the browser attempt; {self._BLOCK_HINT}'
                    )
                break
            page_results = soup.find_all('div', class_='gs_ri')
            if not page_results:
                break  # a genuine empty page ends pagination
            papers.extend(
                parse_items('Google Scholar', page_results, self._parse_paper)
            )
            if len(papers) >= max_results:
                break

        return papers[:max_results]

    def download_pdf(self, paper_id: str, save_path: str) -> str:
        """
        Google Scholar doesn't support direct PDF downloads
        
        Raises:
            NotImplementedError: Always raises this error
        """
        raise NotImplementedError(
            "Google Scholar doesn't provide direct PDF downloads. "
            "Please use the paper URL to access the publisher's website."
        )

    def read_paper(self, paper_id: str, save_path: str = "./downloads") -> str:
        """
        Google Scholar doesn't support direct paper reading
        
        Returns:
            str: Message indicating the feature is not supported
        """
        return (
            "Google Scholar doesn't support direct paper reading. "
            "Please use the paper URL to access the full text on the publisher's website."
        )

if __name__ == "__main__":
    # Test Google Scholar searcher
    searcher = GoogleScholarSearcher()
    
    print("Testing search functionality...")
    query = "machine learning"
    max_results = 5
    
    try:
        papers = searcher.search(query, max_results=max_results)
        print(f"\nFound {len(papers)} papers for query '{query}':")
        for i, paper in enumerate(papers, 1):
            print(f"\n{i}. {paper.title}")
            print(f"   Authors: {', '.join(paper.authors)}")
            print(f"   Citations: {paper.citations}")
            print(f"   URL: {paper.url}")
    except Exception as e:
        print(f"Error during search: {e}")