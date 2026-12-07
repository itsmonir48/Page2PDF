"""
Page2PDF — Tests for downloading selected pages and compressing the export.
"""
import io
import os

import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image

from app.main import app
from app.api.routes_collection import _describe_pages
from app.utils.file_utils import get_output_dir

client = TestClient(app)


def _photo_pdf(pages: int) -> bytes:
    """A PDF whose pages each hold a large, noisy (hard to compress) photo."""
    doc = pymupdf.open()
    for i in range(pages):
        img = Image.frombytes("RGB", (1600, 1200), os.urandom(1600 * 1200 * 3))
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        page = doc.new_page()
        page.insert_text((72, 60), f"Page {i + 1}", fontsize=20)
        page.insert_image(pymupdf.Rect(72, 80, 523, 418), stream=buf.getvalue())
    return doc.tobytes()


def _merged(pdf: bytes, toc: bool = False) -> dict:
    col = client.post("/api/collections", json={"title": "Notes"}).json()["collection"]
    up = client.post(f"/api/collections/{col['id']}/upload", files={"file": ("n.pdf", pdf, "application/pdf")}).json()
    assert up["success"], up
    merged = client.post(f"/api/collections/{col['id']}/merge", json={"generate_toc": toc}).json()
    assert merged["success"], merged
    return merged["collection"]


@pytest.fixture
def text_collection():
    doc = pymupdf.open()
    for i in range(5):
        doc.new_page().insert_text((72, 100), f"Page {i + 1}", fontsize=20)
    doc.set_toc([[1, "One", 1], [1, "Three", 3], [2, "Four", 4]])
    return _merged(doc.tobytes(), toc=True)  # page 1 is the contents page, then "Page 1".."Page 5"


class TestDownloadSelectedPages:
    def test_returns_only_the_chosen_pages_in_order(self, text_collection):
        cid = text_collection["id"]
        before = set(os.listdir(get_output_dir()))
        res = client.post(f"/api/collections/{cid}/download-pages",
                          json={"keep_pages": [4, 1], "rotations_by_position": [90, 0]})
        assert res.status_code == 200
        assert 'filename="Notes - pages 5, 2.pdf"' in res.headers["content-disposition"]
        doc = pymupdf.open("pdf", res.content)
        assert [p.get_text().strip() for p in doc] == ["Page 4", "Page 1"]
        assert doc[0].rotation == 90
        # Bookmarks of the chosen pages follow them; the others are dropped
        assert {(t, pg) for _, t, pg in doc.get_toc()} == {("n.pdf", 2), ("One", 2), ("Four", 1)}
        # The temporary file is deleted after sending
        assert set(os.listdir(get_output_dir())) - before == set()

    def test_working_pdf_is_unchanged(self, text_collection):
        cid = text_collection["id"]
        client.post(f"/api/collections/{cid}/download-pages", json={"keep_pages": [1]})
        status = client.get(f"/api/collections/{cid}/status").json()["collection"]
        assert status["edited_pdf_filename"] is None
        whole = pymupdf.open("pdf", client.get(f"/api/collections/{cid}/download").content)
        assert len(whole) == 6

    def test_custom_name_and_out_of_range(self, text_collection):
        cid = text_collection["id"]
        res = client.post(f"/api/collections/{cid}/download-pages?custom_filename=Exam",
                          json={"keep_pages": [0, 1, 2]})
        assert 'filename="Exam - pages 1-3.pdf"' in res.headers["content-disposition"]
        bad = client.post(f"/api/collections/{cid}/download-pages", json={"keep_pages": [99]})
        assert bad.status_code == 400

    def test_not_merged_yet(self):
        col = client.post("/api/collections", json={"title": "T"}).json()["collection"]
        res = client.post(f"/api/collections/{col['id']}/download-pages", json={"keep_pages": [0]})
        assert res.status_code == 400

    @pytest.mark.parametrize("pages,text", [
        ([0], "page 1"), ([0, 1, 2, 6], "pages 1-3, 7"), (list(range(0, 80, 2)), "40 pages"),
    ])
    def test_describe_pages(self, pages, text):
        assert _describe_pages(pages) == text


class TestCompress:
    def test_strong_compression_shrinks_photos(self):
        col = _merged(_photo_pdf(2))
        res = client.post(f"/api/collections/{col['id']}/finalize", json={"compress": "strong"}).json()
        assert res["success"], res
        before, after = res["collection"]["edited_size_mb"] or res["collection"]["final_pdf_size_mb"], res["collection"]["export_size_mb"]
        assert after < before / 3, (before, after)
        doc = pymupdf.open("pdf", client.get(f"/api/collections/{col['id']}/download").content)
        assert len(doc) == 2 and "Page 1" in doc[0].get_text()
        assert doc[0].get_images()  # pictures are still there

    def test_balanced_is_between(self):
        col = _merged(_photo_pdf(1))
        sizes = {}
        for level in ("balanced", "strong"):
            sizes[level] = client.post(f"/api/collections/{col['id']}/finalize", json={"compress": level}).json()["collection"]["export_size_mb"]
        assert sizes["strong"] < sizes["balanced"] < col["final_pdf_size_mb"]

    def test_compress_off_alone_clears_export(self):
        col = _merged(_photo_pdf(1))
        client.post(f"/api/collections/{col['id']}/finalize", json={"compress": "strong"})
        res = client.post(f"/api/collections/{col['id']}/finalize", json={"compress": "off"}).json()
        assert res["collection"]["export_pdf_filename"] is None

    def test_rejects_unknown_level(self):
        col = client.post("/api/collections", json={"title": "T"}).json()["collection"]
        assert client.post(f"/api/collections/{col['id']}/finalize", json={"compress": "max"}).status_code == 422
