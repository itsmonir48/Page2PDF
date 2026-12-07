"""
Page2PDF — Link discovery
Finds the chapter/article links on a tutorial or documentation index page,
so a whole course can be added to a collection in one go.
"""

import logging
import re
from typing import List, Optional, Tuple
from urllib.parse import urljoin, urlparse, urlunparse

from bs4 import BeautifulSoup

from app.services.fetcher import fetch_webpage
from app.services.security import validate_url_security

logger = logging.getLogger(__name__)

MAX_LINKS = 300

# Files that are not readable articles.
_SKIP_EXTENSIONS = re.compile(
    r"\.(png|jpe?g|gif|svg|webp|ico|bmp|pdf|zip|gz|tar|rar|7z|exe|dmg|mp3|mp4|webm|mov|avi|"
    r"css|js|json|xml|rss|atom|txt|csv|xlsx?|docx?|pptx?|woff2?|ttf|eot)$",
    re.IGNORECASE,
)
# Containers that usually hold the real table of contents / article body.
_MAIN_SELECTORS = [
    "main", "article", "[role=main]", ".toctree-wrapper", "#content", ".content",
    ".markdown-body", ".post-content", ".entry-content", "#main",
]
# Site chrome whose links are rarely chapters.
_CHROME_SELECTORS = ["header", "footer", "[role=banner]", "[role=contentinfo]", ".footer", ".header", "#footer", "#header"]


def _host(netloc: str) -> str:
    return netloc.lower().removeprefix("www.")


def _clean_url(href: str, base_url: str) -> Optional[str]:
    href = (href or "").strip()
    if not href or href.startswith(("#", "mailto:", "javascript:", "tel:", "data:")):
        return None
    absolute = urljoin(base_url, href)
    parsed = urlparse(absolute)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    if _SKIP_EXTENSIONS.search(parsed.path):
        return None
    # Drop the fragment so "page#section" links collapse into one page.
    return urlunparse((parsed.scheme, parsed.netloc, parsed.path or "/", "", parsed.query, ""))


def _section_prefix(path: str) -> str:
    """Directory of the index page: /3/tutorial/index.html -> /3/tutorial/."""
    if path.endswith("/"):
        return path
    return path.rsplit("/", 1)[0] + "/"


def _link_text(anchor, url: str) -> str:
    text = " ".join(anchor.get_text(" ", strip=True).split())
    if not text:
        text = (anchor.get("title") or anchor.get("aria-label") or "").strip()
    if not text:
        segment = urlparse(url).path.rstrip("/").rsplit("/", 1)[-1]
        text = re.sub(r"\.(html?|php|aspx?)$", "", segment).replace("-", " ").replace("_", " ").strip() or url
    return text[:200]


def extract_links(html: str, page_url: str) -> Tuple[Optional[str], List[dict]]:
    """Return (page title, links in page order). Each link: url, text, recommended."""
    soup = BeautifulSoup(html, "lxml")
    base_tag = soup.find("base", href=True)
    base_url = urljoin(page_url, base_tag["href"]) if base_tag else page_url

    title = None
    if soup.title and soup.title.string:
        title = " ".join(soup.title.string.split())

    page = urlparse(page_url)
    page_host = _host(page.netloc)
    page_clean = _clean_url(page_url, page_url)
    prefix = _section_prefix(page.path or "/")

    main = None
    for selector in _MAIN_SELECTORS:
        main = soup.select_one(selector)
        if main and len(main.find_all("a", href=True)) >= 3:
            break
        main = None
    main_anchors = set(id(a) for a in main.find_all("a", href=True)) if main else set()
    chrome_anchors = set()
    for selector in _CHROME_SELECTORS:
        for node in soup.select(selector):
            chrome_anchors.update(id(a) for a in node.find_all("a", href=True))

    links: List[dict] = []
    seen = {}
    for anchor in soup.find_all("a", href=True):
        url = _clean_url(anchor["href"], base_url)
        if not url or url == page_clean:
            continue
        parsed = urlparse(url)
        if _host(parsed.netloc) != page_host:
            continue
        text = _link_text(anchor, url)
        in_section = parsed.path.startswith(prefix)
        in_main = id(anchor) in main_anchors if main_anchors else id(anchor) not in chrome_anchors
        if url in seen:
            # The same page is often linked from the header ("Next") and again in the contents.
            # Keep its first position, but take the main-content occurrence's flags and text.
            entry = seen[url]
            if in_main and not entry["in_main"]:
                entry["in_main"] = True
                entry["recommended"] = bool(in_section)
                if anchor.get_text(strip=True):
                    entry["text"] = text
            elif len(text) > len(entry["text"]) and not entry["text_from_anchor"]:
                entry["text"] = text
            continue
        entry = {
            "url": url,
            "text": text,
            "recommended": bool(in_section and in_main),
            "in_section": in_section,
            "in_main": in_main,
            "text_from_anchor": bool(anchor.get_text(strip=True)),
        }
        seen[url] = entry
        links.append(entry)
        if len(links) >= MAX_LINKS:
            break

    # Fallbacks when the strict rule finds nothing: same section anywhere, then main-content links.
    if links and not any(link["recommended"] for link in links):
        for link in links:
            link["recommended"] = link["in_section"]
        if not any(link["recommended"] for link in links):
            for link in links:
                link["recommended"] = link["in_main"]

    for link in links:
        for key in ("text_from_anchor", "in_section", "in_main"):
            link.pop(key, None)
    return title, links


async def discover_links(url: str) -> Tuple[Optional[str], List[dict], Optional[str]]:
    """Fetch an index page and list the article links on it. Returns (title, links, error)."""
    is_safe, security_error = validate_url_security(url)
    if not is_safe:
        return None, [], security_error

    html, fetch_error, _ = await fetch_webpage(url)
    if not html:
        return None, [], fetch_error or "Unable to fetch that page."

    try:
        title, links = extract_links(html, url)
    except Exception as e:
        logger.error(f"Link discovery failed for {url}: {e}", exc_info=True)
        return None, [], "Could not read the links on that page."

    if not links:
        return title, [], "No article links were found on that page."
    return title, links, None
