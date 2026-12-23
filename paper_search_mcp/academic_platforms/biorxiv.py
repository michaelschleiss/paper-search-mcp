from typing import List
import requests
import os
from datetime import datetime, timedelta
import logging
from ..errors import SourceError, parse_items, parse_json, request
from ..paper import Paper
from PyPDF2 import PdfReader

logger = logging.getLogger(__name__)

class PaperSource:
    """Abstract base class for paper sources"""
    def search(self, query: str, **kwargs) -> List[Paper]:
        raise NotImplementedError

    def download_pdf(self, paper_id: str, save_path: str) -> str:
        raise NotImplementedError

    def read_paper(self, paper_id: str, save_path: str) -> str:
        raise NotImplementedError

class BioRxivSearcher(PaperSource):
    """Searcher for bioRxiv papers"""
    BASE_URL = "https://api.biorxiv.org/details/biorxiv"

    def __init__(self):
        self.session = requests.Session()
        self.session.proxies = {'http': None, 'https': None}
        self.timeout = 30
        self.max_retries = 3

    def search(self, query: str, max_results: int = 10, days: int = 30,
               date_from: str = None, date_to: str = None) -> List[Paper]:
        """
        Search for papers on bioRxiv by category within a date range.

        Args:
            query: Category name to search for (e.g., "cell biology").
            max_results: Maximum number of papers to return.
            days: Number of days to look back for papers (used if date_from/date_to not specified).
            date_from: Start date in YYYY-MM-DD format (optional, overrides days).
            date_to: End date in YYYY-MM-DD format (optional, defaults to today).

        Returns:
            List of Paper objects matching the category within the specified date range.
        """
        # Use date_from/date_to if provided, otherwise fall back to days parameter
        if date_from or date_to:
            end_date = date_to if date_to else datetime.now().strftime('%Y-%m-%d')
            start_date = date_from if date_from else '1900-01-01'
        else:
            # Calculate date range: last N days
            end_date = datetime.now().strftime('%Y-%m-%d')
            start_date = (datetime.now() - timedelta(days=days)).strftime('%Y-%m-%d')
        
        # Format category: lowercase and replace spaces with underscores
        category = query.lower().replace(' ', '_')
        
        papers = []
        cursor = 0
        while len(papers) < max_results:
            url = f"{self.BASE_URL}/{start_date}/{end_date}/{cursor}"
            if category:
                url += f"?category={category}"
            try:
                collection = self._fetch_collection(url)
                papers.extend(parse_items('bioRxiv', collection, self._parse_item))
            except SourceError as e:
                if not papers:
                    raise
                logger.warning(f"Returning partial results: {e}")
                break
            if len(collection) < 100:
                break  # No more results
            cursor += 100

        return papers[:max_results]

    def _fetch_collection(self, url: str) -> list:
        """Fetch one page of the API, retrying connection and server errors."""
        for attempt in range(1, self.max_retries + 1):
            try:
                response = request('bioRxiv', self.session.get, url, timeout=self.timeout)
                break
            except SourceError as e:
                client_error = e.status is not None and e.status < 500
                if client_error or attempt == self.max_retries:
                    raise
                logger.warning(f"Attempt {attempt} failed, retrying...")
        data = parse_json('bioRxiv', response)
        if 'collection' in data:
            return data['collection']
        status = ' '.join(str(m.get('status', '')) for m in data.get('messages', []))
        if 'no posts found' in status.lower():
            return []
        raise SourceError('bioRxiv', f"unexpected response: {status or 'no collection field'}")

    def _parse_item(self, item: dict) -> Paper:
        date = datetime.strptime(item['date'], '%Y-%m-%d')
        return Paper(
            paper_id=item['doi'],
            title=item['title'],
            authors=item['authors'].split('; '),
            abstract=item['abstract'],
            url=f"https://www.biorxiv.org/content/{item['doi']}v{item.get('version', '1')}",
            pdf_url=f"https://www.biorxiv.org/content/{item['doi']}v{item.get('version', '1')}.full.pdf",
            published_date=date,
            updated_date=date,
            source="biorxiv",
            categories=[item['category']],
            keywords=[],
            doi=item['doi']
        )

    def download_pdf(self, paper_id: str, save_path: str) -> str:
        """
        Download a PDF for a given paper ID from bioRxiv.

        Args:
            paper_id: The DOI of the paper.
            save_path: Directory to save the PDF.

        Returns:
            Path to the downloaded PDF file.
        """
        if not paper_id:
            raise ValueError("Invalid paper_id: paper_id is empty")

        pdf_url = f"https://www.biorxiv.org/content/{paper_id}v1.full.pdf"
        # Add User-Agent to avoid potential 403 errors
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/91.0.4472.124 Safari/537.36'
        }
        for attempt in range(1, self.max_retries + 1):
            try:
                response = request(
                    'bioRxiv', self.session.get, pdf_url,
                    timeout=self.timeout, headers=headers
                )
                break
            except SourceError as e:
                client_error = e.status is not None and e.status < 500
                if client_error or attempt == self.max_retries:
                    raise
                logger.warning(f"Attempt {attempt} failed, retrying...")
        os.makedirs(save_path, exist_ok=True)
        output_file = f"{save_path}/{paper_id.replace('/', '_')}.pdf"
        with open(output_file, 'wb') as f:
            f.write(response.content)
        return output_file
    
    def read_paper(self, paper_id: str, save_path: str = "./downloads") -> str:
        """
        Read a paper and convert it to text format.

        Args:
            paper_id: bioRxiv DOI
            save_path: Directory where the PDF is/will be saved

        Returns:
            str: The extracted text content of the paper
        """
        from ..pdf_utils import extract_text_from_pdf

        pdf_path = f"{save_path}/{paper_id.replace('/', '_')}.pdf"
        if not os.path.exists(pdf_path):
            pdf_path = self.download_pdf(paper_id, save_path)

        return extract_text_from_pdf(pdf_path)