"""
backend/app/api/documents.py

Tailored document retrieval endpoints.

Endpoints
---------
GET /documents/{id}           — return document metadata + text content
GET /documents/{id}/download  — return rendered DOCX or PDF, or plain text

Download behavior
-----------------
The ``format`` query parameter controls the output:
  format=docx  — serve pre-rendered DOCX bytes from storage (if available),
                 or render on-demand as fallback
  format=pdf   — serve pre-rendered PDF bytes from storage (if available),
                 or render on-demand as fallback
  format=txt   — return plain generated text (default; backward compatible)

Legacy records that have no resume_jsonb / cover_letter_jsonb will return
404 for those parts regardless of format.
"""

import logging

from fastapi import APIRouter, HTTPException, Response, status

from backend.app.clients.storage_client import make_storage_client_from_settings
from backend.app.dependencies import CurrentUserDep, DbDep
from backend.app.db.repositories.structured_resume_repository import StructuredResumeRepository
from backend.app.db.repositories.tailored_document_repository import TailoredDocumentRepository
from backend.app.schemas.tailored_document import ArtifactURLs, TailoredDocumentDetail
from backend.app.services.rendering_service import RenderingService
from backend.app.services.storage_service import StorageService

logger = logging.getLogger(__name__)

router = APIRouter()

_DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
_PDF_MIME = "application/pdf"


def _artifact_filename(doc, part: str, fmt: str) -> str:
    """Build a download filename for the artifact.

    Uses candidate_name stored in the document jsonb (set at generation time from
    the candidate profile or resume name).  Falls back gracefully for legacy records
    that pre-date this field.

    Examples:
        candidate_name="Jane Smith", company="Acme", part="resume"   → Jane_Smith_Resume_Acme.docx
        candidate_name="Jane Smith", company="Acme", part="cover_letter" → Jane_Smith_Cover_Letter_Acme.docx
        legacy fallback (no candidate_name) → Resume_Acme.docx / Cover_Letter_Acme.docx
    """
    import re

    company_name = doc.company_name or "Unknown"
    safe_company = "".join(
        c if c.isalnum() or c in "_-" else "_"
        for c in company_name
    )

    jsonb = doc.resume_jsonb if part == "resume" else doc.cover_letter_jsonb
    candidate_name = (jsonb or {}).get("candidate_name", "")
    if candidate_name:
        safe_name = re.sub(r"[^A-Za-z0-9_-]", "_", candidate_name).strip("_")
        safe_name = re.sub(r"_+", "_", safe_name)
    else:
        safe_name = ""

    if part == "resume":
        prefix = f"{safe_name}_Resume" if safe_name else "Resume"
    else:
        prefix = f"{safe_name}_Cover_Letter" if safe_name else "Cover_Letter"

    return f"{prefix}_{safe_company}.{fmt}"


def _repo(db) -> TailoredDocumentRepository:
    return TailoredDocumentRepository(db)


def _storage_svc() -> StorageService:
    return StorageService(make_storage_client_from_settings())


def _artifacts(doc) -> ArtifactURLs:
    return ArtifactURLs(
        resume_docx_url=doc.resume_docx_url,
        resume_pdf_url=doc.resume_pdf_url,
        cover_letter_docx_url=doc.cover_letter_docx_url,
        cover_letter_pdf_url=doc.cover_letter_pdf_url,
    )


def _to_detail(doc) -> TailoredDocumentDetail:
    resume_diff = (doc.resume_jsonb or {}).get("diff") or None
    return TailoredDocumentDetail(
        id=doc.id,
        user_id=doc.user_id,
        generation_run_id=doc.generation_run_id,
        company_name=doc.company_name,
        role_title=doc.role_title,
        resume_json=doc.resume_jsonb,
        cover_letter_json=doc.cover_letter_jsonb,
        resume_diff=resume_diff if isinstance(resume_diff, list) else None,
        artifacts=_artifacts(doc),
        created_at=doc.created_at,
    )


@router.get("/{doc_id}", response_model=TailoredDocumentDetail)
def get_document(doc_id: int, user: CurrentUserDep, db: DbDep):
    """
    Return the full tailored document record including structured content.

    resume_json and cover_letter_json contain the generated text stored as
    {"text": "..."} until structured parsing is added.
    """
    doc = _repo(db).get_by_id(doc_id)
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    if doc.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")
    return _to_detail(doc)


