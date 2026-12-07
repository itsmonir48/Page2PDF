"""
Page2PDF — Tests for chapter import, source renaming, reading themes and session cleanup.
"""
import time

import pytest
from fastapi.testclient import TestClient

from app.main import app
from app.api import routes_collection, routes_extract
from app.services import link_discovery
from app.services.link_discovery import extract_links
from app.services.pdf_generator import _build_pdf_html, _reading_css
from app.models.schemas import ExtractedContent
from app.utils import file_utils

client = TestClient(app)

INDEX_HTML = """
<html><head><title>The Tutorial</title></head><body>
  <header><a href="/docs/tutorial/intro.html">Next</a><a href="/about">About us</a></header>
  <main>
    <h1>Tutorial</h1>
    <ul>
      <li><a href="intro.html">1. Introduction</a></li>
      <li><a href="intro.html#first-steps">1.1 First steps</a></li>
      <li><a href="classes.html">2. Classes</a></li>
      <li><a href="https://other.example.org/x">Elsewhere</a></li>
      <li><a href="diagram.png">Diagram</a></li>
      <li><a href="mailto:me@example.com">Mail</a></li>
      <li><a href="../reference/api.html">API reference</a></li>
    </ul>
  </main>
  <footer><a href="/privacy">Privacy</a></footer>
</body></html>
"""


class TestExtractLinks:
    def test_finds_chapters_in_order_and_recommends_section(self):
        title, links = extract_links(INDEX_HTML, "https://example.com/docs/tutorial/index.html")
        assert title == "The Tutorial"
        urls = [link["url"] for link in links]
        assert urls[0] == "https://example.com/docs/tutorial/intro.html"
        # Fragment duplicate collapsed, other host / image / mailto dropped
        assert urls.count("https://example.com/docs/tutorial/intro.html") == 1
        assert not any("other.example.org" in u or u.endswith(".png") or u.startswith("mailto") for u in urls)
        recommended = [link["url"] for link in links if link["recommended"]]
        assert recommended == [
            "https://example.com/docs/tutorial/intro.html",
            "https://example.com/docs/tutorial/classes.html",
        ]

    def test_header_link_takes_contents_text(self):
        _, links = extract_links(INDEX_HTML, "https://example.com/docs/tutorial/index.html")
        intro = next(link for link in links if link["url"].endswith("intro.html"))
        assert intro["text"] == "1. Introduction"

    def test_out_of_section_links_are_listed_but_not_recommended(self):
        _, links = extract_links(INDEX_HTML, "https://example.com/docs/tutorial/index.html")
        api = next(link for link in links if link["url"].endswith("api.html"))
        assert api["recommended"] is False


class TestDiscoverEndpoint:
    def test_rejects_private_host(self):
        data = client.post("/api/discover-links", json={"url": "http://127.0.0.1/docs"}).json()
        assert data["success"] is False

    def test_returns_links(self, monkeypatch):
        async def fake_fetch(url):
            return INDEX_HTML, None, "http"
        monkeypatch.setattr(link_discovery, "fetch_webpage", fake_fetch)
        monkeypatch.setattr(link_discovery, "validate_url_security", lambda url: (True, ""))
        data = client.post("/api/discover-links", json={"url": "https://example.com/docs/tutorial/index.html"}).json()
        assert data["success"] is True
        assert data["max_sources"] == routes_collection.MAX_URLS_PER_COLLECTION
        assert sum(1 for link in data["links"] if link["recommended"]) == 2


class TestSourceTitles:
    def test_add_with_title_skips_fetch(self, monkeypatch):
        async def boom(url):
            raise AssertionError("page should not be fetched")
        monkeypatch.setattr(routes_collection, "fetch_webpage", boom)
        monkeypatch.setattr(routes_collection, "validate_url_security", lambda url: (True, ""))
        col = client.post("/api/collections", json={"title": "T"}).json()["collection"]
        data = client.post(f"/api/collections/{col['id']}/urls",
                           json={"url": "https://example.com/a", "title": "Chapter A"}).json()
        assert data["success"]
        assert data["collection"]["items"][0]["title"] == "Chapter A"

    def test_rename_locks_title(self, monkeypatch):
        monkeypatch.setattr(routes_collection, "validate_url_security", lambda url: (True, ""))
        col = client.post("/api/collections", json={"title": "T"}).json()["collection"]
        item = client.post(f"/api/collections/{col['id']}/urls",
                           json={"url": "https://example.com/a", "title": "Old"}).json()["collection"]["items"][0]
        data = client.patch(f"/api/collections/{col['id']}/urls/{item['id']}", json={"title": "  My   chapter "}).json()
        renamed = data["collection"]["items"][0]
        assert renamed["title"] == "My chapter"
        assert renamed["title_locked"] is True

    def test_rename_rejects_blank(self):
        col = client.post("/api/collections", json={"title": "T"}).json()["collection"]
        res = client.patch(f"/api/collections/{col['id']}/urls/nope", json={"title": ""})
        assert res.status_code == 422


