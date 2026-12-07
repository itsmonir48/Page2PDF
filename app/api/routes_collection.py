"""
Page2PDF — Collection API Routes
Handles multi-URL collections, ordering, PDF generation, and merging.
"""

import os
import time
import logging
import asyncio
from datetime import datetime
from typing import Dict, List, Optional
from pathlib import Path
import pymupdf
from fastapi import APIRouter, HTTPException, BackgroundTasks, UploadFile, File, Form, Depends, Request
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask

from app.models.schemas import (
    Collection, CollectionItem, CollectionCreateRequest,
    CollectionAddUrlRequest, CollectionReorderRequest,
    CollectionGenerateRequest, CollectionMergeRequest,
    CollectionResponse, JobStatus, EditPagesRequest, EditIndexRequest,
    FinalizeRequest, RenameItemRequest,
)
from app.services.security import validate_url_security
from app.services.fetcher import fetch_webpage
from app.services.extractor import extract_content
from app.services.pdf_generator import generate_pdf, convert_page_sync
from app.services import render_pool
from app.services.pdf_merger import merge_pdfs, create_contents_pdf
from app.utils.url_utils import normalize_url, is_valid_url_format, sanitize_filename
from app.utils.file_utils import get_output_dir, generate_job_id, file_exists

logger = logging.getLogger(__name__)

# In-memory collection store (for simplicity; use DB for production)
collections: Dict[str, Collection] = {}
# Last time each collection was used, for expiring idle sessions.
_last_seen: Dict[str, float] = {}


async def _touch_collection(request: Request) -> None:
    collection_id = request.path_params.get("collection_id")
    if collection_id in collections:
        _last_seen[collection_id] = time.time()


router = APIRouter(dependencies=[Depends(_touch_collection)])


def collection_files(col: Collection) -> set:
    """Every file on disk that a collection still refers to."""
    names = {col.final_pdf_filename, col.edited_pdf_filename, col.export_pdf_filename}
    names.update(item.filename for item in col.items)
    return {name for name in names if name}


def prune_idle_collections(max_idle_hours: float) -> int:
    """Forget collections idle for longer than max_idle_hours. Returns how many were removed.
    Their files are left for cleanup_old_files, which skips files of live collections."""
    cutoff = time.time() - max_idle_hours * 3600
    expired = [cid for cid in collections if _last_seen.get(cid, 0) < cutoff]
    for cid in expired:
        collections.pop(cid, None)
        _last_seen.pop(cid, None)
    if expired:
        logger.info(f"Expired {len(expired)} idle collection(s)")
    return len(expired)


def live_collection_files() -> set:
    files = set()
    for col in collections.values():
        files |= collection_files(col)
    return files

MAX_URLS_PER_COLLECTION = int(os.getenv("MAX_URLS_PER_COLLECTION", "40"))
IMAGE_EXTENSIONS = {".png", ".jpg", ".jpeg", ".webp"}
SUPPORTED_UPLOAD_EXTENSIONS = IMAGE_EXTENSIONS | {".pdf"}
MAX_IMAGES_PER_UPLOAD = int(os.getenv("MAX_IMAGES_PER_UPLOAD", "200"))
MAX_UPLOAD_SIZE_MB = float(os.getenv("MAX_UPLOAD_SIZE_MB", "50"))
MAX_CONCURRENT_SOURCES = max(1, int(os.getenv("MAX_CONCURRENT_SOURCES", "3")))
MIN_THUMBNAIL_ZOOM = 0.1
MAX_THUMBNAIL_ZOOM = 3.0


def _save_upload(upload: UploadFile, destination: Path) -> bool:
    """Stream an upload to disk, refusing files over MAX_UPLOAD_SIZE_MB."""
    limit = int(MAX_UPLOAD_SIZE_MB * 1024 * 1024)
    written = 0
    with open(destination, "wb") as buffer:
        while chunk := upload.file.read(1024 * 1024):
            written += len(chunk)
            if written > limit:
                break
            buffer.write(chunk)
    if written > limit:
        destination.unlink(missing_ok=True)
        return False
    return True


def _clear_export(col: Collection) -> None:
    col.export_pdf_filename = None
    col.export_size_mb = None
    col.export_protected = False


