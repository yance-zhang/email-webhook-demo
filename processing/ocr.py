"""Text extraction for image and PDF attachments.

Order of attempts:
  1. PDF that already contains real text  -> read it directly (free, exact)
  2. AI vision API, if AI_PROVIDER + AI_API_KEY are set (ai_ocr.py)
  3. Tesseract, if installed (local; also the fallback when the AI call fails)

extract_text() returns (text, status, engine).
"""
import io
import mimetypes
import os
import shutil
import subprocess
import tempfile

from PIL import Image, ImageOps

from .ai_ocr import AIOcrError, ai_enabled, ai_extract_text, provider

OCR_LANG = os.getenv("OCR_LANG", "eng")
MAX_PDF_PAGES = int(os.getenv("OCR_MAX_PDF_PAGES", "20"))
IMAGE_EXT = {".png", ".jpg", ".jpeg", ".tif", ".tiff", ".bmp", ".gif", ".webp"}
# Image types the AI APIs accept (tiff/bmp are converted to PNG first).
AI_IMAGE_MIMES = {"image/png", "image/jpeg", "image/webp", "image/gif"}


def tesseract_available():
    return shutil.which("tesseract") is not None


def _ocr_image(image):
    import pytesseract
    image = ImageOps.exif_transpose(image).convert("L")
    return pytesseract.image_to_string(image, lang=OCR_LANG).strip()


def _pdf_embedded_text(data):
    """Return (text, all_pages_have_text)."""
    from pypdf import PdfReader
    pages = PdfReader(io.BytesIO(data)).pages[:MAX_PDF_PAGES]
    texts = [(p.extract_text() or "").strip() for p in pages]
    return "\n\n".join(t for t in texts if t), bool(texts) and all(len(t) > 20 for t in texts)


def _tesseract_pdf(data, fallback_text):
    if not shutil.which("pdftoppm"):
        return fallback_text
    with tempfile.TemporaryDirectory() as tmp:
        src = os.path.join(tmp, "in.pdf")
        with open(src, "wb") as fh:
            fh.write(data)
        subprocess.run(["pdftoppm", "-r", "200", "-png", "-l", str(MAX_PDF_PAGES), src, os.path.join(tmp, "p")],
                       check=True, capture_output=True, timeout=120)
        out = []
        for name in sorted(os.listdir(tmp)):
            if name.startswith("p") and name.endswith(".png"):
                with Image.open(os.path.join(tmp, name)) as img:
                    out.append(_ocr_image(img))
        return "\n\n".join(out)


def _ai_ready_image(data, mime):
    """AI APIs take png/jpeg/webp/gif; convert anything else (tiff, bmp) to PNG."""
    if mime in AI_IMAGE_MIMES:
        return data, mime
    buf = io.BytesIO()
    Image.open(io.BytesIO(data)).convert("RGB").save(buf, "PNG")
    return buf.getvalue(), "image/png"


def extract_text_with_ai(filename, content_type, data):
    """Run one supported invoice file through the configured AI provider only."""
    if not ai_enabled():
        raise AIOcrError("AI OCR is not configured (set AI_PROVIDER and AI_API_KEY)")
    ext = os.path.splitext(filename or "")[1].lower()
    mime = (content_type or "").split(";")[0].strip().lower() or mimetypes.guess_type(filename or "")[0] or ""
    is_pdf = mime == "application/pdf" or ext == ".pdf"
    is_image = mime.startswith("image/") or ext in IMAGE_EXT
    if not (is_pdf or is_image):
        raise AIOcrError("AI OCR supports PDF and image attachments only")
    try:
        if is_pdf:
            send_data, send_mime = data, "application/pdf"
        else:
            if mime in ("", "application/octet-stream") or not mime.startswith("image/"):
                mime = mimetypes.guess_type(filename or "")[0] or "image/png"
            send_data, send_mime = _ai_ready_image(data, mime)
        return ai_extract_text(filename, send_mime, send_data), f"ai:{provider()}"
    except AIOcrError:
        raise
    except Exception as exc:
        raise AIOcrError(f"Could not prepare file for AI OCR: {exc}") from None


def extract_text(filename, content_type, data):
    """Return (text, status, engine). status: 'ok', 'skipped' or 'error: ...'."""
    ext = os.path.splitext(filename or "")[1].lower()
    mime = (content_type or "").split(";")[0].strip().lower() or mimetypes.guess_type(filename or "")[0] or ""
    is_pdf = mime == "application/pdf" or ext == ".pdf"
    is_image = mime.startswith("image/") or ext in IMAGE_EXT
    if not (is_pdf or is_image):
        return "", "skipped", ""

    try:
        embedded = ""
        if is_pdf:
            embedded, complete = _pdf_embedded_text(data)
            if complete and not ai_enabled():
                return embedded, "ok", "pdf-text"
            mime = "application/pdf"
        elif mime in ("", "application/octet-stream") or not mime.startswith("image/"):
            mime = mimetypes.guess_type(filename or "")[0] or "image/png"

        ai_error = None
        if ai_enabled():
            try:
                send_data, send_mime = (data, mime) if is_pdf else _ai_ready_image(data, mime)
                return ai_extract_text(filename, send_mime, send_data), "ok", f"ai:{provider()}"
            except AIOcrError as exc:
                ai_error = str(exc)  # fall through to Tesseract

        if tesseract_available():
            text = _tesseract_pdf(data, embedded) if is_pdf else _ocr_image(Image.open(io.BytesIO(data)))
            engine = "tesseract" + (f" (AI failed: {ai_error})" if ai_error else "")
            return text, "ok", engine

        reason = ai_error or "no OCR engine available (set AI_PROVIDER/AI_API_KEY or install tesseract)"
        return embedded, f"error: {reason}", ""
    except Exception as exc:  # one bad attachment must not break the whole email
        return "", f"error: {exc}", ""
