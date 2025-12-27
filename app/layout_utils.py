from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from .pdf_utils import _import_fitz


MM_TO_PT = 72.0 / 25.4


def mm_to_pt(mm: float) -> float:
    return float(mm) * MM_TO_PT


@dataclass(frozen=True)
class MarginsMm:
    left: float
    right: float
    top: float
    bottom: float


A4_WIDTH_PT = 595.276
A4_HEIGHT_PT = 841.890


def generate_nup_pdf(
    src_pdf: Path,
    dst_pdf: Path,
    cols: int,
    rows: int,
    margins_mm: MarginsMm,
    orientation: str = "portrait",
) -> int:
    """Generate an N-up PDF on A4 pages.

    UI semantics:
    - cols: vertical count (down)
    - rows: horizontal count (across)

    Returns output page count.
    """
    if cols <= 0 or rows <= 0:
        raise ValueError("cols and rows must be > 0")
    if orientation not in {"portrait", "landscape"}:
        raise ValueError("orientation must be portrait or landscape")

    fitz = _import_fitz()

    src = fitz.open(str(src_pdf))
    out = fitz.open()
    try:
        if src.page_count == 0:
            raise ValueError("Source PDF has no pages")

        out_w = A4_WIDTH_PT if orientation == "portrait" else A4_HEIGHT_PT
        out_h = A4_HEIGHT_PT if orientation == "portrait" else A4_WIDTH_PT
        page_rect = fitz.Rect(0, 0, out_w, out_h)

        left = mm_to_pt(margins_mm.left)
        right = mm_to_pt(margins_mm.right)
        top = mm_to_pt(margins_mm.top)
        bottom = mm_to_pt(margins_mm.bottom)

        usable_w = page_rect.width - left - right
        usable_h = page_rect.height - top - bottom
        if usable_w <= 1 or usable_h <= 1:
            raise ValueError("Margins are too large for the page")

        cell_w = usable_w / rows
        cell_h = usable_h / cols

        per_out = cols * rows
        out_pages = (src.page_count + per_out - 1) // per_out

        for out_idx in range(out_pages):
            out_page = out.new_page(width=page_rect.width, height=page_rect.height)
            start = out_idx * per_out
            end = min(src.page_count, start + per_out)

            for local, src_index in enumerate(range(start, end)):
                vertical_index = local // rows
                horizontal_index = local % rows

                x0 = left + horizontal_index * cell_w
                y0 = top + vertical_index * cell_h
                x1 = x0 + cell_w
                y1 = y0 + cell_h
                dest = fitz.Rect(x0, y0, x1, y1)

                out_page.show_pdf_page(dest, src, src_index)

        out.save(str(dst_pdf), deflate=True)
        return out.page_count
    finally:
        out.close()
        src.close()


def render_nup_preview_png(
    src_pdf: Path,
    cols: int,
    rows: int,
    margins_mm: MarginsMm,
    orientation: str = "portrait",  # portrait | landscape
    out_width_px: int = 1200,
) -> bytes:
    """Render a PNG preview of the first output page for an N-up layout.

    Strategy:
    - Create a 1-page output PDF in memory (same size as first source page).
    - Place up to (cols*rows) source pages into a grid inside the margins.
    - Render that output page to PNG.

    Notes:
    - For preview we only generate 1 output page.
    - Page sizes are kept to the first page size.
    """
    if cols <= 0 or rows <= 0:
        raise ValueError("cols and rows must be > 0")

    fitz = _import_fitz()

    src = fitz.open(str(src_pdf))
    try:
        if src.page_count == 0:
            raise ValueError("Source PDF has no pages")

        # For Step 6 we always preview on an A4 page.
        if orientation not in {"portrait", "landscape"}:
            raise ValueError("orientation must be portrait or landscape")

        out_w = A4_WIDTH_PT if orientation == "portrait" else A4_HEIGHT_PT
        out_h = A4_HEIGHT_PT if orientation == "portrait" else A4_WIDTH_PT

        page_rect = fitz.Rect(0, 0, out_w, out_h)

        out_doc = fitz.open()
        try:
            out_page = out_doc.new_page(width=page_rect.width, height=page_rect.height)

            left = mm_to_pt(margins_mm.left)
            right = mm_to_pt(margins_mm.right)
            top = mm_to_pt(margins_mm.top)
            bottom = mm_to_pt(margins_mm.bottom)

            usable_w = page_rect.width - left - right
            usable_h = page_rect.height - top - bottom
            if usable_w <= 1 or usable_h <= 1:
                raise ValueError("Margins are too large for the page")

            # UI semantics:
            # - columns = vertical count (down the page)
            # - rows = horizontal count (across the page)
            cell_w = usable_w / rows
            cell_h = usable_h / cols

            max_items = cols * rows
            for idx in range(min(src.page_count, max_items)):
                vertical_index = idx // rows
                horizontal_index = idx % rows
                x0 = left + horizontal_index * cell_w
                y0 = top + vertical_index * cell_h
                x1 = x0 + cell_w
                y1 = y0 + cell_h
                dest = fitz.Rect(x0, y0, x1, y1)

                # Place the source page scaled into the cell
                out_page.show_pdf_page(dest, src, idx)

            # Render to PNG at roughly out_width_px
            zoom = out_width_px / page_rect.width
            mat = fitz.Matrix(zoom, zoom)
            pix = out_page.get_pixmap(matrix=mat, alpha=False)
            return pix.tobytes("png")
        finally:
            out_doc.close()
    finally:
        src.close()