def _set_active_pdf(col: Collection, filename: str, total_pages: int, size_mb: float) -> None:
    """Record a new working PDF and drop any export built from the old one."""
    col.edited_pdf_filename = filename
    col.edited_total_pages = total_pages
    col.edited_size_mb = size_mb
    _clear_export(col)


@router.post("", response_model=CollectionResponse)
async def create_collection(request: CollectionCreateRequest):
    """Create a new PDF collection."""
    col_id = generate_job_id()
    col = Collection(
        id=col_id,
        title=request.title,
        created_at=datetime.now().isoformat(),
        status=JobStatus.QUEUED
    )
    collections[col_id] = col
    _last_seen[col_id] = time.time()
    return CollectionResponse(success=True, collection=col)


@router.post("/{collection_id}/urls", response_model=CollectionResponse)
async def add_url_to_collection(collection_id: str, request: CollectionAddUrlRequest):
    """Add a URL to a collection."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    col = collections[collection_id]
    
    if len(col.items) >= MAX_URLS_PER_COLLECTION:
        return CollectionResponse(success=False, error=f"Maximum limit of {MAX_URLS_PER_COLLECTION} URLs reached.")

    url = normalize_url(request.url)
    if not is_valid_url_format(url):
        return CollectionResponse(success=False, error="Invalid URL format.")

    # Duplicate check
    for item in col.items:
        if item.url == url:
            return CollectionResponse(success=False, error="This URL has already been added.")

    is_safe, security_error = validate_url_security(url)
    if not is_safe:
        return CollectionResponse(success=False, error=security_error)

    # Preliminary extraction for title (best effort; generation retries the fetch).
    # Skipped when the caller already knows a title, e.g. links imported from an index page.
    title = (request.title or "").strip() or None
    html = None if title else (await fetch_webpage(url))[0]
    if html:
        try:
            content = await extract_content(html, url)
            title = content.title
        except Exception as e:
            logger.warning(f"Title extraction failed for {url}: {e}")

    item_id = generate_job_id()
    new_item = CollectionItem(
        id=item_id,
        url=url,
        title=title or "Untitled Document",
        status=JobStatus.QUEUED
    )
    col.items.append(new_item)
    return CollectionResponse(success=True, collection=col)


@router.patch("/{collection_id}/urls/{url_id}", response_model=CollectionResponse)
async def rename_collection_item(collection_id: str, url_id: str, request: RenameItemRequest):
    """Rename a source. The new title is kept when the source is generated."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
    col = collections[collection_id]
    item = next((i for i in col.items if i.id == url_id), None)
    if not item:
        return CollectionResponse(success=False, error="Source not found.")
    title = " ".join(request.title.split())
    if not title:
        return CollectionResponse(success=False, error="The title can't be empty.")
    item.title = title
    item.title_locked = True
    return CollectionResponse(success=True, collection=col)


