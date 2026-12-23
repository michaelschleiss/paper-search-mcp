# Paper Search MCP

A Model Context Protocol (MCP) server for searching and downloading academic papers from multiple sources, including arXiv, PubMed, bioRxiv, and Sci-Hub (optional). Designed for seamless integration with large language models like Claude Desktop.

![PyPI](https://img.shields.io/pypi/v/paper-search-mcp.svg) ![License](https://img.shields.io/badge/license-MIT-blue.svg) ![Python](https://img.shields.io/badge/python-3.10+-blue.svg)
[![smithery badge](https://smithery.ai/badge/@openags/paper-search-mcp)](https://smithery.ai/server/@openags/paper-search-mcp)

---

## Table of Contents

- [Overview](#overview)
- [Features](#features)
- [Installation](#installation)
  - [Quick Start](#quick-start)
    - [Install Package](#install-package)
    - [Configure Claude Desktop](#configure-claude-desktop)
  - [For Development](#for-development)
    - [Setup Environment](#setup-environment)
    - [Install Dependencies](#install-dependencies)
- [Contributing](#contributing)
- [Demo](#demo)
- [License](#license)
- [TODO](#todo)

---

## Overview

`paper-search-mcp` is a Python-based MCP server that enables users to search and download academic papers from various platforms. It provides tools for searching papers (e.g., `search_arxiv`) and downloading PDFs (e.g., `download_arxiv`), making it ideal for researchers and AI-driven workflows. Built with the MCP Python SDK, it integrates seamlessly with LLM clients like Claude Desktop.

---

## Features

- **Multi-Source Support**: Search and download papers from arXiv, PubMed, bioRxiv, Google Scholar, IACR ePrint Archive, Semantic Scholar, CrossRef, and OpenAlex.
- **Date Filtering**: All sources support `date_from` and `date_to` parameters (YYYY-MM-DD format) to filter papers by publication date.
- **Citation Counts**: OpenAlex, Semantic Scholar, CrossRef, and Google Scholar include citation counts in search results.
- **Citation Graph**: OpenAlex tools to explore references (papers a work cites) and citations (papers citing a work), sorted by impact.
- **Semantic Scholar**: `get_semantic_paper`, `get_semantic_citations` and `get_semantic_references`, with citation contexts, intents and the influential flag. Results are paged: pass `next_offset` back as `offset`. Requests are spaced to the API key's limit of 1 per second.
- **Open Access PDFs**: OpenAlex includes PDF URLs for open access papers.
- **Token-Optimized Output**: Configurable `abstract_limit` parameter to control abstract length (default: 200 chars, use -1 for full, 0 to omit).
- **Standardized Output**: Papers are returned in a consistent, compact dictionary format via the `Paper` class.
- **Asynchronous Tools**: Efficiently handles network requests using `httpx`.
- **MCP Integration**: Compatible with MCP clients for LLM context enhancement.
- **Extensible Design**: Easily add new academic platforms by extending the `academic_platforms` module.

### Search Parameters

All search tools support these common parameters:

| Parameter | Type | Default | Description |
|-----------|------|---------|-------------|
| `query` | str | required | Search query string |
| `max_results` | int | 10 | Maximum number of papers to return |
| `abstract_limit` | int | 200 | Max chars for abstract (0=omit, -1=full) |
| `date_from` | str | None | Start date in YYYY-MM-DD format |
| `date_to` | str | None | End date in YYYY-MM-DD format |

> **Note**: Google Scholar only supports year-level filtering (month/day are ignored).

### API Keys (optional)

Without keys, OpenAlex and Semantic Scholar are often rate limited. Set these environment variables for the server process to use your own keys:

| Variable | Source |
|----------|--------|
| `OPENALEX_API_KEY` | OpenAlex |
| `SEMANTIC_SCHOLAR_API_KEY` | Semantic Scholar |

### Google Scholar access

Google Scholar has no public API and gates searches behind a BotGuard
JavaScript challenge (`/sgsync`, the `sg_fe=scife` interstitial), escalating to
a CAPTCHA (`/sorry`) on IP reputation. Plain HTTP requests cannot pass it, so
the searcher works in two stages:

1. **HTTP first.** It sends a complete, current browser User-Agent with matching
   client-hint headers, warms up on the home page for session/consent cookies,
   and makes otherwise valid requests. This works from IPs Google trusts.
2. **Stealth browser fallback.** When Google challenges the request, it drives a
   real Chrome via Playwright with the automation fingerprints hidden
   (`navigator.webdriver`, the `AutomationControlled` flag, the
   `--enable-automation` switch), which clears the `scife` challenge on its own
   on a residential IP. If a CAPTCHA appears anyway, the window is **visible so
   you can solve it** — the search then continues, and the solved session is
   saved to a dedicated Chrome profile and reused by later searches.

The stealth browser engine (Playwright) installs automatically with this
package and drives your installed Google Chrome. If Chrome is not installed,
download a Chromium for Playwright to use:

```bash
playwright install chromium
```

Configuration (all optional):

| Variable | Effect |
|----------|--------|
| `GOOGLE_SCHOLAR_BROWSER` | `auto` (default: HTTP, browser only when blocked), `always` (skip HTTP), or `never` (HTTP only, error when blocked). |
| `GOOGLE_SCHOLAR_BROWSER_HEADLESS` | `1` to run the browser headless (Google often detects headless; a CAPTCHA then cannot be solved). |
| `GOOGLE_SCHOLAR_CAPTCHA_TIMEOUT` | Seconds to wait for you to solve a CAPTCHA (default `180`). |
| `GOOGLE_SCHOLAR_PROFILE_DIR` | Chrome profile directory for the persistent session (default `~/.cache/paper-search-mcp/scholar-chrome`). |
| `GOOGLE_SCHOLAR_PROXY` | `http(s)://` or `socks5://` proxy URL used only for Google Scholar (for a residential/rotating proxy). |

`requests` also honors the standard `HTTP_PROXY` / `HTTPS_PROXY` variables
(`socks5://` additionally needs `PySocks`). The browser is headed by default and
needs a desktop session; on a headless server, use `GOOGLE_SCHOLAR_PROXY` with a
residential proxy instead. The other sources — OpenAlex, Semantic Scholar,
CrossRef, arXiv, PubMed — are not IP-gated this way and need neither.

### Errors

A source that cannot be queried (HTTP error, rate limit, timeout, unreadable response, blocking) returns a tool error. An empty list means the search ran and matched nothing.

---

## Installation

`paper-search-mcp` can be installed using `uv` or `pip`. Below are two approaches: a quick start for immediate use and a detailed setup for development.

### Installing via Smithery

To install paper-search-mcp for Claude Desktop automatically via [Smithery](https://smithery.ai/server/@openags/paper-search-mcp):

```bash
npx -y @smithery/cli install @openags/paper-search-mcp --client claude
```

### Quick Start

For users who want to quickly run the server:

1. **Install Package**:

   ```bash
   uv add paper-search-mcp
   ```

2. **Configure Claude Desktop**:
   Add this configuration to `~/Library/Application Support/Claude/claude_desktop_config.json` (Mac) or `%APPDATA%\Claude\claude_desktop_config.json` (Windows):
   ```json
   {
     "mcpServers": {
       "paper_search_server": {
         "command": "uv",
         "args": [
           "run",
           "--directory",
           "/path/to/your/paper-search-mcp",
           "-m",
           "paper_search_mcp.server"
         ],
         "env": {
           "SEMANTIC_SCHOLAR_API_KEY": "" // Optional: For enhanced Semantic Scholar features
         }
       }
     }
   }
   ```
   > Note: Replace `/path/to/your/paper-search-mcp` with your actual installation path.

### For Development

For developers who want to modify the code or contribute:

1. **Setup Environment**:

   ```bash
   # Install uv if not installed
   curl -LsSf https://astral.sh/uv/install.sh | sh

   # Clone repository
   git clone https://github.com/openags/paper-search-mcp.git
   cd paper-search-mcp

   # Create and activate virtual environment
   uv venv
   source .venv/bin/activate  # On Windows: .venv\Scripts\activate
   ```

2. **Install Dependencies**:

   ```bash
   # Install project in editable mode
   uv add -e .

   # Add development dependencies (optional)
   uv add pytest flake8
   ```

---

## Contributing

We welcome contributions! Here's how to get started:

1. **Fork the Repository**:
   Click "Fork" on GitHub.

2. **Clone and Set Up**:

   ```bash
   git clone https://github.com/yourusername/paper-search-mcp.git
   cd paper-search-mcp
   pip install -e ".[dev]"  # Install dev dependencies (if added to pyproject.toml)
   ```

3. **Make Changes**:

   - Add new platforms in `academic_platforms/`.
   - Update tests in `tests/`.

4. **Submit a Pull Request**:
   Push changes and create a PR on GitHub.

---

## Demo

<img src="docs\images\demo.png" alt="Demo" width="800">

## TODO

### Planned Academic Platforms

- [√] arXiv
- [√] PubMed
- [√] bioRxiv
- [√] Google Scholar
- [√] IACR ePrint Archive
- [√] Semantic Scholar
- [√] CrossRef
- [√] OpenAlex
- [ ] PubMed Central (PMC)
- [ ] Science Direct
- [ ] Springer Link
- [ ] IEEE Xplore
- [ ] ACM Digital Library
- [ ] Web of Science
- [ ] Scopus
- [ ] JSTOR
- [ ] ResearchGate
- [ ] CORE
- [ ] Microsoft Academic

---

## License

This project is licensed under the MIT License. See the LICENSE file for details.

---

Happy researching with `paper-search-mcp`! If you encounter issues, open a GitHub issue.
