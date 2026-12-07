"""
Page2PDF — PDF Generator
Generates professionally formatted PDFs using WeasyPrint.
"""

import os
import asyncio
import logging
import threading
from datetime import datetime
from typing import Optional, List, Dict
from pathlib import Path

from app.models.schemas import ExtractedContent, PageSize, FontSize
from app.services.code_processor import process_code_blocks
from app.services.image_processor import download_and_embed_images
from app.services.cleaner import clean_html
from app.utils.file_utils import get_output_dir, generate_unique_filename

logger = logging.getLogger(__name__)

# Font size mappings
FONT_SIZES = {
    "small": {"body": "13px", "h1": "26px", "h2": "22px", "h3": "18px", "code": "12px"},
    "medium": {"body": "15px", "h1": "30px", "h2": "24px", "h3": "20px", "code": "13px"},
    "large": {"body": "17px", "h1": "34px", "h2": "28px", "h3": "22px", "code": "14px"},
}

# Page size dimensions
PAGE_SIZES = {
    "A4": {"width": "210mm", "height": "297mm"},
    "Letter": {"width": "8.5in", "height": "11in"},
}


# WeasyPrint is not guaranteed to be thread-safe and rendering is memory-hungry,
# so renders run one at a time in a worker thread (fetching/extraction still overlap).
_RENDER_LOCK = threading.Lock()


def _render_pdf_bytes(html: str) -> bytes:
    from weasyprint import HTML
    with _RENDER_LOCK:
        return HTML(string=html).write_pdf(presentational_hints=True)


LINE_HEIGHTS = {"compact": 1.5, "normal": 1.8, "relaxed": 2.05}

# Colour overrides appended after the template's own styles (same selectors, later wins).
_THEME_CSS = {
    "sepia": """
        @page { background: #f6efdf; }
        body { color: #3b3024; }
        .document-title, h1, h2, h3, h4, h5, h6, dt, .toc-title { color: #2b2118; }
        h2 { color: #7a4314; }
        h3 { color: #5c3a1a; }
        .document-header, .toc-title { border-color: #8a4b0f; }
        .document-meta, .meta-item, .meta-label, figcaption { color: #7d6b55; }
        a, .source-link, .toc-link { color: #8a4b0f; border-bottom-color: #8a4b0f; }
        .toc-section, blockquote, tr:nth-child(even), thead, th { background: #efe4cc; color: #3b3024; }
        p code, li code, td code, span code { background: #ecdfc3; color: #9a3412; }
        table, th, td, hr, blockquote { border-color: #dccdaf; }
    """,
    "dark": """
        @page { background: #16161e; }
        body { color: #d5d8e2; }
        .document-title, h1, h4, h5, h6, dt, .toc-title, .toc-text { color: #f1f2f7; }
        h2 { color: #a5b4fc; }
        h3 { color: #c7d2fe; }
        .document-meta, .meta-item, .meta-label, figcaption { color: #9aa0b4; }
        a, .source-link, .toc-link { color: #8ab4ff; border-bottom-color: #8ab4ff; }
        .document-header { border-color: #2c2e3c; }
        .toc-section, blockquote, tr:nth-child(even), thead, th { background: #20212c; color: #d5d8e2; }
        td { color: #d5d8e2; }
        p code, li code, td code, span code { background: #262838; color: #fda4af; }
        table, th, td, hr, blockquote { border-color: #34364a; }
        img { background: #ffffff; }
        .highlight { background: #4a3b10; color: #fde68a; }
    """,
}


def _reading_css(theme: str = "light", line_spacing: str = "normal") -> str:
    """Extra CSS for the reading theme and line spacing; empty for the defaults."""
    parts = []
    if theme in _THEME_CSS:
        parts.append(_THEME_CSS[theme])
    if line_spacing in LINE_HEIGHTS and line_spacing != "normal":
        lh = LINE_HEIGHTS[line_spacing]
        parts.append(f"body, body p, body li {{ line-height: {lh}; }}")
    if not parts:
        return ""
    return "<style>/* reading options */" + "\n".join(parts) + "</style>"