@router.delete("/{collection_id}/urls/{url_id}", response_model=CollectionResponse)
async def remove_url_from_collection(collection_id: str, url_id: str):
    """Remove a URL/file from a collection."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    col = collections[collection_id]
    col.items = [item for item in col.items if item.id != url_id]
    return CollectionResponse(success=True, collection=col)


@router.post("/{collection_id}/upload", response_model=CollectionResponse)
async def upload_file_to_collection(
    collection_id: str, 
    file: UploadFile = File(...),
):
    """Upload a local PDF or image directly into the collection."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    col = collections[collection_id]
    
    if len(col.items) >= MAX_URLS_PER_COLLECTION:
        return CollectionResponse(success=False, error=f"Maximum limit of {MAX_URLS_PER_COLLECTION} items reached.")
        
    original_name = file.filename or "uploaded-file"
    extension = Path(original_name).suffix.lower()
    if extension not in SUPPORTED_UPLOAD_EXTENSIONS:
        return CollectionResponse(success=False, error="Only PDF, PNG, JPG, JPEG, and WEBP files are supported.")

    # Generate unique filename for the uploaded file
    file_id = generate_job_id()
    safe_stem = sanitize_filename(Path(original_name).stem) or "uploaded-file"
    source_filename = f"upload_{file_id}_{safe_stem}{extension}"
    source_path = get_output_dir() / source_filename
    safe_filename = f"upload_{file_id}_{safe_stem}.pdf"
    output_path = get_output_dir() / safe_filename
    
    try:
        if not _save_upload(file, source_path):
            return CollectionResponse(success=False, error=f"File is larger than {MAX_UPLOAD_SIZE_MB:g} MB.")
        if extension != ".pdf":
            from app.services.pdf_merger import convert_image_to_pdf
            if not convert_image_to_pdf(source_path, output_path):
                source_path.unlink(missing_ok=True)
                return CollectionResponse(success=False, error="The uploaded image could not be converted to PDF.")
            source_path.unlink(missing_ok=True)
        else:
            try:
                with pymupdf.open(source_path) as probe:
                    needs_password = probe.needs_pass
            except Exception:
                source_path.unlink(missing_ok=True)
                return CollectionResponse(success=False, error="This file is not a valid PDF.")
            if needs_password:
                source_path.unlink(missing_ok=True)
                return CollectionResponse(success=False, error="Password-protected PDFs can't be edited. Remove the password first.")
            source_path.replace(output_path)
    except Exception as e:
        logger.error(f"Failed to save uploaded file: {e}")
        source_path.unlink(missing_ok=True)
        output_path.unlink(missing_ok=True)
        return CollectionResponse(success=False, error="Failed to save uploaded file.")
        
    new_item = CollectionItem(
        id=file_id,
        url=f"local://{safe_filename}",
        title=original_name,
        status=JobStatus.COMPLETED,  # Already complete because it's an uploaded PDF
        progress=100,
        filename=safe_filename
    )
    col.items.append(new_item)
    return CollectionResponse(success=True, collection=col)


@router.post("/{collection_id}/upload-images", response_model=CollectionResponse)
async def upload_images_as_one_source(
    collection_id: str,
    files: List[UploadFile] = File(...),
    title: Optional[str] = Form(None),
):
    """Turn several images (one per page, in the order sent) into a single source."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
    col = collections[collection_id]

    if len(col.items) >= MAX_URLS_PER_COLLECTION:
        return CollectionResponse(success=False, error=f"Maximum limit of {MAX_URLS_PER_COLLECTION} items reached.")
    if len(files) > MAX_IMAGES_PER_UPLOAD:
        return CollectionResponse(success=False, error=f"Up to {MAX_IMAGES_PER_UPLOAD} images can be combined at once.")
    if any(Path(f.filename or "").suffix.lower() not in IMAGE_EXTENSIONS for f in files):
        return CollectionResponse(success=False, error="Only PNG, JPG, JPEG and WEBP images can be combined.")

    file_id = generate_job_id()
    saved: List[Path] = []
    output_path = get_output_dir() / f"upload_{file_id}_images.pdf"
    try:
        for index, upload in enumerate(files):
            path = get_output_dir() / f"upload_{file_id}_{index:04d}{Path(upload.filename or '').suffix.lower()}"
            saved.append(path)
            if not _save_upload(upload, path):
                return CollectionResponse(success=False, error=f"{upload.filename} is larger than {MAX_UPLOAD_SIZE_MB:g} MB.")

        from app.services.pdf_merger import images_to_pdf
        pages = await asyncio.to_thread(images_to_pdf, saved, output_path)
        if not pages:
            return CollectionResponse(success=False, error="None of the images could be read.")
    except Exception as e:
        logger.error(f"Failed to combine images: {e}")
        output_path.unlink(missing_ok=True)
        return CollectionResponse(success=False, error="Failed to save the images.")
    finally:
        for path in saved:
            path.unlink(missing_ok=True)

    skipped = len(files) - pages
    clean_title = " ".join((title or "").split())[:200]
    new_item = CollectionItem(
        id=file_id,
        url=f"local://{output_path.name}",
        title=clean_title or f"Images ({pages} {'page' if pages == 1 else 'pages'})",
        title_locked=bool(clean_title),
        status=JobStatus.COMPLETED,
        progress=100,
        filename=output_path.name,
        message=f"{skipped} unreadable image(s) skipped" if skipped else None,
    )
    col.items.append(new_item)
    return CollectionResponse(success=True, collection=col)


@router.patch("/{collection_id}/urls/reorder", response_model=CollectionResponse)
async def reorder_urls(collection_id: str, request: CollectionReorderRequest):
    """Reorder URLs in a collection."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    col = collections[collection_id]
    
    new_items = []
    current_items_dict = {item.id: item for item in col.items}
    
    for item_id in request.item_ids:
        if item_id in current_items_dict:
            new_items.append(current_items_dict[item_id])
            
    # Ensure no items were lost
    if len(new_items) != len(col.items):
         return CollectionResponse(success=False, error="Invalid reorder request. Item count mismatch.")
         
    col.items = new_items
    return CollectionResponse(success=True, collection=col)


