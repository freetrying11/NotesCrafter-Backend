from __future__ import annotations

from pathlib import Path

from .pdf_utils import _import_fitz


def insert_blank_pages_after_each(src_pdf: Path, dst_pdf: Path, x: int) -> int:
    """Insert x blank pages after each page in src_pdf.

    - Blank pages match the width/height of the source page.
    - Blank background is white.
    - Returns output page count.
    """
    if x < 0:
        raise ValueError("x must be >= 0")

    fitz = _import_fitz()

    src = fitz.open(str(src_pdf))
    out = fitz.open()
    try:
        for i in range(src.page_count):
            sp = src.load_page(i)
            rect = sp.rect

            # Copy original page into out
            dp = out.new_page(width=rect.width, height=rect.height)
            dp.show_pdf_page(rect, src, i)

            # Insert x blank pages
            for _ in range(x):
                bp = out.new_page(width=rect.width, height=rect.height)
                # Fill white explicitly (safety)
                bp.draw_rect(bp.rect, color=(1, 1, 1), fill=(1, 1, 1))

        out.save(str(dst_pdf), deflate=True)
        return out.page_count
    finally:
        out.close()
        src.close()
