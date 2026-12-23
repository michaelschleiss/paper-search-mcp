"""Stealth browser engine for Google Scholar.

Google gates Scholar searches behind a BotGuard JavaScript challenge
(``/sgsync``, the ``sg_fe=scife`` interstitial) that plain HTTP requests cannot
pass. A real browser runs the challenge, so we drive one with Playwright.

Two things make the difference:

* **Hiding the automation fingerprints.** Vanilla automation sets
  ``navigator.webdriver`` and the ``AutomationControlled`` blink feature, and
  exposes CDP artifacts; Google escalates those straight to a ``/sorry``
  CAPTCHA. We disable the blink feature, drop the ``--enable-automation``
  switch, and patch ``navigator`` so the page looks like an ordinary Chrome.
  On a residential IP that is enough for the scife challenge to resolve on its
  own, with no CAPTCHA.

* **Human-in-the-loop for the CAPTCHA.** When Google serves a ``/sorry``
  CAPTCHA anyway, the browser is headed and visible: the *user* solves it (we
  never solve bot-detection ourselves), and because the context is persistent,
  the solved session is reused by later searches.

Playwright's sync API cannot run inside a running asyncio event loop, and the
MCP tools are async. :func:`fetch_pages` is therefore always run on a dedicated
worker thread (see ``GoogleScholarSearcher._search_via_browser``), which has no
event loop of its own.
"""

import logging
import os
import time
from typing import List, Optional
from urllib.parse import urlencode

logger = logging.getLogger(__name__)

# Injected before any page script runs, to erase the usual automation tells.
_STEALTH_JS = """
Object.defineProperty(navigator, 'webdriver', {get: () => undefined});
Object.defineProperty(navigator, 'languages', {get: () => ['en-US', 'en']});
Object.defineProperty(navigator, 'plugins', {get: () => [1, 2, 3, 4, 5]});
window.chrome = window.chrome || {runtime: {}};
const _q = window.navigator.permissions && window.navigator.permissions.query;
if (_q) {
  window.navigator.permissions.query = (p) => (
    p && p.name === 'notifications'
      ? Promise.resolve({state: Notification.permission})
      : _q(p));
}
"""

_LAUNCH_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-infobars",
]


class BrowserUnavailable(RuntimeError):
    """Playwright or a usable Chrome build is not available."""


def is_available() -> bool:
    """True if the Playwright Python package is importable."""
    try:
        import playwright.sync_api  # noqa: F401
        return True
    except ImportError:
        return False


def _default_profile_dir() -> str:
    base = os.getenv("GOOGLE_SCHOLAR_PROFILE_DIR", "").strip()
    if base:
        return base
    home = os.path.expanduser("~")
    return os.path.join(home, ".cache", "paper-search-mcp", "scholar-chrome")


def _parse_proxy(url: str) -> Optional[dict]:
    """Turn a proxy URL into Playwright's proxy dict, or None."""
    url = (url or "").strip()
    if not url:
        return None
    from urllib.parse import urlparse
    p = urlparse(url)
    server = f"{p.scheme}://{p.hostname}" + (f":{p.port}" if p.port else "")
    proxy = {"server": server}
    if p.username:
        proxy["username"] = p.username
    if p.password:
        proxy["password"] = p.password
    return proxy


def _has_results(page) -> bool:
    return page.locator("div.gs_ri").count() > 0


def _is_captcha(page) -> bool:
    url = page.url
    return "/sorry" in url or page.locator("#gs_captcha_ccl, #captcha-form").count() > 0


def fetch_pages(
    search_url: str,
    home_url: str,
    page_params: List[dict],
    *,
    headless: bool = False,
    captcha_timeout: float = 180.0,
    settle_timeout: float = 25.0,
) -> List[str]:
    """Fetch rendered HTML for each page of Scholar results.

    Launches one persistent, stealth Chrome context, warms up on the home page,
    then loads each page of parameters in turn. For each page it waits for the
    results container; if a CAPTCHA appears it leaves the window visible and
    waits (up to ``captcha_timeout``) for the user to solve it.

    Returns one HTML string per entry in ``page_params``. Raises
    :class:`BrowserUnavailable` if Playwright/Chrome cannot start, and
    ``TimeoutError`` if a CAPTCHA is not solved within ``captcha_timeout``.

    Must run on a thread with no active asyncio event loop.
    """
    try:
        from playwright.sync_api import sync_playwright
        from playwright.sync_api import Error as PlaywrightError
    except ImportError as e:
        raise BrowserUnavailable(
            "the browser engine needs Playwright: pip install "
            "'paper-search-mcp[browser]' (and have Google Chrome installed)"
        ) from e

    profile_dir = _default_profile_dir()
    os.makedirs(profile_dir, exist_ok=True)
    proxy = _parse_proxy(os.getenv("GOOGLE_SCHOLAR_PROXY", ""))

    pages: List[str] = []
    with sync_playwright() as pw:
        ctx = None
        # Prefer the user's installed Google Chrome; fall back to bundled Chromium.
        for channel in ("chrome", "chromium", None):
            try:
                kwargs = dict(
                    user_data_dir=profile_dir,
                    headless=headless,
                    args=_LAUNCH_ARGS,
                    ignore_default_args=["--enable-automation"],
                    viewport={"width": 1366, "height": 900},
                    locale="en-US",
                )
                if channel:
                    kwargs["channel"] = channel
                if proxy:
                    kwargs["proxy"] = proxy
                ctx = pw.chromium.launch_persistent_context(**kwargs)
                break
            except PlaywrightError:
                continue
        if ctx is None:
            raise BrowserUnavailable(
                "could not launch Chrome or Chromium; install Google Chrome, or "
                "run 'playwright install chromium'"
            )

        try:
            ctx.add_init_script(_STEALTH_JS)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            # Warm up on the home page, like a human arriving at a search.
            try:
                page.goto(home_url, wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(1500)
            except PlaywrightError as e:
                logger.debug("Scholar home warmup failed (non-fatal): %s", e)

            for params in page_params:
                url = f"{search_url}?{urlencode(params)}"
                page.goto(url, wait_until="domcontentloaded", timeout=45000)
                _wait_for_results(page, settle_timeout, captcha_timeout)
                pages.append(page.content())
        finally:
            ctx.close()

    return pages


def _wait_for_results(page, settle_timeout: float, captcha_timeout: float) -> None:
    """Wait for the results container, resolving the challenge or CAPTCHA.

    The scife JavaScript challenge resolves on its own within a few seconds; a
    ``/sorry`` CAPTCHA needs the user. We poll for the results container up to
    ``settle_timeout``; if a CAPTCHA is showing we keep waiting up to
    ``captcha_timeout`` for the user to clear it.
    """
    deadline = time.monotonic() + settle_timeout
    announced = False
    while True:
        if _has_results(page):
            return
        if _is_captcha(page):
            if not announced:
                logger.warning(
                    "Google Scholar is showing a CAPTCHA. Solve it in the open "
                    "Chrome window; the search continues automatically once it "
                    "clears (waiting up to %.0fs).", captcha_timeout
                )
                announced = True
                deadline = time.monotonic() + captcha_timeout
        elif time.monotonic() > deadline and not announced:
            # No results and no CAPTCHA within the settle window: the challenge
            # may still be resolving, so give it the full CAPTCHA grace once.
            deadline = time.monotonic() + captcha_timeout
            announced = True
        if time.monotonic() > deadline:
            if _is_captcha(page):
                raise TimeoutError(
                    "Google Scholar CAPTCHA was not solved in time"
                )
            return  # give up waiting; caller classifies the page (likely empty)
        page.wait_for_timeout(1000)