async def _process_collection_item(item: CollectionItem, request: CollectionGenerateRequest):
    """Process a single URL in a collection."""
    try:
        url = item.url
        item.status = JobStatus.VALIDATING
        item.progress = 5
        item.message = "Validating URL..."
        
        is_safe, security_error = validate_url_security(url)
        if not is_safe:
            item.status = JobStatus.FAILED
            item.error = security_error
            return

        item.status = JobStatus.FETCHING
        item.progress = 15
        item.message = "Fetching webpage..."
        
        html, fetch_error, _ = await fetch_webpage(url)
        if not html:
            item.status = JobStatus.FAILED
            item.error = fetch_error or "Unable to fetch webpage"
            return

        item.status = JobStatus.EXTRACTING
        item.progress = 40
        item.message = "Extracting & rendering…"

        # Extraction + rendering run in a worker process so several sources convert in parallel.
        result = await render_pool.run(
            convert_page_sync,
            html,
            url,
            item.title if item.title_locked else None,
            item.title,
            {
                "page_size": request.page_size.value,
                "font_size": request.font_size.value,
                "include_images": request.include_images,
                "include_links": request.include_links,
                "include_toc": request.include_toc,
                "include_code": request.include_code,
                "font_family": request.font_family.value,
                "theme": request.theme.value,
                "line_spacing": request.line_spacing.value,
            },
        )
        if result.get("error"):
            item.status = JobStatus.FAILED
            item.error = result["error"]
            return

        if not item.title_locked:
            item.title = result.get("title") or item.title
        filename = result["filename"]

        item.status = JobStatus.COMPLETED
        item.progress = 100
        item.message = "Ready"
        item.filename = filename

    except Exception as e:
        logger.error(f"Item processing failed: {e}", exc_info=True)
        item.status = JobStatus.FAILED
        item.error = "Unexpected error occurred."


async def _generate_collection_pdfs(col_id: str, request: CollectionGenerateRequest):
    """Background task to generate PDFs for all items in a collection."""
    col = collections.get(col_id)
    if not col:
        return
        
    col.status = JobStatus.GENERATING_PDF
    
    # Process several sources at once: fetching and extraction overlap, while the
    # PDF renderer itself serialises renders (see pdf_generator._RENDER_LOCK).
    todo = [item for item in col.items if item.status in [JobStatus.QUEUED, JobStatus.FAILED]]
    slots = asyncio.Semaphore(MAX_CONCURRENT_SOURCES)

    async def run(item: CollectionItem):
        async with slots:
            await _process_collection_item(item, request)

    await asyncio.gather(*(run(item) for item in todo))
            
    # Check if overall generation is complete
    any_failed = any(item.status == JobStatus.FAILED for item in col.items)
    all_done = all(item.status in [JobStatus.COMPLETED, JobStatus.FAILED] for item in col.items)
    
    if all_done:
        # We don't mark the whole collection as COMPLETED yet, because MERGING is a separate step
        # But we indicate ready for merge
        col.status = JobStatus.COMPLETED if not any_failed else JobStatus.FAILED
        col.error = "Some sources failed." if any_failed else None