def _generate_toc_html(headings: List[Dict]) -> str:
    """Generate a Table of Contents HTML section."""
    if not headings:
        return ""

    toc_items = []
    for i, h in enumerate(headings):
        level = h.get("level", 2)
        text = h.get("text", "")
        heading_id = h.get("id", f"heading-{i}")
        indent = (level - 1) * 24

        toc_items.append(
            f'<div class="toc-item" style="padding-left: {indent}px;">'
            f'<a href="#{heading_id}" class="toc-link">'
            f'<span class="toc-text">{text}</span>'
            f'<span class="toc-dots"></span>'
            f'</a></div>'
        )

    return f"""
    <div class="toc-section">
        <h2 class="toc-title">Table of Contents</h2>
        <div class="toc-content">
            {''.join(toc_items)}
        </div>
    </div>
    <div class="page-break"></div>
    """


def _add_heading_ids(html_content: str, headings: List[Dict]) -> str:
    """Add IDs to headings for TOC linking."""
    from bs4 import BeautifulSoup
    import re

    soup = BeautifulSoup(html_content, "html.parser")

    heading_idx = 0
    for tag in soup.find_all(re.compile(r'^h[1-6]$')):
        text = tag.get_text(strip=True)
        # Find matching heading
        for h in headings:
            if h.get("text") == text and "used" not in h:
                tag["id"] = h.get("id", f"heading-{heading_idx}")
                h["used"] = True
                break
        heading_idx += 1

    return str(soup)


def _build_pdf_html(
    content: ExtractedContent,
    title: Optional[str] = None,
    author: Optional[str] = None,
    page_size: str = "A4",
    font_size: str = "medium",
    include_images: bool = True,
    include_links: bool = True,
    include_toc: bool = True,
    include_code: bool = True,
    font_family: str = "system",
    theme: str = "light",
    line_spacing: str = "normal",
) -> str:
    """Build the complete HTML document for PDF generation."""

    # Use provided title or extracted title
    doc_title = title or content.title or "Untitled Document"
    doc_author = author or content.author or ""
    doc_date = content.date or ""
    source_url = content.source_url
    generation_date = datetime.now().strftime("%d %B %Y, %I:%M %p")

    # Get font sizes
    fonts = FONT_SIZES.get(font_size, FONT_SIZES["medium"])
    page = PAGE_SIZES.get(page_size, PAGE_SIZES["A4"])

    # Clean content
    html_body = clean_html(
        content.html_content,
        include_images=include_images,
        include_links=include_links,
        include_code=include_code,
    )

    # Process code blocks with syntax highlighting
    if include_code:
        html_body = process_code_blocks(html_body)

    # Add heading IDs for TOC
    if include_toc and content.headings:
        html_body = _add_heading_ids(html_body, content.headings)

    # Generate TOC
    toc_html = ""
    if include_toc and content.headings and len(content.headings) >= 2:
        toc_html = _generate_toc_html(content.headings)

    # Build metadata section
    meta_parts = []
    if source_url:
        if include_links:
            meta_parts.append(f'<div class="meta-item"><span class="meta-label">Source:</span> <a href="{source_url}" class="source-link">{source_url}</a></div>')
        else:
            meta_parts.append(f'<div class="meta-item"><span class="meta-label">Source:</span> {source_url}</div>')
    if doc_author:
        meta_parts.append(f'<div class="meta-item"><span class="meta-label">Author:</span> {doc_author}</div>')
    if doc_date:
        meta_parts.append(f'<div class="meta-item"><span class="meta-label">Published:</span> {doc_date}</div>')
    meta_parts.append(f'<div class="meta-item"><span class="meta-label">Generated:</span> {generation_date}</div>')
    meta_html = "\n".join(meta_parts)

    # Load the PDF template
    template_path = Path(__file__).parent.parent / "templates" / "pdf_template.html"
    if template_path.exists():
        template = template_path.read_text(encoding="utf-8")
    else:
        template = _get_default_template()

    font_stacks = {
        "system": "-apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Helvetica, Arial, sans-serif",
        "sans-serif": "'Inter', 'Roboto', 'Helvetica Neue', Arial, sans-serif",
        "serif": "Georgia, 'Times New Roman', Times, serif",
        "monospace": "'Fira Code', 'Consolas', 'Courier New', Courier, monospace"
    }
    font_stack = font_stacks.get(font_family, font_stacks["system"])

    # Fill template
    html = template.replace("{{TITLE}}", doc_title)
    html = html.replace("{{META_HTML}}", meta_html)
    html = html.replace("{{TOC_HTML}}", toc_html)
    html = html.replace("{{CONTENT}}", html_body)
    html = html.replace("{{PAGE_WIDTH}}", page["width"])
    html = html.replace("{{PAGE_HEIGHT}}", page["height"])
    html = html.replace("{{FONT_FAMILY_BODY}}", font_stack)
    html = html.replace("{{FONT_SIZE_BODY}}", fonts["body"])
    html = html.replace("{{FONT_SIZE_H1}}", fonts["h1"])
    html = html.replace("{{FONT_SIZE_H2}}", fonts["h2"])
    html = html.replace("{{FONT_SIZE_H3}}", fonts["h3"])
    html = html.replace("{{FONT_SIZE_CODE}}", fonts["code"])
    html = html.replace("{{SOURCE_URL}}", source_url or "")
    html = html.replace("{{GENERATION_DATE}}", generation_date)

    reading_css = _reading_css(theme, line_spacing)
    if reading_css:
        html = html.replace("</head>", reading_css + "</head>", 1)

    return html


