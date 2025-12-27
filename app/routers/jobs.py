from __future__ import annotations

import os
import re
import uuid
import threading
from datetime import datetime
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, File, HTTPException, UploadFile
from pydantic import BaseModel, Field
from pypdf import PdfReader, PdfWriter

from fastapi.responses import FileResponse, Response

from ..pdf_utils import invert_pdf_colors, render_page_png
from ..blank_utils import insert_blank_pages_after_each
from ..layout_utils import MarginsMm, generate_nup_pdf, render_nup_preview_png


router = APIRouter(prefix="/jobs", tags=["jobs"])

# In-memory progress tracking for Step 3 inversion
_INVERT_PROGRESS: dict[str, dict[str, object]] = {}
_INVERT_LOCK = threading.Lock()


DATA_DIR = Path(os.environ.get("NOTESCRAFTER_DATA_DIR", "data")).resolve()
JOBS_DIR = DATA_DIR / "jobs"


def _safe_filename(name: str) -> str:
    # Keep it simple: replace anything weird with underscore.
    name = Path(name).name
    return re.sub(r"[^A-Za-z0-9._-]", "_", name)


def _job_dir(job_id: str) -> Path:
    return JOBS_DIR / job_id


def _job_file(job_id: str) -> Path:
    return _job_dir(job_id) / "job.json"


@dataclass
class JobFile:
    id: str
    original_name: str
    stored_name: str
    pages: int


@dataclass
class JobState:
    job_id: str
    files: list[JobFile]
    order: list[str]  # list of file IDs


def _load_job(job_id: str) -> JobState:
    jf = _job_file(job_id)
    if not jf.exists():
        raise HTTPException(status_code=404, detail="Job not found")
    data: dict[str, Any] = __import__("json").loads(jf.read_text(encoding="utf-8"))
    files = [JobFile(**f) for f in data.get("files", [])]
    return JobState(job_id=data["job_id"], files=files, order=data.get("order", []))


def _invalidate_outputs(job_id: str) -> None:
    # Any time the input set/order changes, downstream artifacts become invalid.
    for name in [
        "merged.pdf",
        "inverted.pdf",
        "blanked.pdf",
        "final.pdf",
    ]:
        (_job_dir(job_id) / name).unlink(missing_ok=True)


def _save_job(state: JobState) -> None:
    d = {
        "job_id": state.job_id,
        "files": [asdict(f) for f in state.files],
        "order": state.order,
    }
    jf = _job_file(state.job_id)
    jf.parent.mkdir(parents=True, exist_ok=True)
    jf.write_text(__import__("json").dumps(d, indent=2), encoding="utf-8")


class CreateJobResponse(BaseModel):
    job_id: str


class JobFileOut(BaseModel):
    id: str
    name: str
    pages: int


class ListFilesResponse(BaseModel):
    files: list[JobFileOut]


class DeleteFileResponse(BaseModel):
    files: list[JobFileOut]
    order: list[str]


class SetOrderRequest(BaseModel):
    order: list[str] = Field(..., description="Ordered list of file IDs")


class SetOrderResponse(BaseModel):
    order: list[str]


class MergeResponse(BaseModel):
    merged_pages: int
    merged_pdf_url: str


class InvertRequest(BaseModel):
    invert: bool = Field(True, description="If true, invert colors black↔white")
    mode: str = Field(
        "blend",
        description="Invert mode: blend (keeps text selectable) or raster (image-based)",
    )


class InvertResponse(BaseModel):
    invert: bool
    pdf_url: str


class InvertStartResponse(BaseModel):
    status: str


class InvertStatusResponse(BaseModel):
    status: str
    percent: int
    invert: bool
    current_page: int | None = None
    total_pages: int | None = None
    pdf_url: str | None = None
    error: str | None = None


class PreviewResponse(BaseModel):
    image_url: str


class InsertBlanksRequest(BaseModel):
    blank_after_each_page: int = Field(1, ge=0, le=20, description="Insert X blank pages after each page")