@router.post("/{collection_id}/generate", response_model=CollectionResponse)
async def generate_collection(collection_id: str, request: CollectionGenerateRequest, background_tasks: BackgroundTasks):
    """Start generating individual PDFs for all URLs in the collection."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    col = collections[collection_id]
    
    if not col.items:
         return CollectionResponse(success=False, error="No URLs in collection.")

    # Reset statuses for any that failed or are queued
    for item in col.items:
         if item.status in [JobStatus.QUEUED, JobStatus.FAILED]:
              item.status = JobStatus.QUEUED
              item.progress = 0
              item.error = None
              
    col.status = JobStatus.QUEUED

    background_tasks.add_task(_generate_collection_pdfs, collection_id, request)
    return CollectionResponse(success=True, collection=col)


@router.post("/{collection_id}/retry/{url_id}", response_model=CollectionResponse)
async def retry_url(collection_id: str, url_id: str, request: CollectionGenerateRequest, background_tasks: BackgroundTasks):
    """Retry a specific failed URL."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    col = collections[collection_id]
    item = next((i for i in col.items if i.id == url_id), None)
    
    if not item:
        raise HTTPException(status_code=404, detail="URL not found in collection")

    item.status = JobStatus.QUEUED
    item.progress = 0
    item.error = None
    
    # Run the single item in background
    async def _retry_task():
        col.status = JobStatus.GENERATING_PDF
        await _process_collection_item(item, request)
        all_done = all(i.status in [JobStatus.COMPLETED, JobStatus.FAILED] for i in col.items)
        if all_done:
            any_failed = any(i.status == JobStatus.FAILED for i in col.items)
            col.status = JobStatus.COMPLETED if not any_failed else JobStatus.FAILED
            
    background_tasks.add_task(_retry_task)
    return CollectionResponse(success=True, collection=col)


@router.get("/{collection_id}/status", response_model=CollectionResponse)
async def get_collection_status(collection_id: str):
    """Get current status of a collection."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
    return CollectionResponse(success=True, collection=collections[collection_id])


@router.post("/{collection_id}/merge", response_model=CollectionResponse)
async def merge_collection(collection_id: str, request: CollectionMergeRequest):
    """Merge successfully generated PDFs into a single final PDF."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    col = collections[collection_id]
    
    # Prepare list of successfully generated items in their current order
    valid_items = [
        {"filename": item.filename, "title": item.title, "url": item.url}
        for item in col.items if item.status == JobStatus.COMPLETED and item.filename
    ]
    
    if not valid_items:
         return CollectionResponse(success=False, error="No successfully generated PDFs available to merge.")
         
    title = request.title or col.title
    
    filename, total_pages, size_mb = merge_pdfs(
         items=valid_items,
         title=title,
         add_cover_page=request.add_cover_page,
         add_source_separator=request.add_source_separator,
         generate_toc=request.generate_toc,
         theme=request.theme.value,
    )
    
    if not filename:
         return CollectionResponse(success=False, error="Failed to merge PDFs.")
         
    if request.author and request.author.strip():
        try:
            with pymupdf.open(get_output_dir() / filename) as merged:
                metadata = dict(merged.metadata or {})
                metadata["author"] = request.author.strip()
                merged.set_metadata(metadata)
                merged.saveIncr()
        except Exception as e:
            logger.warning(f"Could not set author metadata: {e}")

    col.title = title
    col.theme = request.theme.value
    col.final_pdf_filename = filename
    col.final_pdf_size_mb = size_mb
    col.total_pages = total_pages
    col.status = JobStatus.COMPLETED
    
    # Reset any previous edits if we merge again
    col.edited_pdf_filename = None
    col.edited_total_pages = None
    col.edited_size_mb = None
    _clear_export(col)

    return CollectionResponse(success=True, collection=col)