async def generate_pdf(
    content: ExtractedContent,
    title: Optional[str] = None,
    author: Optional[str] = None,
    page_size: str = "A4",
    font_size: str = "medium",
    include_images: bool = True,
    include_links: bool = True,
    include_toc: bool = True,
    include_code: bool = True,
    font_family: str = "system",
    theme: str = "light",
    line_spacing: str = "normal",
) -> Optional[str]:
    """
    Generate a PDF from extracted content.
    Returns the filename of the generated PDF, or None on failure.
    """
    try:
        # Download and embed images
        if include_images:
            logger.info("Downloading and embedding images...")
            content.html_content = await download_and_embed_images(
                content.html_content,
                content.source_url,
            )

        # Build the full HTML document
        logger.info("Building PDF HTML...")
        html = await asyncio.to_thread(
            _build_pdf_html,
            content=content,
            title=title,
            author=author,
            page_size=page_size,
            font_size=font_size,
            include_images=include_images,
            include_links=include_links,
            include_toc=include_toc,
            include_code=include_code,
            font_family=font_family,
            theme=theme,
            line_spacing=line_spacing,
        )

        # Generate filename
        filename = generate_unique_filename()
        output_path = get_output_dir() / filename

        # Generate PDF with WeasyPrint
        logger.info(f"Generating PDF: {filename}")
        pdf = await asyncio.to_thread(_render_pdf_bytes, html)

        # Write to file
        output_path.write_bytes(pdf)

        if include_toc and content.headings:
            await asyncio.to_thread(_add_pdf_heading_bookmarks, output_path, content.headings)

        file_size_mb = len(pdf) / (1024 * 1024)
        logger.info(f"PDF generated: {filename} ({file_size_mb:.2f} MB)")

        return filename

    except Exception as e:
        logger.error(f"PDF generation failed: {e}", exc_info=True)
        return None


def convert_page_sync(html: str, url: str, title: Optional[str], fallback_title: Optional[str], options: dict) -> dict:
    """
    Whole conversion of one fetched page, for running in a worker process:
    extract the article, embed its images and render the PDF.
    Returns {"filename", "title"} or {"error"}.
    """
    from app.services.extractor import extract_content_sync

    content = extract_content_sync(html, url)
    if not content.html_content or content.quality_score < 10:
        return {"error": "No meaningful article content was found on this page."}
    pdf_title = title or content.title or fallback_title
    filename = asyncio.run(generate_pdf(content=content, title=pdf_title, **options))
    if not filename:
        return {"error": "PDF generation failed."}
    return {"filename": filename, "title": content.title}