class InsertBlanksResponse(BaseModel):
    blank_after_each_page: int
    output_pages: int
    pdf_url: str


class LayoutPreviewRequest(BaseModel):
    cols: int = Field(..., ge=1, le=10)
    rows: int = Field(..., ge=1, le=10)
    orientation: str = Field("portrait", description="portrait or landscape")
    margins_mm: dict[str, float] = Field(
        ..., description="{left,right,top,bottom} in millimeters"
    )


class LayoutPreviewResponse(BaseModel):
    stage: str


class GenerateFinalRequest(BaseModel):
    cols: int = Field(..., ge=1, le=10)
    rows: int = Field(..., ge=1, le=10)
    orientation: str = Field("portrait", description="portrait or landscape")
    margins_mm: dict[str, float] = Field(...)


class GenerateFinalResponse(BaseModel):
    output_pages: int
    pdf_url: str


class FinalMetaResponse(BaseModel):
    pages: int
    file_size_bytes: int


@router.post("", response_model=CreateJobResponse)
def create_job() -> CreateJobResponse:
    job_id = uuid.uuid4().hex
    state = JobState(job_id=job_id, files=[], order=[])
    _save_job(state)
    (_job_dir(job_id) / "originals").mkdir(parents=True, exist_ok=True)
    return CreateJobResponse(job_id=job_id)


@router.get("/{job_id}/files", response_model=ListFilesResponse)
def list_files(job_id: str) -> ListFilesResponse:
    state = _load_job(job_id)
    # Always return A→Z by filename for display
    files_sorted = sorted(state.files, key=lambda f: f.original_name.lower())
    return ListFilesResponse(
        files=[JobFileOut(id=f.id, name=f.original_name, pages=f.pages) for f in files_sorted]
    )


@router.post("/{job_id}/files", response_model=ListFilesResponse)
def upload_files(
    job_id: str,
    files: Annotated[list[UploadFile], File(description="One or more PDF files")],
) -> ListFilesResponse:
    state = _load_job(job_id)
    originals_dir = _job_dir(job_id) / "originals"
    originals_dir.mkdir(parents=True, exist_ok=True)

    for uf in files:
        if not uf.filename or not uf.filename.lower().endswith(".pdf"):
            raise HTTPException(status_code=400, detail=f"Only PDF files supported: {uf.filename}")

        original_name = _safe_filename(uf.filename)
        file_id = uuid.uuid4().hex
        stored_name = f"{file_id}_{original_name}"
        dest = originals_dir / stored_name

        content = uf.file.read()
        dest.write_bytes(content)

        try:
            reader = PdfReader(dest)
            pages = len(reader.pages)
        except Exception as e:
            dest.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=f"Invalid PDF: {original_name}") from e

        state.files.append(
            JobFile(id=file_id, original_name=original_name, stored_name=stored_name, pages=pages)
        )

    # Default order: alphabetical by original filename
    state.files.sort(key=lambda f: f.original_name.lower())
    state.order = [f.id for f in state.files]
    _invalidate_outputs(job_id)
    _save_job(state)

    return ListFilesResponse(
        files=[JobFileOut(id=f.id, name=f.original_name, pages=f.pages) for f in state.files]
    )


@router.delete("/{job_id}/files/{file_id}", response_model=DeleteFileResponse)
def delete_file(job_id: str, file_id: str) -> DeleteFileResponse:
    state = _load_job(job_id)

    target = next((f for f in state.files if f.id == file_id), None)
    if target is None:
        raise HTTPException(status_code=404, detail="File not found")

    # Remove from disk
    pdf_path = _job_dir(job_id) / "originals" / target.stored_name
    pdf_path.unlink(missing_ok=True)

    # Remove from state
    state.files = [f for f in state.files if f.id != file_id]
    state.order = [fid for fid in state.order if fid != file_id]

    _invalidate_outputs(job_id)
    _save_job(state)

    return DeleteFileResponse(
        files=[JobFileOut(id=f.id, name=f.original_name, pages=f.pages) for f in state.files],
        order=state.order,
    )


