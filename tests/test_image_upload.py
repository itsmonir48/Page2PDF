"""
Page2PDF — Tests for combining many images into one source.
"""
import io
import os

import pymupdf
from fastapi.testclient import TestClient
from PIL import Image

from app.main import app
from app.api import routes_collection

client = TestClient(app)


def _jpeg(width, height, colour=(200, 30, 30), orientation=None, noise=False) -> bytes:
    img = Image.frombytes("RGB", (width, height), os.urandom(width * height * 3)) if noise else Image.new("RGB", (width, height), colour)
    buf = io.BytesIO()
    exif = Image.Exif()
    if orientation:
        exif[0x0112] = orientation
    img.save(buf, format="JPEG", quality=90, exif=exif.tobytes())
    return buf.getvalue()


def _png(width, height, colour=(30, 30, 200)) -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (width, height), colour).save(buf, format="PNG")
    return buf.getvalue()


def _new_collection():
    return client.post("/api/collections", json={"title": "Photos"}).json()["collection"]["id"]


def _upload(cid, files, **data):
    return client.post(f"/api/collections/{cid}/upload-images", files=[("files", f) for f in files], data=data).json()


def _source_pdf(item) -> pymupdf.Document:
    from app.utils.file_utils import get_output_dir
    return pymupdf.open(get_output_dir() / item["filename"])


class TestCombineImages:
    def test_many_images_become_one_source_in_order(self):
        cid = _new_collection()
        colours = [(255, 0, 0), (0, 255, 0), (0, 0, 255)]
        files = [(f"p{i}.png", _png(300, 400, c), "image/png") for i, c in enumerate(colours)]
        data = _upload(cid, files)
        assert data["success"], data
        items = data["collection"]["items"]
        assert len(items) == 1
        assert items[0]["title"] == "Images (3 pages)" and items[0]["title_locked"] is False
        doc = _source_pdf(items[0])
        assert len(doc) == 3
        centre = [doc[i].get_pixmap(dpi=20).pixel(int(doc[i].rect.width / 72 * 10), int(doc[i].rect.height / 72 * 10)) for i in range(3)]
        assert centre == [c for c in colours]  # order kept

    def test_custom_title_is_locked(self):
        cid = _new_collection()
        data = _upload(cid, [("a.png", _png(10, 10), "image/png"), ("b.png", _png(10, 10), "image/png")], title="  Chapter 3   notes ")
        item = data["collection"]["items"][0]
        assert item["title"] == "Chapter 3 notes" and item["title_locked"] is True

    def test_phone_photo_is_turned_upright(self):
        cid = _new_collection()
        # Stored 400x200 (wide) but EXIF says "rotate 90°": the photo is really tall
        data = _upload(cid, [("phone.jpg", _jpeg(400, 200, orientation=6), "image/jpeg"),
                             ("wide.jpg", _jpeg(400, 200), "image/jpeg")])
        doc = _source_pdf(data["collection"]["items"][0])
        assert doc[0].rect.width < doc[0].rect.height      # portrait page for the upright photo
        assert doc[1].rect.width > doc[1].rect.height      # landscape page for a wide picture

    def test_photos_stay_compact(self):
        cid = _new_collection()
        photos = [_jpeg(1200, 900, noise=True) for _ in range(2)]
        data = _upload(cid, [(f"{i}.jpg", p, "image/jpeg") for i, p in enumerate(photos)])
        from app.utils.file_utils import get_output_dir
        size = (get_output_dir() / data["collection"]["items"][0]["filename"]).stat().st_size
        assert size < sum(map(len, photos)) * 1.2  # JPEG data is embedded as is, not re-expanded
        doc = _source_pdf(data["collection"]["items"][0])
        assert [doc.extract_image(pg.get_images()[0][0])["image"] for pg in doc] == photos  # not re-encoded

    def test_huge_photo_is_scaled_down(self):
        cid = _new_collection()
        data = _upload(cid, [("big.jpg", _jpeg(5000, 3000), "image/jpeg"), ("s.jpg", _jpeg(10, 10), "image/jpeg")])
        doc = _source_pdf(data["collection"]["items"][0])
        info = doc.extract_image(doc[0].get_images()[0][0])
        assert max(info["width"], info["height"]) == 2400

    def test_unreadable_image_is_skipped(self):
        cid = _new_collection()
        data = _upload(cid, [("ok.png", _png(20, 20), "image/png"), ("bad.jpg", b"not an image", "image/jpeg")])
        item = data["collection"]["items"][0]
        assert item["title"] == "Images (1 page)"
        assert "1 unreadable" in item["message"]

    def test_all_unreadable(self):
        cid = _new_collection()
        data = _upload(cid, [("a.jpg", b"x", "image/jpeg"), ("b.jpg", b"y", "image/jpeg")])
        assert data["success"] is False

    def test_rejects_pdf_and_too_many(self, monkeypatch):
        cid = _new_collection()
        assert _upload(cid, [("a.pdf", b"%PDF", "application/pdf")])["success"] is False
        monkeypatch.setattr(routes_collection, "MAX_IMAGES_PER_UPLOAD", 2)
        files = [(f"{i}.png", _png(5, 5), "image/png") for i in range(3)]
        data = _upload(cid, files)
        assert data["success"] is False and "2 images" in data["error"]

    def test_counts_as_one_source_against_the_limit(self, monkeypatch):
        monkeypatch.setattr(routes_collection, "MAX_URLS_PER_COLLECTION", 1)
        cid = _new_collection()
        files = [(f"{i}.png", _png(5, 5), "image/png") for i in range(5)]
        assert _upload(cid, files)["success"] is True
        assert _upload(cid, files)["success"] is False

    def test_no_temporary_files_left(self):
        from app.utils.file_utils import get_output_dir
        before = set(os.listdir(get_output_dir()))
        cid = _new_collection()
        _upload(cid, [("a.png", _png(5, 5), "image/png"), ("b.png", _png(5, 5), "image/png")])
        new = set(os.listdir(get_output_dir())) - before
        assert len(new) == 1 and next(iter(new)).endswith("_images.pdf")

    def test_merges_with_other_sources(self):
        cid = _new_collection()
        _upload(cid, [("a.png", _png(5, 5), "image/png"), ("b.png", _png(5, 5), "image/png")])
        single = client.post(f"/api/collections/{cid}/upload", files={"file": ("c.png", _png(5, 5), "image/png")}).json()
        assert single["success"] and len(single["collection"]["items"]) == 2
        merged = client.post(f"/api/collections/{cid}/merge", json={"generate_toc": False}).json()
        assert merged["success"] and merged["collection"]["total_pages"] == 3
