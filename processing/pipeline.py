"""Email payload -> JSON file -> PDF, named by the naming convention."""
import json
import os
from datetime import datetime, timezone

from .naming import build_filename
from .ocr import extract_text
from .pdf_builder import build_pdf


def default_output_dir():
    configured = os.getenv("OUTPUT_DIR")
    is_serverless = any(os.getenv(name) for name in (
        "VERCEL",
        "VERCEL_ENV",
        "AWS_LAMBDA_FUNCTION_NAME",
    ))
    if is_serverless:
        # Deployment filesystems are read-only; generated demo files are ephemeral.
        return "/tmp/invoiceflow-output"
    if configured:
        return configured
    return "output"


def process_payload(payload, output_dir=None, attachments=None):
    """Create <name>.json and <name>.pdf. Returns their paths.

    payload     - dict with from/to/subject/text (+ optional attachments metadata)
    attachments - optional list of (filename, content_type, bytes) to OCR
    """
    output_dir = output_dir or default_output_dir()
    os.makedirs(output_dir, exist_ok=True)

    payload = dict(payload)
    received_at = datetime.now(timezone.utc)
    if payload.get("received_at"):
        try:  # keep the original timestamp when converting a saved JSON file
            received_at = datetime.fromisoformat(payload["received_at"])
        except ValueError:
            pass
    payload.setdefault("received_at", received_at.isoformat(timespec="seconds"))

    if attachments is not None:
        payload["attachments"] = []
        for filename, content_type, data in attachments:
            text, status, engine = extract_text(filename, content_type, data)
            payload["attachments"].append({
                "filename": filename, "content_type": content_type, "size": len(data),
                "ocr_status": status, "ocr_engine": engine, "ocr_text": text,
            })
    payload.setdefault("attachments", [])

    pdf_name = build_filename(payload, received_at, output_dir)
    stem = pdf_name[:-4]
    json_path = os.path.join(output_dir, f"{stem}.json")
    pdf_path = os.path.join(output_dir, pdf_name)

    with open(json_path, "w", encoding="utf-8") as fh:
        json.dump(payload, fh, indent=2, ensure_ascii=False)
    build_pdf(payload, pdf_path)
    summary = [
        {"filename": a["filename"], "ocr_status": a["ocr_status"], "ocr_engine": a["ocr_engine"],
         "chars": len(a["ocr_text"])}
        for a in payload["attachments"] if "ocr_engine" in a
    ]
    return {"json": json_path, "pdf": pdf_path, "attachments": summary}


def process_json_file(json_path, output_dir=None):
    """Convert an existing email-payload JSON file into a named PDF."""
    with open(json_path, encoding="utf-8") as fh:
        payload = json.load(fh)
    return process_payload(payload, output_dir)