@router.put("/{job_id}/order", response_model=SetOrderResponse)
def set_order(job_id: str, req: SetOrderRequest) -> SetOrderResponse:
    state = _load_job(job_id)
    known_ids = {f.id for f in state.files}
    if set(req.order) != known_ids:
        raise HTTPException(
            status_code=400,
            detail="Order must contain all uploaded file IDs exactly once",
        )
    state.order = req.order
    _invalidate_outputs(job_id)
    _save_job(state)
    return SetOrderResponse(order=state.order)


@router.post("/{job_id}/merge", response_model=MergeResponse)
def merge_pdfs(job_id: str) -> MergeResponse:
    state = _load_job(job_id)
    if not state.files:
        raise HTTPException(status_code=400, detail="No files uploaded")
    if not state.order:
        raise HTTPException(status_code=400, detail="Order not set")

    id_to_file = {f.id: f for f in state.files}

    writer = PdfWriter()
    merged_pages = 0
    for fid in state.order:
        f = id_to_file[fid]
        pdf_path = _job_dir(job_id) / "originals" / f.stored_name
        reader = PdfReader(pdf_path)
        for page in reader.pages:
            writer.add_page(page)
            merged_pages += 1

    out_path = _job_dir(job_id) / "merged.pdf"
    with out_path.open("wb") as fp:
        writer.write(fp)

    # Frontend can fetch this binary endpoint later (step 7), but for now return URL
    return MergeResponse(merged_pages=merged_pages, merged_pdf_url=f"/jobs/{job_id}/merged.pdf")


@router.get("/{job_id}/merged.pdf")
def get_merged_pdf(job_id: str):
    path = _job_dir(job_id) / "merged.pdf"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Merged PDF not found")
    return FileResponse(path, media_type="application/pdf", filename="merged.pdf")


def _set_invert_progress(job_id: str, *, status: str, percent: int, invert: bool, current_page: int | None = None, total_pages: int | None = None, pdf_url: str | None = None, error: str | None = None) -> None:
    with _INVERT_LOCK:
        _INVERT_PROGRESS[job_id] = {
            "status": status,
            "percent": int(percent),
            "invert": invert,
            "current_page": current_page,
            "total_pages": total_pages,
            "pdf_url": pdf_url,
            "error": error,
            "updated": datetime.utcnow().isoformat(),
        }


def _get_invert_progress(job_id: str) -> dict[str, object] | None:
    with _INVERT_LOCK:
        return _INVERT_PROGRESS.get(job_id)


@router.post("/{job_id}/invert/start", response_model=InvertStartResponse)
def invert_start(job_id: str, req: InvertRequest) -> InvertStartResponse:
    """Start Step 3 inversion asynchronously and track progress."""
    merged = _job_dir(job_id) / "merged.pdf"
    if not merged.exists():
        raise HTTPException(status_code=400, detail="Run merge step first")

    if not req.invert:
        _set_invert_progress(job_id, status="done", percent=100, invert=False, pdf_url=f"/jobs/{job_id}/merged.pdf")
        return InvertStartResponse(status="done")

    # Mark as running
    _set_invert_progress(job_id, status="running", percent=0, invert=True)

    out = _job_dir(job_id) / "inverted.pdf"

    def run():
        try:
            # For raster mode we can provide page counts. For blend, it completes immediately.
            from pypdf import PdfReader

            total_pages = None
            try:
                total_pages = len(PdfReader(str(merged)).pages)
            except Exception:
                total_pages = None

            state = {"page": 0}

            def cb(p: int):
                # progress callback is called at the start of each page in raster mode
                if total_pages:
                    state["page"] = min(total_pages, state["page"] + 1)
                _set_invert_progress(
                    job_id,
                    status="running",
                    percent=p,
                    invert=True,
                    current_page=state["page"] if total_pages else None,
                    total_pages=total_pages,
                )

            invert_pdf_colors(merged, out, mode=req.mode, progress_cb=cb)
            _set_invert_progress(job_id, status="done", percent=100, invert=True, pdf_url=f"/jobs/{job_id}/inverted.pdf")
        except Exception as e:  # pragma: no cover
            _set_invert_progress(job_id, status="error", percent=0, invert=True, error=str(e))

    threading.Thread(target=run, daemon=True).start()
    return InvertStartResponse(status="running")