@router.post("/{collection_id}/edit-pages", response_model=CollectionResponse)
async def apply_page_edits(collection_id: str, request: EditPagesRequest):
    """Edit the final PDF to keep only specific pages (and rotate)."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    col = collections[collection_id]
    current_pdf = col.edited_pdf_filename or col.final_pdf_filename
    if not current_pdf:
         return CollectionResponse(success=False, error="Collection has not been merged yet.")
         
    from app.services.pdf_merger import edit_pdf_pages
    
    filename, total_pages, size_mb = edit_pdf_pages(
        current_pdf,
        request.keep_pages,
        request.rotations,
        request.rotations_by_position,
    )
    
    if not filename:
        return CollectionResponse(success=False, error="Failed to edit PDF pages.")

    _set_active_pdf(col, filename, total_pages, size_mb)
    return CollectionResponse(success=True, collection=col)


@router.post("/{collection_id}/edit-index", response_model=CollectionResponse)
async def apply_index_edits(collection_id: str, request: EditIndexRequest):
    """Apply automatic or manually defined clickable PDF bookmarks."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")

    col = collections[collection_id]
    current_pdf = col.edited_pdf_filename or col.final_pdf_filename
    if not current_pdf:
        return CollectionResponse(success=False, error="Collection has not been merged yet.")

    input_path = get_output_dir() / current_pdf
    if not input_path.exists():
        return CollectionResponse(success=False, error="The active PDF file is no longer available.")

    try:
        document = pymupdf.open(input_path)
        has_contents_page = len(document) > 0 and document[0].get_text().lstrip().startswith("Contents")
        if not request.enabled:
            entries = []
        elif request.automatic:
            entries = document.get_toc()
            if not entries:
                entries = [[1, item.title or f"Source {index + 1}", 1]
                           for index, item in enumerate(col.items)
                           if item.status == JobStatus.COMPLETED]
        else:
            entries = [[entry.level, entry.title.strip(), entry.page] for entry in request.entries]

        valid_entries = [entry for entry in entries if 1 <= entry[2] <= len(document)]
        if request.enabled and not valid_entries:
            document.close()
            return CollectionResponse(success=False, error="Add at least one valid index entry.")

        if not request.enabled:
            while len(document) > 0 and document[0].get_text().lstrip().startswith("Contents"):
                document.delete_page(0)
            document.set_toc([])
        elif not request.automatic:
            target_offset = 0 if has_contents_page else 1
            if has_contents_page:
                document.delete_page(0)
            contents_doc = create_contents_pdf(valid_entries, target_offset, theme=col.theme)
            document.insert_pdf(contents_doc, start_at=0)
            contents_doc.close()
            for contents_page_index, chunk_start in enumerate(range(0, len(valid_entries), 28)):
                page = document.load_page(contents_page_index)
                y = 122
                for level, _title, target_page in valid_entries[chunk_start:chunk_start + 28]:
                    indent = min(max(level - 1, 0), 2) * 18
                    page.insert_link({
                        "kind": pymupdf.LINK_GOTO,
                        "from": pymupdf.Rect(48 + indent, y - 15, 535, y + 7),
                        "page": target_page - 1 + target_offset,
                    })
                    y += 24 if level == 1 else 20
            document.set_toc([[level, title, page + target_offset] for level, title, page in valid_entries])
        else:
            document.set_toc(valid_entries)
        output_filename = f"indexed_{generate_job_id()}.pdf"
        output_path = get_output_dir() / output_filename
        document.save(output_path, garbage=3, deflate=True)
        page_count = len(document)
        document.close()

        _set_active_pdf(col, output_filename, page_count, output_path.stat().st_size / (1024 * 1024))
        return CollectionResponse(success=True, collection=col)
    except Exception as e:
        logger.error(f"Error applying PDF index: {e}", exc_info=True)
        return CollectionResponse(success=False, error="Failed to apply the PDF index.")


from fastapi.responses import Response

