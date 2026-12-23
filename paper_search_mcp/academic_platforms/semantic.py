from typing import Dict, List, Optional, Tuple
from datetime import datetime
from urllib.parse import quote
import requests
import threading
import time
from ..errors import SourceError, parse_items, parse_json, request, require
from ..paper import Paper
import logging
from PyPDF2 import PdfReader
import os
import re

logger = logging.getLogger(__name__)


class PaperSource:
    """Abstract base class for paper sources"""

    def search(self, query: str, **kwargs) -> List[Paper]:
        raise NotImplementedError

    def download_pdf(self, paper_id: str, save_path: str) -> str:
        raise NotImplementedError

    def read_paper(self, paper_id: str, save_path: str) -> str:
        raise NotImplementedError


class SemanticSearcher(PaperSource):
    """Semantic Scholar paper search implementation"""

    SEMANTIC_BASE_URL = "https://api.semanticscholar.org/graph/v1"
    USER_AGENT = "paper-search-mcp/0.1"

    # An API key allows 1 request per second across all endpoints
    MIN_INTERVAL = 1.1
    # The API also answers 429 to correctly spaced requests, sometimes several
    # times in a row, so retry often and keep the waits short: 2, 4, then 8 seconds
    MAX_ATTEMPTS = 8
    MAX_RETRY_DELAY = 8
    RETRY_STATUSES = (429, 502, 503, 504)

    # Page sizes and result windows (offset + limit must stay below the window)
    SEARCH_PAGE = 100
    SEARCH_WINDOW = 1000
    LINK_PAGE = 1000
    LINK_WINDOW = 10000

    PAPER_FIELDS = (
        "title,abstract,year,venue,citationCount,influentialCitationCount,"
        "referenceCount,authors,url,publicationDate,externalIds,fieldsOfStudy,"
        "openAccessPdf"
    )

    # Shared by all instances: the rate limit applies to the key, not the object
    _throttle_lock = threading.Lock()
    _next_request_at = 0.0

    def __init__(self):
        self._setup_session()

    def _setup_session(self):
        """Initialize the API session"""
        self.session = requests.Session()
        self.session.headers.update(
            {"User-Agent": self.USER_AGENT, "Accept": "application/json"}
        )

    @classmethod
    def throttle(cls):
        """Wait until the next API request is allowed."""
        with cls._throttle_lock:
            wait = SemanticSearcher._next_request_at - time.monotonic()
            if wait > 0:
                time.sleep(wait)
            SemanticSearcher._next_request_at = time.monotonic() + cls.MIN_INTERVAL

    def _parse_date(self, date_str: Optional[str]) -> Optional[datetime]:
        """Parse date from Semantic Scholar format (e.g., '2025-06-02')"""
        if not date_str:
            return None
        try:
            return datetime.strptime(date_str.strip(), "%Y-%m-%d")
        except ValueError:
            logger.warning(f"Could not parse date: {date_str}")
            return None

    def _extract_url_from_disclaimer(self, disclaimer: str) -> str:
        """Extract URL from disclaimer text"""
        # 匹配常见的 URL 模式
        url_patterns = [
            r'https?://[^\s,)]+',  # 基本的 HTTP/HTTPS URL
            r'https?://arxiv\.org/abs/[^\s,)]+',  # arXiv 链接
            r'https?://[^\s,)]*\.pdf',  # PDF 文件链接
        ]
        
        all_urls = []
        for pattern in url_patterns:
            matches = re.findall(pattern, disclaimer)
            all_urls.extend(matches)
        
        if not all_urls:
            return ""
        
        doi_urls = [url for url in all_urls if 'doi.org' in url]
        if doi_urls:
            return doi_urls[0]
        
        non_unpaywall_urls = [url for url in all_urls if 'unpaywall.org' not in url]
        if non_unpaywall_urls:
            url = non_unpaywall_urls[0]
            if 'arxiv.org/abs/' in url:
                pdf_url = url.replace('/abs/', '/pdf/')
                return pdf_url
            return url
        
        if all_urls:
            url = all_urls[0]
            if 'arxiv.org/abs/' in url:
                pdf_url = url.replace('/abs/', '/pdf/')
                return pdf_url
            return url
        
        return ""

    def _parse_paper(self, item) -> Optional[Paper]:
        """Parse a single paper object from the Semantic Scholar API.

        Any field may be missing or null, in particular publicationDate, and
        cited papers that Semantic Scholar could not resolve have no paperId.
        """
        try:
            authors = [author['name'] for author in item.get('authors') or []]

            # Parse the publication date
            published_date = self._parse_date(item.get('publicationDate'))

            # Safely get PDF URL - 支持从 disclaimer 中提取
            pdf_url = ""
            if item.get('openAccessPdf'):
                open_access_pdf = item['openAccessPdf']
                # 首先尝试直接获取 URL
                if open_access_pdf.get('url'):
                    pdf_url = open_access_pdf['url']
                # 如果 URL 为空但有 disclaimer，尝试从 disclaimer 中提取
                elif open_access_pdf.get('disclaimer'):
                    pdf_url = self._extract_url_from_disclaimer(open_access_pdf['disclaimer'])

            external_ids = item.get('externalIds') or {}
            extra = {
                'year': item.get('year'),
                'venue': item.get('venue'),
                'arxiv_id': external_ids.get('ArXiv'),
                'reference_count': item.get('referenceCount'),
                'influential_citations': item.get('influentialCitationCount'),
            }

            return Paper(
                paper_id=item.get('paperId') or "",
                title=item['title'] or "",
                authors=authors,
                abstract=item.get('abstract') or "",
                url=item.get('url') or "",
                pdf_url=pdf_url,
                published_date=published_date,
                source="semantic",
                categories=item.get('fieldsOfStudy') or [],
                doi=external_ids.get('DOI') or "",
                citations=item.get('citationCount') or 0,
                extra={k: v for k, v in extra.items() if v not in (None, "")},
            )

        except Exception as e:
            logger.warning(f"Failed to parse Semantic paper: {e}")
            return None
        
    @staticmethod
    def get_api_key() -> Optional[str]:
        """
        Get the Semantic Scholar API key from environment variables.
        Returns None if no API key is set or if it's empty, enabling unauthenticated access.
        """
        api_key = os.getenv("SEMANTIC_SCHOLAR_API_KEY")
        if not api_key or api_key.strip() == "":
            logger.warning("No SEMANTIC_SCHOLAR_API_KEY set or it's empty. Using unauthenticated access with lower rate limits.")
            return None
        return api_key.strip()
    
    def request_api(self, path: str, params: dict):
        """
        Make a request to the Semantic Scholar API with optional API key.

        Requests are spaced to respect the rate limit. Rate limited requests and
        gateway errors are retried with exponential backoff.

        Raises:
            SourceError: If the request fails
        """
        api_key = self.get_api_key()
        headers = {"x-api-key": api_key} if api_key else {}
        hint = "" if api_key else "set SEMANTIC_SCHOLAR_API_KEY to use an API key"

        for attempt in range(self.MAX_ATTEMPTS):
            self.throttle()
            try:
                return request(
                    "Semantic Scholar", self.session.get,
                    f"{self.SEMANTIC_BASE_URL}/{path}",
                    params=params, headers=headers, hint=hint, timeout=60,
                )
            except SourceError as e:
                if e.status not in self.RETRY_STATUSES or attempt == self.MAX_ATTEMPTS - 1:
                    raise
                wait_time = min(2 ** (attempt + 1), self.MAX_RETRY_DELAY)
                logger.warning(f"HTTP {e.status}. Waiting {wait_time} seconds before retry {attempt + 1}/{self.MAX_ATTEMPTS - 1}")
                time.sleep(wait_time)

    def search(self, query: str, year: Optional[str] = None, max_results: int = 10,
               date_from: Optional[str] = None, date_to: Optional[str] = None) -> List[Paper]:
        """
        Search Semantic Scholar

        Args:
            query: Search query string
            year (Optional[str]): Filter by publication year. Supports several formats:
            - Single year: "2019"
            - Year range: "2016-2020"
            - Since year: "2010-"
            - Until year: "-2015"
            date_from: Start date in YYYY-MM-DD format (optional, overrides year)
            date_to: End date in YYYY-MM-DD format (optional, overrides year)
            max_results: Maximum number of results to return (the API's
                relevance search stops at 999)

        Returns:
            List[Paper]: List of paper objects

        Raises:
            SourceError: If Semantic Scholar could not be queried
        """
        if not query.strip():
            return []

        # Construct search parameters
        params = {"query": query, "fields": self.PAPER_FIELDS}
        # Date filtering: date_from/date_to take precedence over year
        if date_from or date_to:
            start = date_from if date_from else ""
            end = date_to if date_to else ""
            params["publicationDateOrYear"] = f"{start}:{end}"
        elif year:
            params["year"] = year

        wanted = min(max_results, self.SEARCH_WINDOW - 1)
        papers: List[Paper] = []
        offset = 0
        while offset is not None and offset < wanted:
            page = {**params, "offset": offset, "limit": min(self.SEARCH_PAGE, wanted - offset)}
            data = parse_json("Semantic Scholar", self.request_api("paper/search", page))
            # The API omits "data" when nothing matches
            if data.get("total") == 0:
                break
            results = require("Semantic Scholar", data, "data")
            papers += parse_items("Semantic Scholar", results, self._parse_paper)
            offset = data.get("next")
        return papers[:max_results]

    def get_citations(self, paper_id: str, max_results: int = 100, offset: int = 0,
                      year: Optional[str] = None) -> Tuple[List[Paper], Optional[int], bool]:
        """
        Get papers that cite a paper.

        Args:
            paper_id: Paper identifier (see get_paper_details)
            max_results: Maximum number of citing papers to return
            offset: Number of results to skip
            year: Filter the citing papers by publication date or year
                (e.g. "2024", "2024:", "2023-06-01:2024-06-30")

        Returns:
            (papers, next_offset, capped). Each paper's ``extra`` holds
            ``contexts``, ``intents`` and ``is_influential``. next_offset is
            None when there is nothing more to fetch; capped is True when more
            results exist than the API lets a caller page through.

        Raises:
            SourceError: If Semantic Scholar could not be queried
        """
        params = {"publicationDateOrYear": year} if year else {}
        return self._get_links(paper_id, "citations", "citingPaper", params, max_results, offset)

    def get_references(self, paper_id: str, max_results: int = 100,
                       offset: int = 0) -> Tuple[List[Paper], Optional[int], bool]:
        """
        Get papers that a paper cites. Arguments and result as get_citations.

        Raises:
            SourceError: If Semantic Scholar could not be queried
        """
        return self._get_links(paper_id, "references", "citedPaper", {}, max_results, offset)

    def _get_links(self, paper_id: str, endpoint: str, paper_key: str, params: Dict,
                   max_results: int, offset: int) -> Tuple[List[Paper], Optional[int], bool]:
        """Page through the citations or references of a paper."""

        def parse(link):
            paper = self._parse_paper(link[paper_key])
            if paper:
                paper.extra.update(
                    contexts=link.get("contexts") or [],
                    intents=link.get("intents") or [],
                    is_influential=bool(link.get("isInfluential")),
                )
            return paper

        fields = f"contexts,intents,isInfluential,{self.PAPER_FIELDS}"
        path = f"paper/{self._quote_id(paper_id)}/{endpoint}"
        papers: List[Paper] = []
        seen = 0
        while offset is not None and seen < max_results:
            limit = min(self.LINK_PAGE, max_results - seen, self.LINK_WINDOW - 1 - offset)
            if limit <= 0:
                return papers, None, True
            page = {**params, "fields": fields, "offset": offset, "limit": limit}
            data = parse_json("Semantic Scholar", self.request_api(path, page))
            links = require("Semantic Scholar", data, "data")
            if links is None:
                # Some publishers do not let Semantic Scholar share these lists
                raise SourceError("Semantic Scholar", f"{endpoint} of this paper are not available")
            papers += parse_items("Semantic Scholar", links, parse)
            seen += len(links)
            offset = data.get("next")
        return papers, offset, False

    @staticmethod
    def _quote_id(paper_id: str) -> str:
        """Escape a paper ID for the URL path (DOIs may contain '#' or '?')."""
        return quote(paper_id, safe=":/")

    def download_pdf(self, paper_id: str, save_path: str) -> str:
        """
        Download PDF from Semantic Scholar

        Args:
            paper_id (str): Paper identifier in one of the following formats:
            - Semantic Scholar ID (e.g., "649def34f8be52c8b66281af98ae884c09aef38b")
            - DOI:<doi> (e.g., "DOI:10.18653/v1/N18-3011")
            - ARXIV:<id> (e.g., "ARXIV:2106.15928")
            - MAG:<id> (e.g., "MAG:112218234")
            - ACL:<id> (e.g., "ACL:W12-3903")
            - PMID:<id> (e.g., "PMID:19872477")
            - PMCID:<id> (e.g., "PMCID:2323736")
            - URL:<url> (e.g., "URL:https://arxiv.org/abs/2106.15928v1")
            save_path: Path to save the PDF
            
        Returns:
            str: Path to downloaded file or error message
        """
        try:
            paper = self.get_paper_details(paper_id)
            if not paper or not paper.pdf_url:
                return f"Error: Could not find PDF URL for paper {paper_id}"
            pdf_response = request("Semantic Scholar PDF host", requests.get, paper.pdf_url)
            
            # Create download directory if it doesn't exist
            os.makedirs(save_path, exist_ok=True)
            
            filename = f"semantic_{paper_id.replace('/', '_')}.pdf"
            pdf_path = os.path.join(save_path, filename)
            
            with open(pdf_path, "wb") as f:
                f.write(pdf_response.content)
            return pdf_path
        except SourceError:
            raise
        except Exception as e:
            logger.error(f"PDF download error: {e}")
            return f"Error downloading PDF: {e}"

    def read_paper(self, paper_id: str, save_path: str = "./downloads") -> str:
        """
        Download and extract text from Semantic Scholar paper PDF

        Args:
            paper_id (str): Paper identifier in one of the following formats:
            - Semantic Scholar ID (e.g., "649def34f8be52c8b66281af98ae884c09aef38b")
            - DOI:<doi> (e.g., "DOI:10.18653/v1/N18-3011")
            - ARXIV:<id> (e.g., "ARXIV:2106.15928")
            - MAG:<id> (e.g., "MAG:112218234")
            - ACL:<id> (e.g., "ACL:W12-3903")
            - PMID:<id> (e.g., "PMID:19872477")
            - PMCID:<id> (e.g., "PMCID:2323736")
            - URL:<url> (e.g., "URL:https://arxiv.org/abs/2106.15928v1")
            save_path: Directory to save downloaded PDF

        Returns:
            str: Extracted text from the PDF or error message
        """
        from ..pdf_utils import extract_text_from_pdf

        try:
            # First get paper details to get the PDF URL
            paper = self.get_paper_details(paper_id)
            if not paper or not paper.pdf_url:
                return f"Error: Could not find PDF URL for paper {paper_id}"

            # Download the PDF
            pdf_response = request("Semantic Scholar PDF host", requests.get, paper.pdf_url)

            # Create download directory if it doesn't exist
            os.makedirs(save_path, exist_ok=True)

            # Save the PDF
            filename = f"semantic_{paper_id.replace('/', '_')}.pdf"
            pdf_path = os.path.join(save_path, filename)

            with open(pdf_path, "wb") as f:
                f.write(pdf_response.content)

            # Extract text using pdftotext (with PyPDF2 fallback)
            text = extract_text_from_pdf(pdf_path)

            if not text.strip():
                return (
                    f"PDF downloaded to {pdf_path}, but unable to extract readable text"
                )

            # Add paper metadata at the beginning
            metadata = f"Title: {paper.title}\n"
            metadata += f"Authors: {', '.join(paper.authors)}\n"
            metadata += f"Published Date: {paper.published_date}\n"
            metadata += f"URL: {paper.url}\n"
            metadata += f"PDF downloaded to: {pdf_path}\n"
            metadata += "=" * 80 + "\n\n"

            return metadata + text.strip()

        except SourceError:
            raise
        except Exception as e:
            logger.error(f"Read paper error: {e}")
            return f"Error reading paper: {e}"

    def get_paper_details(self, paper_id: str) -> Optional[Paper]:
        """
        Fetch detailed information for a specific Semantic Scholar paper

        Args:
            paper_id (str): Paper identifier in one of the following formats:
            - Semantic Scholar ID (e.g., "649def34f8be52c8b66281af98ae884c09aef38b")
            - DOI:<doi> (e.g., "DOI:10.18653/v1/N18-3011")
            - ARXIV:<id> (e.g., "ARXIV:2106.15928")
            - MAG:<id> (e.g., "MAG:112218234")
            - ACL:<id> (e.g., "ACL:W12-3903")
            - PMID:<id> (e.g., "PMID:19872477")
            - PMCID:<id> (e.g., "PMCID:2323736")
            - URL:<url> (e.g., "URL:https://arxiv.org/abs/2106.15928v1")

        Returns:
            Paper: Detailed paper object with full metadata, or None if unknown

        Raises:
            SourceError: If Semantic Scholar could not be queried
        """
        params = {"fields": self.PAPER_FIELDS}

        try:
            response = self.request_api(f"paper/{self._quote_id(paper_id)}", params)
        except SourceError as e:
            if e.status == 404:
                return None
            raise
        data = parse_json("Semantic Scholar", response)
        return parse_items("Semantic Scholar", [data], self._parse_paper)[0]