@router.get("/{job_id}/invert/status", response_model=InvertStatusResponse)
def invert_status(job_id: str) -> InvertStatusResponse:
    data = _get_invert_progress(job_id)
    if not data:
        # Not started yet
        return InvertStatusResponse(status="idle", percent=0, invert=False, pdf_url=None)
    return InvertStatusResponse(**data)  # type: ignore[arg-type]


@router.post("/{job_id}/invert", response_model=InvertResponse)
def invert(job_id: str, req: InvertRequest) -> InvertResponse:
    """Step 3: Optional invert.

    Requires that Step 2 merge has been completed.
    Produces inverted.pdf when enabled.
    """
    merged = _job_dir(job_id) / "merged.pdf"
    if not merged.exists():
        raise HTTPException(status_code=400, detail="Run merge step first")

    if not req.invert:
        # No-op: we keep merged as the active PDF for the next step.
        return InvertResponse(invert=False, pdf_url=f"/jobs/{job_id}/merged.pdf")

    out = _job_dir(job_id) / "inverted.pdf"
    try:
        invert_pdf_colors(merged, out, mode=req.mode)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    return InvertResponse(invert=True, pdf_url=f"/jobs/{job_id}/inverted.pdf")


@router.get("/{job_id}/inverted.pdf")
def get_inverted_pdf(job_id: str):
    path = _job_dir(job_id) / "inverted.pdf"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Inverted PDF not found")
    return FileResponse(path, media_type="application/pdf", filename="inverted.pdf")


@router.get("/{job_id}/preview.png")
def get_preview_png(job_id: str, stage: str = "merged", page: int = 1):
    """Preview 1 page as PNG.

    stage: merged | inverted
    page: 1-based page number
    """
    if stage not in {"merged", "inverted"}:
        raise HTTPException(status_code=400, detail="stage must be merged or inverted")

    pdf_path = _job_dir(job_id) / ("merged.pdf" if stage == "merged" else "inverted.pdf")
    if not pdf_path.exists():
        raise HTTPException(status_code=404, detail=f"{stage} PDF not found")

    try:
        png = render_page_png(pdf_path, page_index=page - 1, zoom=1.2)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except IndexError:
        raise HTTPException(status_code=400, detail="page out of range")

    return Response(content=png, media_type="image/png")


@router.post("/{job_id}/insert-blanks", response_model=InsertBlanksResponse)
def insert_blanks(job_id: str, req: InsertBlanksRequest) -> InsertBlanksResponse:
    """Step 4: Insert X blank pages after each page.

    Input PDF is:
      - inverted.pdf if it exists (and user chose invert)
      - else merged.pdf

    Output: blanked.pdf
    """
    inverted = _job_dir(job_id) / "inverted.pdf"
    merged = _job_dir(job_id) / "merged.pdf"

    src = inverted if inverted.exists() else merged
    if not src.exists():
        raise HTTPException(status_code=400, detail="Run merge (and optional invert) first")

    out = _job_dir(job_id) / "blanked.pdf"
    try:
        pages = insert_blank_pages_after_each(src, out, req.blank_after_each_page)
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return InsertBlanksResponse(
        blank_after_each_page=req.blank_after_each_page,
        output_pages=pages,
        pdf_url=f"/jobs/{job_id}/blanked.pdf",
    )


@router.get("/{job_id}/blanked.pdf")
def get_blanked_pdf(job_id: str):
    path = _job_dir(job_id) / "blanked.pdf"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Blank-inserted PDF not found")
    return FileResponse(path, media_type="application/pdf", filename="blanked.pdf")