class TestReadingOptions:
    def _html(self, **kwargs):
        content = ExtractedContent(title="T", html_content="<p>Hello</p>", source_url="https://example.com")
        return _build_pdf_html(content, include_toc=False, **kwargs)

    def test_light_normal_adds_nothing(self):
        assert _reading_css("light", "normal") == ""
        assert "reading options" not in self._html()

    @pytest.mark.parametrize("theme,colour", [("sepia", "#f6efdf"), ("dark", "#16161e")])
    def test_theme_sets_page_background(self, theme, colour):
        html = self._html(theme=theme)
        head = html.split("</head>")[0]
        assert colour in head

    def test_line_spacing(self):
        assert "line-height: 2.05" in self._html(line_spacing="relaxed")
        assert "line-height: 1.5" in self._html(line_spacing="compact")

    def test_generate_request_accepts_options(self):
        col = client.post("/api/collections", json={"title": "T"}).json()["collection"]
        res = client.post(f"/api/collections/{col['id']}/generate", json={"theme": "purple"})
        assert res.status_code == 422


class TestCleanup:
    def test_idle_collections_expire(self):
        col = client.post("/api/collections", json={"title": "T"}).json()["collection"]
        routes_collection._last_seen[col["id"]] = time.time() - 10 * 3600
        assert routes_collection.prune_idle_collections(1) >= 1
        assert col["id"] not in routes_collection.collections

    def test_using_a_collection_keeps_it_alive(self):
        col = client.post("/api/collections", json={"title": "T"}).json()["collection"]
        routes_collection._last_seen[col["id"]] = time.time() - 10 * 3600
        client.get(f"/api/collections/{col['id']}/status")
        routes_collection.prune_idle_collections(1)
        assert col["id"] in routes_collection.collections

    def test_cleanup_keeps_live_files(self, tmp_path, monkeypatch):
        monkeypatch.setattr(file_utils, "OUTPUT_DIR", str(tmp_path))
        old_live = tmp_path / "live.pdf"
        old_dead = tmp_path / "dead.pdf"
        for f in (old_live, old_dead):
            f.write_bytes(b"x")
            past = time.time() - 5 * 3600
            import os
            os.utime(f, (past, past))
        deleted = file_utils.cleanup_old_files(1, keep={"live.pdf"})
        assert deleted == 1
        assert old_live.exists() and not old_dead.exists()


class TestConcurrentBuild:
    def test_sources_are_processed_in_parallel_with_a_limit(self, monkeypatch):
        import asyncio
        from app.models.schemas import JobStatus

        running = {"now": 0, "max": 0}

        async def fake_process(item, request):
            running["now"] += 1
            running["max"] = max(running["max"], running["now"])
            await asyncio.sleep(0.05)
            running["now"] -= 1
            item.status = JobStatus.COMPLETED
            item.filename = "x.pdf"

        monkeypatch.setattr(routes_collection, "_process_collection_item", fake_process)
        monkeypatch.setattr(routes_collection, "MAX_CONCURRENT_SOURCES", 3)
        monkeypatch.setattr(routes_collection, "validate_url_security", lambda url: (True, ""))
        col = client.post("/api/collections", json={"title": "T"}).json()["collection"]
        for i in range(7):
            client.post(f"/api/collections/{col['id']}/urls", json={"url": f"https://example.com/{i}", "title": f"C{i}"})
        client.post(f"/api/collections/{col['id']}/generate", json={})
        status = client.get(f"/api/collections/{col['id']}/status").json()["collection"]
        assert status["status"] == "completed"
        assert [i["title"] for i in status["items"]] == [f"C{i}" for i in range(7)]  # order kept
        assert running["max"] == 3


class TestThemedGeneratedPages:
    def _first_page_corner(self, theme):
        import pymupdf
        doc = pymupdf.open()
        doc.new_page().insert_text((72, 100), "Body", fontsize=20)
        col = client.post("/api/collections", json={"title": "Themed"}).json()["collection"]
        client.post(f"/api/collections/{col['id']}/upload", files={"file": ("a.pdf", doc.tobytes(), "application/pdf")})
        merged = client.post(f"/api/collections/{col['id']}/merge", json={
            "theme": theme, "add_cover_page": True, "add_source_separator": True, "generate_toc": True,
        }).json()
        assert merged["success"], merged
        assert merged["collection"]["theme"] == theme
        pdf = pymupdf.open("pdf", client.get(f"/api/collections/{col['id']}/download").content)
        pixels = [pdf[i].get_pixmap(dpi=20).pixel(1, 1) for i in range(3)]  # contents, cover, separator
        return pixels

    def test_dark_theme_pages(self):
        for pixel in self._first_page_corner("dark"):
            assert max(pixel) < 40

    def test_light_theme_pages_stay_white(self):
        for pixel in self._first_page_corner("light"):
            assert min(pixel) > 245


class TestHomepageLimits:
    def test_default_limit_is_40(self):
        html = client.get("/").text
        assert "{{" not in html
        assert '<meta name="p2p-max-sources" content="40">' in html
        assert '<span class="stat-value">40</span>' in html
        assert "Up to 40 sources per collection" in html

    def test_homepage_follows_the_setting(self, monkeypatch):
        monkeypatch.setattr(routes_collection, "MAX_URLS_PER_COLLECTION", 25)
        monkeypatch.setattr(routes_collection, "MAX_UPLOAD_SIZE_MB", 12.5)
        html = client.get("/").text
        assert '<span class="stat-value">25</span>' in html
        assert "Up to 25 sources" in html and "12.5&nbsp;MB" in html