@router.get("/{collection_id}/thumbnails/{page_index}")
async def get_thumbnail(collection_id: str, page_index: int, zoom: float = 0.5):
    """Get a PNG thumbnail for a specific page of the final PDF."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    col = collections[collection_id]
    current_pdf = col.edited_pdf_filename or col.final_pdf_filename
    if not current_pdf:
         raise HTTPException(status_code=400, detail="Collection has not been merged yet.")
         
    from app.services.pdf_merger import get_pdf_thumbnail
    
    zoom = min(max(zoom, MIN_THUMBNAIL_ZOOM), MAX_THUMBNAIL_ZOOM)
    img_bytes = get_pdf_thumbnail(current_pdf, page_index, zoom=zoom)
    
    if not img_bytes:
         raise HTTPException(status_code=404, detail="Thumbnail could not be generated.")
         
    return Response(
        content=img_bytes,
        media_type="image/png",
        # The client busts this with ?v=<version> whenever the working PDF changes.
        headers={"Cache-Control": "private, max-age=600"},
    )


@router.get("/{collection_id}/download")
async def download_merged_pdf(
    collection_id: str,
    custom_filename: Optional[str] = None,
    inline: bool = False,
    working: bool = False,
):
    """Download the export (or edited/merged) PDF.
    inline=1 opens it in the browser; working=1 skips the export copy (used by the preview)."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    col = collections[collection_id]
    
    target_filename = col.edited_pdf_filename or col.final_pdf_filename
    if col.export_pdf_filename and not working:
        target_filename = col.export_pdf_filename

    if not target_filename:
        raise HTTPException(status_code=400, detail="Collection has not been merged yet")
         
    filepath = get_output_dir() / target_filename
    if not filepath.exists():
        raise HTTPException(status_code=404, detail="PDF file has expired or was deleted")

    if custom_filename and custom_filename.strip():
        safe_name = sanitize_filename(custom_filename.strip()) + ".pdf"
    else:
        safe_name = sanitize_filename(col.title) + ".pdf"
    disposition = "inline" if inline else "attachment"
    return FileResponse(
        path=str(filepath),
        filename=safe_name,
        media_type="application/pdf",
        headers={
            "Content-Disposition": f'{disposition}; filename="{safe_name}"',
            "Cache-Control": "no-store",
        },
    )


@router.post("/{collection_id}/download-pages")
async def download_selected_pages(collection_id: str, request: EditPagesRequest, custom_filename: Optional[str] = None):
    """Download only some pages (in the given order and rotation) as a separate PDF.
    The working PDF stays as it is."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
    col = collections[collection_id]
    current_pdf = col.edited_pdf_filename or col.final_pdf_filename
    if not current_pdf:
        raise HTTPException(status_code=400, detail="Collection has not been merged yet")

    from app.services.pdf_merger import extract_pages_pdf

    path = await asyncio.to_thread(extract_pages_pdf, current_pdf, request.keep_pages, request.rotations_by_position)
    if not path:
        raise HTTPException(status_code=400, detail="None of the selected pages could be found.")

    base = sanitize_filename((custom_filename or "").strip() or col.title)
    safe_name = f"{base} - {_describe_pages(request.keep_pages)}.pdf"
    return FileResponse(
        path=str(path),
        filename=safe_name,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"', "Cache-Control": "no-store"},
        background=BackgroundTask(path.unlink, missing_ok=True),
    )


def _describe_pages(pages: List[int]) -> str:
    """[0,1,2,6] -> 'pages 1-3, 7' (shortened when long)."""
    parts, start, prev = [], None, None
    for p in [p + 1 for p in pages]:
        if start is not None and p == prev + 1:
            prev = p
            continue
        if start is not None:
            parts.append(f"{start}-{prev}" if prev != start else str(start))
        start = prev = p
    if start is not None:
        parts.append(f"{start}-{prev}" if prev != start else str(start))
    text = ", ".join(parts)
    if len(text) > 40:
        return f"{len(pages)} pages"
    return ("page " if len(pages) == 1 else "pages ") + text


@router.post("/{collection_id}/finalize", response_model=CollectionResponse)
async def finalize_collection_pdf(collection_id: str, request: FinalizeRequest):
    """Build the export copy with page numbers, watermark, metadata and password."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")

    col = collections[collection_id]
    current_pdf = col.edited_pdf_filename or col.final_pdf_filename
    if not current_pdf:
        return CollectionResponse(success=False, error="Collection has not been merged yet.")

    password = (request.password or "").strip() or None
    watermark = (request.watermark or "").strip() or None
    author = (request.author or "").strip() or None
    if not (request.page_numbers or watermark or password or author or request.compress.value != "off"):
        _clear_export(col)
        return CollectionResponse(success=True, collection=col)

    from app.services.pdf_merger import finalize_pdf

    filename, size_mb = finalize_pdf(
        current_pdf,
        page_numbers=request.page_numbers,
        page_number_position=request.page_number_position.value,
        skip_first_page=request.skip_first_page,
        watermark=watermark,
        watermark_opacity=request.watermark_opacity,
        password=password,
        title=col.title,
        author=author,
        compress=request.compress.value,
    )
    if not filename:
        return CollectionResponse(success=False, error="Failed to apply export options.")

    col.export_pdf_filename = filename
    col.export_size_mb = size_mb
    col.export_protected = bool(password)
    return CollectionResponse(success=True, collection=col)