if __name__ == "__main__":
    # Test Semantic searcher
    searcher = SemanticSearcher()

    print("Testing Semantic search functionality...")
    query = "secret sharing"
    max_results = 2

    print("\n" + "=" * 60)
    print("1. Testing search with detailed information")
    print("=" * 60)
    try:
        papers = searcher.search(query, year=None, max_results=max_results)
        print(f"\nFound {len(papers)} papers for query '{query}' (with details):")
        for i, paper in enumerate(papers, 1):
            print(f"\n{i}. {paper.title}")
            print(f"   Paper ID: {paper.paper_id}")
            print(f"   Authors: {', '.join(paper.authors)}")
            print(f"   Categories: {', '.join(paper.categories)}")
            print(f"   URL: {paper.url}")
            if paper.pdf_url:
                print(f"   PDF: {paper.pdf_url}")
            if paper.published_date:
                print(f"   Published Date: {paper.published_date}")
            if paper.abstract:
                print(f"   Abstract: {paper.abstract[:200]}...")
    except Exception as e:
        print(f"Error during detailed search: {e}")

    print("\n" + "=" * 60)
    print("2. Testing manual paper details fetching")
    print("=" * 60)
    test_paper_id = "5bbfdf2e62f0508c65ba6de9c72fe2066fd98138"
    try:
        paper_details = searcher.get_paper_details(test_paper_id)
        if paper_details:
            print(f"\nManual fetch for paper {test_paper_id}:")
            print(f"Title: {paper_details.title}")
            print(f"Authors: {', '.join(paper_details.authors)}")
            print(f"Categories: {', '.join(paper_details.categories)}")
            print(f"URL: {paper_details.url}")
            if paper_details.pdf_url:
                print(f"PDF: {paper_details.pdf_url}")
            if paper_details.published_date:
                print(f"Published Date: {paper_details.published_date}")
            print(f"DOI: {paper_details.doi}")
            print(f"Citations: {paper_details.citations}")
            print(f"Abstract: {paper_details.abstract[:200]}...")
        else:
            print(f"Could not fetch details for paper {test_paper_id}")
    except Exception as e:
        print(f"Error fetching paper details: {e}")
    