def _add_pdf_heading_bookmarks(pdf_path: Path, headings: List[Dict]) -> None:
    """Map extracted HTML headings to their rendered PDF pages."""
    import pymupdf

    document = pymupdf.open(pdf_path)
    bookmarks = []
    last_page = -1
    for heading in headings:
        title = " ".join(str(heading.get("text", "")).split())
        if not title:
            continue
        page_number = None
        for page_index in range(max(last_page, 0), len(document)):
            if document.load_page(page_index).search_for(title):
                page_number = page_index + 1
                break
        if page_number is None:
            continue
        level = max(1, min(int(heading.get("level", 1)), 3))
        bookmarks.append([level, title, page_number])
        last_page = page_number - 1

    if bookmarks:
        existing_toc = document.get_toc()
        if (
            existing_toc
            and existing_toc[0][1].strip() == bookmarks[0][1].strip()
            and existing_toc[0][2] == bookmarks[0][2]
        ):
            bookmarks = [existing_toc[0]] + bookmarks[1:]

        normalized_bookmarks = []
        previous_level = 0
        for level, title, page_number in bookmarks:
            normalized_level = min(max(1, level), previous_level + 1)
            normalized_bookmarks.append([normalized_level, title, page_number])
            previous_level = normalized_level
        bookmarks = normalized_bookmarks
        reset_path = pdf_path.with_suffix(".reset.pdf")
        document.set_toc([])
        document.save(reset_path, garbage=3, deflate=True)
        document.close()
        reset_document = pymupdf.open(reset_path)
        reset_document.set_toc(bookmarks)
        indexed_path = pdf_path.with_suffix(".indexed.pdf")
        reset_document.save(indexed_path, garbage=3, deflate=True)
        reset_document.close()
        reset_path.replace(pdf_path)
        indexed_path.replace(pdf_path)
        final_document = pymupdf.open(pdf_path)
        unique_toc = []
        for entry in final_document.get_toc():
            if entry not in unique_toc:
                unique_toc.append(entry)
        final_document.set_toc(unique_toc)
        final_document.save(indexed_path, garbage=3, deflate=True)
        final_document.close()
        indexed_path.replace(pdf_path)
    else:
        document.close()


def _get_default_template() -> str:
    """Return the default PDF template as a fallback."""
    return """<!DOCTYPE html>
<html lang="en">
<head>
    <meta charset="UTF-8">
    <title>{{TITLE}}</title>
    <style>
        @page {
            size: {{PAGE_WIDTH}} {{PAGE_HEIGHT}};
            margin: 25mm 20mm 25mm 20mm;
            @top-center {
                content: "Page2PDF";
                font-size: 9px;
                color: #94a3b8;
            }
            @bottom-center {
                content: counter(page) " / " counter(pages);
                font-size: 9px;
                color: #94a3b8;
            }
        }
        body {
            font-family: {{FONT_FAMILY_BODY}};
            font-size: {{FONT_SIZE_BODY}};
            line-height: 1.8;
            color: #1e293b;
        }
        h1, h2, h3, h4, h5, h6 {
            font-family: 'Helvetica Neue', 'Arial', sans-serif;
            color: #0f172a;
            margin-top: 1.5em;
            margin-bottom: 0.5em;
        }
        pre {
            background: #1e1e2e;
            color: #cdd6f4;
            padding: 16px;
            border-radius: 8px;
            font-size: {{FONT_SIZE_CODE}};
            overflow-x: auto;
            white-space: pre;
            border-left: 4px solid #89b4fa;
            page-break-inside: avoid;
        }
        code {
            font-family: 'Consolas', monospace;
        }
        .page-break { page-break-after: always; }
        table { width: 100%; border-collapse: collapse; margin: 1em 0; }
        th, td { padding: 8px 12px; border: 1px solid #cbd5e1; text-align: left; }
        th { background: #f1f5f9; font-weight: bold; }
        img { max-width: 100%; height: auto; }
        a { color: #2563eb; }
    </style>
</head>
<body>
    <h1>{{TITLE}}</h1>
    {{META_HTML}}
    {{TOC_HTML}}
    {{CONTENT}}
</body>
</html>"""