@router.get("/{doc_id}/download")
def download_document(
    doc_id: int,
    user: CurrentUserDep,
    db: DbDep,
    part: str = "resume",
    format: str = "txt",
):
    """
    Download a tailored document part in the requested format.

    Query parameters
    ----------------
    part : "resume" (default) | "cover_letter"
        Which part of the tailored document to download.
    format : "txt" (default) | "docx" | "pdf"
        Output format.
        - txt  — plain generated text (backward compatible)
        - docx — rendered DOCX template (application/vnd.openxmlformats-...)
        - pdf  — rendered PDF (application/pdf)

    Rendering for docx/pdf is performed on-demand via RenderingService.
    """
    doc = _repo(db).get_by_id(doc_id)
    if doc is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Document not found")
    if doc.user_id != user.id:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Access denied")

    # Guest generation (#155): guests download PDF only — DOCX/TXT unlock
    # with a free account (registration incentive).
    if getattr(user, "is_anonymous", False) and format != "pdf":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="REGISTER_TO_UNLOCK: create a free account to download "
                   "DOCX and text formats",
        )

    if part not in ("resume", "cover_letter"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="part must be 'resume' or 'cover_letter'",
        )
    if format not in ("txt", "docx", "pdf"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="format must be 'txt', 'docx', or 'pdf'",
        )

    jsonb = doc.resume_jsonb if part == "resume" else doc.cover_letter_jsonb
    if not jsonb:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"{part} content not available for this document",
        )

    text = jsonb.get("text", "")
    filename = _artifact_filename(doc, part, format)

    logger.info(
        "File downloaded user_id=%s run_id=%s doc_id=%s filename=%s",
        user.id, doc.generation_run_id, doc_id, filename,
    )

    # Plain text — backward compatible default.
    if format == "txt":
        return Response(
            content=text,
            media_type="text/plain; charset=utf-8",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # DOCX — serve from storage if available, else render on-demand.
    if format == "docx":
        storage_key = doc.resume_docx_url if part == "resume" else doc.cover_letter_docx_url
        if storage_key:
            try:
                docx_bytes = _storage_svc().get_bytes(storage_key)
                return Response(
                    content=docx_bytes,
                    media_type=_DOCX_MIME,
                    headers={"Content-Disposition": f'attachment; filename="{filename}"'},
                )
            except Exception as exc:
                logger.warning(
                    "Storage fetch failed for doc=%s part=%s key=%s: %s; falling back to render",
                    doc_id, part, storage_key, exc,
                )
        # Fallback: on-demand render using the original resume template.
        docx_bytes = _render_docx_fallback(doc, part, text, db)
        return Response(
            content=docx_bytes,
            media_type=_DOCX_MIME,
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    # PDF — serve from storage if available, else render on-demand.
    assert format == "pdf"
    storage_key = doc.resume_pdf_url if part == "resume" else doc.cover_letter_pdf_url
    if storage_key:
        try:
            pdf_bytes = _storage_svc().get_bytes(storage_key)
            return Response(
                content=pdf_bytes,
                media_type=_PDF_MIME,
                headers={"Content-Disposition": f'attachment; filename="{filename}"'},
            )
        except Exception as exc:
            logger.warning(
                "Storage fetch failed for doc=%s part=%s key=%s: %s; falling back to render",
                doc_id, part, storage_key, exc,
            )
    # Fallback: on-demand render using the original resume template.
    docx_bytes = _render_docx_fallback(doc, part, text, db)
    svc = RenderingService()
    try:
        if part == "resume":
            # Use LibreOffice like the generation-time path: xhtml2pdf ("local")
            # produces visibly degraded resumes (wrong fonts, flat layout) and
            # this fallback serves real downloads when stored artifacts are
            # missing (issue #158, Storm2 sample).
            pdf_bytes = svc.render_resume_pdf(docx_bytes, method="subprocess")
        else:
            pdf_bytes = svc.render_cover_letter_pdf(docx_bytes, method="local")
    except Exception as exc:
        logger.error("PDF rendering failed for doc=%s part=%s: %s", doc_id, part, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"PDF rendering failed: {exc}",
        )
    return Response(
        content=pdf_bytes,
        media_type=_PDF_MIME,
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


def _render_docx_fallback(doc, part: str, text: str, db) -> bytes:
    """Render a DOCX on-demand using the original resume template (never Leonid's default).

    For resumes, looks up the structured resume via structured_resume_id stored
    in resume_jsonb so the correct user template (IR or DOCX bytes) is used.
    For cover letters, the cover letter template is used as usual.

    Raises HTTPException(500) if rendering fails.
    """
    svc = RenderingService()
    if part == "cover_letter":
        try:
            return svc.render_cover_letter_docx(text)
        except Exception as exc:
            logger.error("Cover letter DOCX render failed for doc=%s: %s", doc.id, exc)
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"DOCX rendering failed: {exc}",
            )

    # Resume: look up the original structured resume to get its template.
    # structured_resume_id is stored in resume_jsonb since the generation fix.
    template_bytes: bytes | None = None
    template_ir_dict: dict | None = None
    source_pdf: bytes | None = None
    resume_id = (doc.resume_jsonb or {}).get("structured_resume_id")
    if resume_id:
        try:
            resume = StructuredResumeRepository(db).get_by_id(resume_id)
            if resume:
                # PDF resumes are rendered from the original PDF; the stored parse
                # is the fallback when it cannot be loaded.
                template_ir_dict = resume.template_ir_jsonb
                if resume.source_file_url:
                    raw = _storage_svc().get_bytes(resume.source_file_url)
                    if raw[:4] == b'%PDF':
                        source_pdf = raw
                    elif not template_ir_dict:
                        template_bytes = raw
        except Exception as exc:
            logger.warning("Could not load resume template for fallback render (doc=%s): %s", doc.id, exc)
    else:
        logger.warning("doc=%s resume_jsonb has no structured_resume_id; fallback will use default template", doc.id)

    try:
        return svc.render_resume_docx(
            text, template_bytes=template_bytes, template_ir_dict=template_ir_dict, source_pdf=source_pdf,
        )
    except Exception as exc:
        logger.error("Resume DOCX render failed for doc=%s: %s", doc.id, exc)
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"DOCX rendering failed: {exc}",
        )