@router.get("/{collection_id}/urls/{url_id}/download")
async def download_individual_pdf(collection_id: str, url_id: str):
    """Download an individual URL's PDF."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    col = collections[collection_id]
    item = next((i for i in col.items if i.id == url_id), None)
    
    if not item or not item.filename:
         raise HTTPException(status_code=400, detail="PDF not ready for this URL")
         
    filepath = get_output_dir() / item.filename
    if not filepath.exists():
        raise HTTPException(status_code=404, detail="PDF file has expired or was deleted")

    safe_name = sanitize_filename(item.title) + ".pdf"
    return FileResponse(
        path=str(filepath),
        filename=safe_name,
        media_type="application/pdf",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )

@router.post("/{collection_id}/insert-file", response_model=CollectionResponse)
async def insert_file_into_collection_pdf(
    collection_id: str,
    position: str = Form(...),
    page_index: int = Form(0),
    file: Optional[UploadFile] = File(None),
    url: Optional[str] = Form(None),
):
    """Insert a PDF, image, or fetched webpage into the active PDF."""
    if collection_id not in collections:
        raise HTTPException(status_code=404, detail="Collection not found")
        
    col = collections[collection_id]
    current_pdf = col.edited_pdf_filename or col.final_pdf_filename
    
    if not current_pdf:
        return CollectionResponse(success=False, error="No active PDF to insert into.")
        
    if bool(file) == bool(url):
        return CollectionResponse(success=False, error="Provide exactly one file or webpage link.")

    insert_path: Path
    temporary_insert_path = False
    if url:
        normalized_url = normalize_url(url)
        is_safe, security_error = validate_url_security(normalized_url)
        if not is_safe:
            return CollectionResponse(success=False, error=security_error)
        html, fetch_error, _ = await fetch_webpage(normalized_url)
        if not html:
            return CollectionResponse(success=False, error=fetch_error or "Unable to fetch webpage.")
        content = await extract_content(html, normalized_url)
        if not content.html_content or content.quality_score < 10:
            return CollectionResponse(success=False, error="No meaningful content was found at this link.")
        generated_filename = await generate_pdf(
            content=content,
            title=content.title or normalized_url,
            include_images=True,
            include_links=True,
            include_toc=True,
            include_code=True,
            page_size="A4",
            font_size="medium",
            font_family="system",
        )
        if not generated_filename:
            return CollectionResponse(success=False, error="Failed to generate PDF from the link.")
        insert_path = get_output_dir() / generated_filename
    else:
        original_name = file.filename or "inserted-file"
        extension = Path(original_name).suffix.lower()
        if extension not in SUPPORTED_UPLOAD_EXTENSIONS:
            return CollectionResponse(success=False, error="Only PDF, PNG, JPG, JPEG, and WEBP files are supported.")

        safe_filename = f"insert_{generate_job_id()}_{sanitize_filename(Path(original_name).stem)}{extension}"
        insert_path = get_output_dir() / safe_filename
        temporary_insert_path = True
        try:
            if not _save_upload(file, insert_path):
                return CollectionResponse(success=False, error=f"File is larger than {MAX_UPLOAD_SIZE_MB:g} MB.")
        except Exception as e:
            logger.error(f"Failed to save inserted file: {e}")
            return CollectionResponse(success=False, error="Failed to save uploaded file.")
        
    from app.services.pdf_merger import insert_file_into_pdf
    
    new_filename, total_pages, size_mb = insert_file_into_pdf(current_pdf, insert_path, position, page_index)
    
    if temporary_insert_path:
        insert_path.unlink(missing_ok=True)

    if not new_filename:
        return CollectionResponse(success=False, error="Failed to merge inserted file.")

    _set_active_pdf(col, new_filename, total_pages, size_mb)
    
    return CollectionResponse(success=True, collection=col)