@router.post("/{job_id}/layout-preview.png")
def layout_preview_png(job_id: str, req: LayoutPreviewRequest):
    """Step 6: Live preview of N-up layout.

    Uses (in priority order):
      1) blanked.pdf (if Step 4 ran)
      2) inverted.pdf
      3) merged.pdf

    Returns a PNG image of the first output page.
    """
    blanked = _job_dir(job_id) / "blanked.pdf"
    inverted = _job_dir(job_id) / "inverted.pdf"
    merged = _job_dir(job_id) / "merged.pdf"

    if blanked.exists():
        src = blanked
        stage = "blanked"
    elif inverted.exists():
        src = inverted
        stage = "inverted"
    else:
        src = merged
        stage = "merged"

    if not src.exists():
        raise HTTPException(status_code=400, detail="Run merge first")

    mm = req.margins_mm
    try:
        margins = MarginsMm(
            left=float(mm.get("left", 0)),
            right=float(mm.get("right", 0)),
            top=float(mm.get("top", 0)),
            bottom=float(mm.get("bottom", 0)),
        )
        png = render_nup_preview_png(
            src,
            req.cols,
            req.rows,
            margins,
            orientation=req.orientation,
            out_width_px=1200,
        )
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    # Add stage header so client can know what it previewed (optional)
    return Response(content=png, media_type="image/png", headers={"X-Preview-Stage": stage})


@router.post("/{job_id}/final", response_model=GenerateFinalResponse)
def generate_final(job_id: str, req: GenerateFinalRequest) -> GenerateFinalResponse:
    """Step 7: Generate final PDF with N-up layout + margins on A4."""
    blanked = _job_dir(job_id) / "blanked.pdf"
    inverted = _job_dir(job_id) / "inverted.pdf"
    merged = _job_dir(job_id) / "merged.pdf"

    if blanked.exists():
        src = blanked
    elif inverted.exists():
        src = inverted
    else:
        src = merged

    if not src.exists():
        raise HTTPException(status_code=400, detail="Run merge first")

    mm = req.margins_mm
    try:
        margins = MarginsMm(
            left=float(mm.get("left", 0)),
            right=float(mm.get("right", 0)),
            top=float(mm.get("top", 0)),
            bottom=float(mm.get("bottom", 0)),
        )
        out_path = _job_dir(job_id) / "final.pdf"
        pages = generate_nup_pdf(
            src_pdf=src,
            dst_pdf=out_path,
            cols=req.cols,
            rows=req.rows,
            margins_mm=margins,
            orientation=req.orientation,
        )
    except RuntimeError as e:
        raise HTTPException(status_code=500, detail=str(e))
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))

    return GenerateFinalResponse(output_pages=pages, pdf_url=f"/jobs/{job_id}/final.pdf")


@router.get("/{job_id}/final.pdf")
def get_final_pdf(job_id: str):
    path = _job_dir(job_id) / "final.pdf"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Final PDF not found")
    return FileResponse(path, media_type="application/pdf", filename="final.pdf")


@router.get("/{job_id}/final/meta", response_model=FinalMetaResponse)
def get_final_meta(job_id: str) -> FinalMetaResponse:
    path = _job_dir(job_id) / "final.pdf"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Final PDF not found")

    try:
        reader = PdfReader(path)
        pages = len(reader.pages)
    except Exception as e:
        raise HTTPException(status_code=500, detail="Failed to read final PDF") from e

    return FinalMetaResponse(pages=pages, file_size_bytes=path.stat().st_size)


@router.get("/{job_id}/final/download")
def download_final(job_id: str, filename: str = "My_Notes_Final.pdf"):
    path = _job_dir(job_id) / "final.pdf"
    if not path.exists():
        raise HTTPException(status_code=404, detail="Final PDF not found")

    safe = _safe_filename(filename)
    if not safe.lower().endswith(".pdf"):
        safe += ".pdf"

    # Setting filename forces download in most browsers.
    return FileResponse(path, media_type="application/pdf", filename=safe)
