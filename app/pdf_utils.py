from __future__ import annotations

from pathlib import Path

def _import_fitz():
    try:
        import fitz  # type: ignore
    except Exception as e:  # pragma: no cover
        # On Windows, this commonly fails if the MSVC runtime is missing.
        raise RuntimeError(
            "PyMuPDF (fitz) failed to import. On Windows install Microsoft Visual C++ 2015-2022 Redistributable (x64). "
            "Then reinstall pymupdf inside your venv. Original error: "
            + str(e)
        ) from e
    return fitz


def invert_pdf_colors_raster(src_pdf: Path, dst_pdf: Path, progress_cb=None) -> int:
    """Create an inverted-color PDF by rasterizing each page (always works).

    This produces an image-based PDF (text is no longer selectable).
    """
    fitz = _import_fitz()
    src = fitz.open(str(src_pdf))
    out = fitz.open()
    try:
        total = max(1, src.page_count)
        for i in range(src.page_count):
            if progress_cb:
                progress_cb(int((i / total) * 100))
            page = src.load_page(i)
            rect = page.rect

            pix = page.get_pixmap(alpha=False)
            pix.invert_irect(pix.irect)

            new_page = out.new_page(width=rect.width, height=rect.height)
            new_page.insert_image(rect, pixmap=pix)

        if progress_cb:
            progress_cb(99)
        out.save(str(dst_pdf), deflate=True)
        if progress_cb:
            progress_cb(100)
        return out.page_count
    finally:
        out.close()
        src.close()


def invert_pdf_colors_blendmode(src_pdf: Path, dst_pdf: Path) -> int:
    """Invert colors using a PDF blend-mode overlay (keeps text selectable).

    Technique:
    - Append a content stream that paints a WHITE rectangle over the page using
      blend mode Difference. White (1,1,1) in Difference effectively inverts.

    Notes:
    - This is the best option for apps like Samsung Notes to potentially
      "flip back" because the underlying PDF content remains intact.
    - Some PDF renderers may not fully support blend modes; in that case use
      invert_pdf_colors_raster.
    """
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import (
        ArrayObject,
        DecodedStreamObject,
        DictionaryObject,
        IndirectObject,
        NameObject,
    )

    reader = PdfReader(str(src_pdf))
    writer = PdfWriter()

    # Create one ExtGState with /BM /Difference
    gs = DictionaryObject()
    gs[NameObject("/Type")] = NameObject("/ExtGState")
    gs[NameObject("/BM")] = NameObject("/Difference")

    gs_ref = writer._add_object(gs)  # pypdf internal but stable enough for this use

    for page in reader.pages:
        # Ensure resources + ExtGState
        res = page.get("/Resources")
        if res is None:
            res = DictionaryObject()
            page[NameObject("/Resources")] = res

        ext = res.get("/ExtGState")
        if ext is None:
            ext = DictionaryObject()
            res[NameObject("/ExtGState")] = ext

        # Add a named graphics state
        ext[NameObject("/GSINV")] = gs_ref

        # Page rectangle
        mb = page.mediabox
        x0 = float(mb.left)
        y0 = float(mb.bottom)
        w = float(mb.width)
        h = float(mb.height)

        overlay = f"q /GSINV gs 1 1 1 rg {x0} {y0} {w} {h} re f Q\n"

        stream = DecodedStreamObject()
        stream.set_data(overlay.encode("utf-8"))
        overlay_ref = writer._add_object(stream)

        # Append to /Contents
        contents = page.get("/Contents")
        if contents is None:
            page[NameObject("/Contents")] = overlay_ref
        else:
            # pypdf requires PdfObject values (ArrayObject/IndirectObject/etc.),
            # not raw Python lists.
            if isinstance(contents, ArrayObject):
                contents.append(overlay_ref)
                page[NameObject("/Contents")] = contents
            else:
                # Some PDFs store a single stream reference; wrap into an ArrayObject.
                arr = ArrayObject()
                arr.append(contents)  # already a PdfObject (often IndirectObject)
                arr.append(overlay_ref)
                page[NameObject("/Contents")] = arr

        writer.add_page(page)

    with dst_pdf.open("wb") as f:
        writer.write(f)

    return len(writer.pages)


def invert_pdf_colors(src_pdf: Path, dst_pdf: Path, mode: str = "blend", progress_cb=None) -> int:
    """Invert colors with selectable-text preservation when possible.

    mode:
      - blend: preferred (keeps PDF editable), uses blend-mode overlay
      - raster: fallback (always works, but flattens to images)
    """
    if mode == "blend":
        if progress_cb:
            progress_cb(100)
        return invert_pdf_colors_blendmode(src_pdf, dst_pdf)
    if mode == "raster":
        return invert_pdf_colors_raster(src_pdf, dst_pdf, progress_cb=progress_cb)
    raise ValueError("mode must be blend or raster")


def render_page_png(src_pdf: Path, page_index: int, zoom: float = 1.2) -> bytes:
    """Render a single PDF page as PNG bytes."""
    fitz = _import_fitz()
    doc = fitz.open(str(src_pdf))
    try:
        if page_index < 0 or page_index >= doc.page_count:
            raise IndexError("page_index out of range")
        page = doc.load_page(page_index)
        mat = fitz.Matrix(zoom, zoom)
        pix = page.get_pixmap(matrix=mat, alpha=False)
        return pix.tobytes("png")
    finally:
        doc.close()
