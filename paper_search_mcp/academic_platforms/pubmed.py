# paper_search_mcp/sources/pubmed.py
from typing import List
import requests
from xml.etree import ElementTree as ET
from datetime import datetime
from ..errors import SourceError, parse_items, request
from ..paper import Paper
import os

class PaperSource:
    """Abstract base class for paper sources"""
    def search(self, query: str, **kwargs) -> List[Paper]:
        raise NotImplementedError

    def download_pdf(self, paper_id: str, save_path: str) -> str:
        raise NotImplementedError

    def read_paper(self, paper_id: str, save_path: str) -> str:
        raise NotImplementedError

class PubMedSearcher(PaperSource):
    """Searcher for PubMed papers"""
    SEARCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/esearch.fcgi"
    FETCH_URL = "https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi"

    def search(self, query: str, max_results: int = 10,
               date_from: str = None, date_to: str = None) -> List[Paper]:
        """Search PubMed papers.

        Args:
            query: Search query string
            max_results: Maximum number of results
            date_from: Start date in YYYY-MM-DD format (optional)
            date_to: End date in YYYY-MM-DD format (optional)
        """
        search_params = {
            'db': 'pubmed',
            'term': query,
            'retmax': max_results,
            'retmode': 'xml'
        }

        # Add date filtering if specified
        # PubMed uses YYYY/MM/DD format
        if date_from or date_to:
            search_params['datetype'] = 'pdat'  # publication date
            if date_from:
                search_params['mindate'] = date_from.replace('-', '/')
            if date_to:
                search_params['maxdate'] = date_to.replace('-', '/')
        search_root = self._get_xml(self.SEARCH_URL, search_params, 'eSearchResult')
        ids = [id.text for id in search_root.findall('.//IdList/Id')]
        if not ids:
            return []

        fetch_params = {
            'db': 'pubmed',
            'id': ','.join(ids),
            'retmode': 'xml'
        }
        fetch_root = self._get_xml(self.FETCH_URL, fetch_params, 'PubmedArticleSet')
        if not len(fetch_root):
            raise SourceError('PubMed', f'no records returned for {len(ids)} matching IDs')
        return parse_items('PubMed', fetch_root.findall('.//PubmedArticle'), self._parse_article)

    def _get_xml(self, url: str, params: dict, root_tag: str) -> ET.Element:
        """Fetch an E-utilities response and check that it is not an error."""
        response = request('PubMed', requests.get, url, params=params)
        try:
            root = ET.fromstring(response.content)
        except ET.ParseError:
            raise SourceError('PubMed', 'could not parse response (invalid XML)') from None
        error = root.find('.//ERROR')
        if error is not None:
            raise SourceError('PubMed', error.text or 'query error')
        if root.tag != root_tag:
            raise SourceError('PubMed', f'unexpected response (<{root.tag}>)')
        return root

    def _parse_article(self, article: ET.Element) -> Paper:
        pmid = article.find('.//PMID').text
        title = article.find('.//ArticleTitle').text
        authors = [f"{author.find('LastName').text} {author.find('Initials').text}" 
                   for author in article.findall('.//Author')]
        abstract = article.find('.//AbstractText').text if article.find('.//AbstractText') is not None else ''
        pub_date = article.find('.//PubDate/Year').text
        published = datetime.strptime(pub_date, '%Y')
        doi = article.find('.//ELocationID[@EIdType="doi"]').text if article.find('.//ELocationID[@EIdType="doi"]') is not None else ''
        return Paper(
            paper_id=pmid,
            title=title,
            authors=authors,
            abstract=abstract,
            url=f"https://pubmed.ncbi.nlm.nih.gov/{pmid}/",
            pdf_url='',  # PubMed 无直接 PDF
            published_date=published,
            updated_date=published,
            source='pubmed',
            categories=[],
            keywords=[],
            doi=doi
        )

    def download_pdf(self, paper_id: str, save_path: str) -> str:
        """Attempt to download a paper's PDF from PubMed.

        Args:
            paper_id: PubMed ID (PMID)
            save_path: Directory to save the PDF

        Returns:
            str: Error message indicating PDF download is not supported
        
        Raises:
            NotImplementedError: Always raises this error as PubMed doesn't provide direct PDF access
        """
        message = ("PubMed does not provide direct PDF downloads. "
                  "Please use the paper's DOI or URL to access the publisher's website.")
        raise NotImplementedError(message)

    def read_paper(self, paper_id: str, save_path: str = "./downloads") -> str:
        """Attempt to read and extract text from a PubMed paper.

        Args:
            paper_id: PubMed ID (PMID)
            save_path: Directory for potential PDF storage (unused)

        Returns:
            str: Error message indicating PDF reading is not supported
        """
        message = ("PubMed papers cannot be read directly through this tool. "
                  "Only metadata and abstracts are available through PubMed's API. "
                  "Please use the paper's DOI or URL to access the full text on the publisher's website.")
        return message

if __name__ == "__main__":
    # 测试 PubMedSearcher 的功能
    searcher = PubMedSearcher()
    
    # 测试搜索功能
    print("Testing search functionality...")
    query = "machine learning"
    max_results = 5
    try:
        papers = searcher.search(query, max_results=max_results)
        print(f"Found {len(papers)} papers for query '{query}':")
        for i, paper in enumerate(papers, 1):
            print(f"{i}. {paper.title}")
            print(f"   Authors: {', '.join(paper.authors)}")
            print(f"   DOI: {paper.doi}")
            print(f"   URL: {paper.url}\n")
    except Exception as e:
        print(f"Error during search: {e}")
    
    # 测试 PDF 下载功能（会返回不支持的提示）
    if papers:
        print("\nTesting PDF download functionality...")
        paper_id = papers[0].paper_id
        try:
            pdf_path = searcher.download_pdf(paper_id, "./downloads")
        except NotImplementedError as e:
            print(f"Expected error: {e}")
    
    # 测试论文阅读功能（会返回不支持的提示）
    if papers:
        print("\nTesting paper reading functionality...")
        paper_id = papers[0].paper_id
        try:
            message = searcher.read_paper(paper_id)
            print(f"Response: {message}")
        except Exception as e:
            print(f"Error during paper reading: {e}")