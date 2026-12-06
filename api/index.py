import asyncio
import hashlib
import hmac
import json
import math
import mimetypes
import os
import re
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.parser import Parser
from html.parser import HTMLParser

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from dotenv import load_dotenv
from flask import Flask, jsonify, request

from processing import process_payload
from processing.ai_ocr import AIOcrError, ai_enabled, provider
from processing.ocr import extract_text, extract_text_with_ai
from processing.supabase_store import (
    SupabaseStoreError,
    create_attachment,
    create_email,
    create_ocr_result,
    download_attachment,
    find_attachment_by_hash,
    find_email_by_provider_id,
    get_attachment_details,
    get_email_details,
    list_attachments,
    latest_ocr_result,
    link_email_attachment,
    list_emails,
    update_email,
    update_ocr_result,
    update_attachment,
    upload_attachment,
)

load_dotenv()

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = int(os.getenv("MAX_EMAIL_SIZE_MB", "20")) * 1024 * 1024
_background_executor = ThreadPoolExecutor(max_workers=2, thread_name_prefix="invoiceflow-email")

try:
    from vercel.functions import wait_until as _vercel_wait_until
except ImportError:
    _vercel_wait_until = None


def _log_event(event, request_id, **fields):
    entry = {
        "event": event,
        "request_id": request_id,
        "timestamp": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
        **fields,
    }
    app.logger.info(json.dumps(entry, separators=(",", ":"), default=str))


class _EmailBodyTextParser(HTMLParser):
    _block_tags = {"address", "article", "br", "div", "footer", "h1", "h2", "h3", "li", "p", "section", "tr"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip_depth = 0

    def handle_starttag(self, tag, _attrs):
        if tag in ("script", "style"):
            self.skip_depth += 1
        elif tag in self._block_tags:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self.skip_depth:
            self.skip_depth -= 1
        elif tag in self._block_tags:
            self.parts.append("\n")

    def handle_data(self, data):
        if not self.skip_depth:
            self.parts.append(data)


def _email_text_body(text_body, html_body):
    if text_body.strip() or not html_body:
        return text_body
    parser = _EmailBodyTextParser()
    parser.feed(html_body)
    return "\n".join(line.strip() for line in "".join(parser.parts).splitlines() if line.strip())


def _provider_message_id():
    value = request.headers.get("Message-ID") or request.form.get("message-id") or request.form.get("Message-Id")
    if value:
        return value.strip().strip("<>")[:500]
    raw_headers = request.form.get("headers") or ""
    try:
        value = Parser().parsestr(raw_headers).get("Message-ID")
        return value.strip().strip("<>")[:500] if value else None
    except Exception:
        return None


def _assert_webhook_secret():
    expected = os.getenv("WEBHOOK_SHARED_SECRET", "").strip()
    if expected and not hmac.compare_digest(request.headers.get("X-Webhook-Secret", ""), expected):
        return jsonify({"status": "error", "message": "Unauthorized webhook request"}), 401
    return None


def _assert_api_token():
    expected = os.getenv("INVOICEFLOW_API_TOKEN", "").strip()
    if not expected:
        return jsonify({"status": "error", "message": "API access is not configured"}), 503
    supplied = request.headers.get("Authorization", "")
    if not supplied.startswith("Bearer ") or not hmac.compare_digest(supplied[7:], expected):
        return jsonify({"status": "error", "message": "Unauthorized"}), 401
    return None


def _safe_storage_extension(filename, content_type):
    ext = os.path.splitext(filename or "")[1].lower()
    if not re.fullmatch(r"\.[a-z0-9]{1,10}", ext):
        ext = mimetypes.guess_extension((content_type or "").split(";")[0].strip()) or ".bin"
    return ext


def _structured_fields(ocr_text, engine):
    if not (engine or "").startswith("ai:"):
        return {}
    try:
        value = json.loads(ocr_text)
    except (TypeError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _store_attachment(file_record, email_id, request_id=None, attachment_index=None):
    filename = os.path.basename(file_record["filename"] or "attachment")[:255]
    content_type = (file_record.get("content_type") or "application/octet-stream").split(";")[0].strip().lower()
    data = file_record["data"]
    file_hash = hashlib.sha256(data).hexdigest()
    log_context = {
        "email_id": email_id,
        "attachment_index": attachment_index,
        "file_size": len(data),
        "file_hash_prefix": file_hash[:12],
    }
    _log_event("attachment_processing_started", request_id, **log_context)

    _log_event("attachment_deduplication_started", request_id, **log_context)
    attachment = find_attachment_by_hash(file_hash)
    deduplicated = attachment is not None
    _log_event("attachment_deduplication_completed", request_id, deduplicated=deduplicated, **log_context)
    if attachment is None:
        bucket = os.getenv("SUPABASE_STORAGE_BUCKET", "invoice-files")
        storage_path = f"{file_hash[:2]}/{file_hash}{_safe_storage_extension(filename, content_type)}"
        _log_event("attachment_upload_started", request_id, **log_context)
        upload_attachment(bucket, storage_path, content_type, data)
        _log_event("attachment_upload_completed", request_id, **log_context)
        candidate = {
            "email_id": email_id,
            "file_hash": file_hash,
            "file_name": filename,
            "mime_type": content_type,
            "file_size": len(data),
            "storage_bucket": bucket,
            "storage_path": storage_path,
            "processing_status": "ocr_pending",
        }
        try:
            attachment = create_attachment(candidate)
        except SupabaseStoreError:
            # In case another concurrent request won the unique file_hash insert.
            attachment = find_attachment_by_hash(file_hash)
            if attachment is None:
                raise
            deduplicated = True

    if not attachment.get("email_id"):
        update_attachment(attachment["id"], {"email_id": email_id})
    link_email_attachment(email_id, attachment["id"], file_record.get("field"))
    _log_event("attachment_record_linked", request_id, attachment_id=attachment["id"], **log_context)
    ocr_result = latest_ocr_result(attachment["id"])

    has_structured_fields = bool(
        ocr_result
        and isinstance(ocr_result.get("extracted_fields"), dict)
        and "total" in ocr_result.get("extracted_fields", {})
    )
    old_ai_result = bool(ocr_result and (
        ocr_result.get("engine") == "pdf-text"
        or (ocr_result.get("engine") or "").startswith("ai:") and not has_structured_fields
    ))
    refresh_legacy_result = bool(ai_enabled() and old_ai_result)

    if ocr_result and ocr_result.get("status") in ("completed", "skipped") and not refresh_legacy_result:
        ocr_status = "ok" if ocr_result["status"] == "completed" else "skipped"
        ocr_text = ocr_result.get("raw_text") or ""
        engine = ocr_result.get("engine") or ""
    else:
        _log_event("ocr_started", request_id, attachment_id=attachment["id"], **log_context)
        ocr_text, ocr_status, engine = extract_text(filename, content_type, data)
        _log_event(
            "ocr_completed" if ocr_status == "ok" else "ocr_not_completed",
            request_id,
            attachment_id=attachment["id"],
            ocr_status=ocr_status,
            engine=engine,
            text_characters=len(ocr_text),
            **log_context,
        )
        extracted_fields = _structured_fields(ocr_text, engine)
        attempt_number = (ocr_result.get("attempt_number", 0) if ocr_result else 0) + 1
        normalized_status = "completed" if ocr_status == "ok" else ("skipped" if ocr_status == "skipped" else "failed")
        ocr_result = create_ocr_result({
            "attachment_id": attachment["id"],
            "attempt_number": attempt_number,
            "status": normalized_status,
            "engine": engine or None,
            "raw_text": ocr_text,
            "extracted_fields": extracted_fields,
            "error_message": None if normalized_status == "completed" else ocr_status,
        })

    attachment_status = {
        "completed": "ocr_completed",
        "failed": "failed",
        "skipped": "unsupported",
        "needs_review": "ocr_completed",
    }.get(ocr_result.get("status"), "failed")
    update_attachment(attachment["id"], {"processing_status": attachment_status})
    _log_event(
        "attachment_processing_completed",
        request_id,
        attachment_id=attachment["id"],
        processing_status=attachment_status,
        deduplicated=deduplicated,
        **log_context,
    )

    return {
        "id": attachment["id"],
        "filename": filename,
        "content_type": content_type,
        "size": len(data),
        "file_hash": file_hash,
        "ocr_status": ocr_status,
        "ocr_engine": engine,
        "ocr_text": ocr_text,
        "ocr_result_id": ocr_result["id"],
        "deduplicated": deduplicated,
    }


@app.route("/api/webhook/email", methods=["POST"])
@app.route("/webhook/email", methods=["POST"])
def receive_email():
    auth_error = _assert_webhook_secret()
    if auth_error:
        return auth_error

    request_id = str(uuid.uuid4())
    started_at = time.monotonic()
    _log_event("webhook_received", request_id, content_length=request.content_length)
    try:
        sender = request.form.get("from") or ""
        recipient = request.form.get("to") or ""
        subject = request.form.get("subject") or ""
        text_body = request.form.get("text") or ""
        html_body = request.form.get("html") or ""
        provider_message_id = _provider_message_id()
        received_at = datetime.now(timezone.utc).isoformat(timespec="seconds")
        file_records = []
        for field_name, uploaded_file in request.files.items():
            if not uploaded_file.filename:
                continue
            file_records.append({
                "field": field_name,
                "filename": uploaded_file.filename,
                "content_type": uploaded_file.content_type,
                "data": uploaded_file.read(),
            })

        payload = {
            "sender": sender,
            "recipient": recipient,
            "subject": subject,
            "text_body": text_body,
            "html_body": html_body,
            "provider_message_id": provider_message_id,
            "received_at": received_at,
            "attachments": file_records,
        }
        _log_event(
            "webhook_payload_captured",
            request_id,
            attachment_count=len(file_records),
            attachment_bytes=sum(len(item["data"]) for item in file_records),
            elapsed_ms=round((time.monotonic() - started_at) * 1000),
        )
        _schedule_email_processing(payload, request_id)
        _log_event("webhook_acknowledged", request_id, attachment_count=len(file_records))
        return jsonify({
            "status": "accepted",
            "message": "Email received and queued for processing",
            "request_id": request_id,
        }), 202
    except Exception as exc:
        _log_event("webhook_capture_failed", request_id, error_type=type(exc).__name__)
        app.logger.exception("Webhook request could not be captured")
        return jsonify({"status": "error", "message": "Could not receive email"}), 500


def _schedule_email_processing(payload, request_id):
    if _vercel_wait_until is not None and os.getenv("VERCEL", "").lower() == "1":
        async def run_in_background():
            await asyncio.to_thread(_process_received_email, payload, request_id)

        _vercel_wait_until(run_in_background())
        _log_event("background_processing_scheduled", request_id, runtime="vercel")
        return

    _background_executor.submit(_process_received_email, payload, request_id)
    _log_event("background_processing_scheduled", request_id, runtime="local")


def _process_received_email(payload, request_id):
    started_at = time.monotonic()
    email_id = None
    failure_stage = "email_lookup"
    try:
        _log_event(
            "email_processing_started",
            request_id,
            attachment_count=len(payload["attachments"]),
        )
        provider_message_id = payload.get("provider_message_id")
        email = find_email_by_provider_id(provider_message_id)
        email_data = {
            "provider_message_id": provider_message_id,
            "sender_email": payload["sender"],
            "subject": payload["subject"],
            "text_body": _email_text_body(payload["text_body"], payload["html_body"]),
            "html_body": payload["html_body"],
            "received_at": payload["received_at"],
            "processing_status": "processing",
            "error_message": None,
        }
        if email:
            email_id = email["id"]
            failure_stage = "email_update"
            _log_event("email_record_update_started", request_id, email_id=email_id)
            update_email(email_id, {key: value for key, value in email_data.items() if key != "provider_message_id"})
        else:
            failure_stage = "email_create"
            _log_event("email_record_create_started", request_id)
            try:
                email = create_email(email_data)
            except SupabaseStoreError:
                email = find_email_by_provider_id(provider_message_id)
                if email is None:
                    raise
            email_id = email["id"]
        _log_event("email_record_ready", request_id, email_id=email_id)

        processed_attachments = []
        for index, record in enumerate(payload["attachments"], start=1):
            failure_stage = f"attachment_{index}"
            processed_attachments.append(_store_attachment(record, email_id, request_id, index))

        email_payload = {
            "from": payload["sender"],
            "to": payload["recipient"],
            "subject": payload["subject"],
            "text": payload["text_body"],
            "html": payload["html_body"],
            "received_at": payload["received_at"],
            "attachments": processed_attachments,
        }
        failure_stage = "demo_output"
        _log_event("demo_output_started", request_id, email_id=email_id)
        process_payload(email_payload)
        failure_stage = "email_completion_update"
        update_email(email_id, {"processing_status": "completed", "error_message": None})
        _log_event(
            "email_processing_completed",
            request_id,
            email_id=email_id,
            attachment_count=len(processed_attachments),
            elapsed_ms=round((time.monotonic() - started_at) * 1000),
        )
    except SupabaseStoreError as exc:
        if email_id:
            try:
                update_email(email_id, {"processing_status": "failed", "error_message": str(exc)[:1000]})
            except SupabaseStoreError:
                _log_event("email_failure_status_update_failed", request_id, email_id=email_id)
        _log_event(
            "email_processing_failed",
            request_id,
            email_id=email_id,
            error_type=type(exc).__name__,
            failure_stage=failure_stage,
            elapsed_ms=round((time.monotonic() - started_at) * 1000),
        )
        app.logger.exception("Supabase persistence failed while processing an email")
    except Exception as exc:
        if email_id:
            try:
                update_email(email_id, {"processing_status": "failed", "error_message": "Email processing failed"})
            except SupabaseStoreError:
                _log_event("email_failure_status_update_failed", request_id, email_id=email_id)
        _log_event(
            "email_processing_failed",
            request_id,
            email_id=email_id,
            error_type=type(exc).__name__,
            failure_stage=failure_stage,
            elapsed_ms=round((time.monotonic() - started_at) * 1000),
        )
        app.logger.exception("Email processing failed")


@app.route("/api/emails", methods=["GET"])
def api_list_emails():
    auth_error = _assert_api_token()
    if auth_error:
        return auth_error
    try:
        limit = min(max(int(request.args.get("limit", "10")), 1), 100)
        offset = max(int(request.args.get("offset", "0")), 0)
        search = request.args.get("search", "")
        status = request.args.get("status", "all")
        if status not in {"all", "received", "processing", "completed", "failed"}:
            return jsonify({"status": "error", "message": "Invalid email status"}), 400
        rows = list_emails(limit + 1, offset, search, status)
        return jsonify({
            "status": "success",
            "emails": rows[:limit],
            "limit": limit,
            "offset": offset,
            "has_next": len(rows) > limit,
        })
    except (ValueError, SupabaseStoreError):
        app.logger.exception("Could not list email records")
        return jsonify({"status": "error", "message": "Could not load email records"}), 503


@app.route("/api/emails/<email_id>", methods=["GET"])
def api_get_email(email_id):
    auth_error = _assert_api_token()
    if auth_error:
        return auth_error
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", email_id):
        return jsonify({"status": "error", "message": "Invalid email id"}), 400
    try:
        email = get_email_details(email_id)
        if email is None:
            return jsonify({"status": "error", "message": "Email not found"}), 404
        return jsonify({"status": "success", "email": email})
    except SupabaseStoreError:
        app.logger.exception("Could not load email detail")
        return jsonify({"status": "error", "message": "Could not load email detail"}), 503


@app.route("/api/attachments", methods=["GET"])
def api_list_attachments():
    auth_error = _assert_api_token()
    if auth_error:
        return auth_error
    try:
        limit = min(max(int(request.args.get("limit", "10")), 1), 100)
        offset = max(int(request.args.get("offset", "0")), 0)
        search = request.args.get("search", "")
        rows = list_attachments(limit + 1, offset, search)
        return jsonify({
            "status": "success",
            "attachments": rows[:limit],
            "limit": limit,
            "offset": offset,
            "has_next": len(rows) > limit,
        })
    except (ValueError, SupabaseStoreError):
        app.logger.exception("Could not list attachments")
        return jsonify({"status": "error", "message": "Could not load attachments"}), 503


@app.route("/api/attachments/<attachment_id>", methods=["GET"])
def api_get_attachment(attachment_id):
    auth_error = _assert_api_token()
    if auth_error:
        return auth_error
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", attachment_id):
        return jsonify({"status": "error", "message": "Invalid attachment id"}), 400
    try:
        attachment = get_attachment_details(attachment_id)
        if attachment is None:
            return jsonify({"status": "error", "message": "Attachment not found"}), 404
        return jsonify({"status": "success", "attachment": attachment})
    except SupabaseStoreError:
        app.logger.exception("Could not load attachment detail")
        return jsonify({"status": "error", "message": "Could not load attachment detail"}), 503


@app.route("/api/attachments/<attachment_id>/ocr-retry", methods=["POST"])
def api_retry_attachment_ocr(attachment_id):
    auth_error = _assert_api_token()
    if auth_error:
        return auth_error
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", attachment_id):
        return jsonify({"status": "error", "message": "Invalid attachment id"}), 400

    try:
        attachment = get_attachment_details(attachment_id)
        if attachment is None:
            return jsonify({"status": "error", "message": "Attachment not found"}), 404

        latest = latest_ocr_result(attachment_id)
        if latest and latest.get("status") != "failed":
            return jsonify({"status": "error", "message": "Only failed OCR results can be retried"}), 409
        attempt_number = (latest.get("attempt_number", 0) if latest else 0) + 1
        engine = f"ai:{provider()}" if provider() else "ai"
        raw_text = ""
        try:
            if not ai_enabled():
                raise AIOcrError("AI OCR is not configured (set AI_PROVIDER and AI_API_KEY)")
            max_mb = float(os.getenv("AI_MAX_MB", "15"))
            if attachment.get("file_size", 0) > max_mb * 1024 * 1024:
                raise AIOcrError(f"File is larger than the AI OCR limit of {max_mb:g} MB")
            data = download_attachment(attachment["storage_bucket"], attachment["storage_path"])
            raw_text, engine = extract_text_with_ai(
                attachment["file_name"], attachment.get("mime_type"), data,
            )
            extracted_fields = _structured_fields(raw_text, engine)
            required_fields = {"vendor", "date", "currency", "subtotal", "tax", "total", "category", "lineItems"}
            if not required_fields.issubset(extracted_fields):
                raise AIOcrError("AI OCR returned invalid invoice JSON")
            result = create_ocr_result({
                "attachment_id": attachment_id,
                "attempt_number": attempt_number,
                "status": "completed",
                "engine": engine,
                "raw_text": raw_text,
                "extracted_fields": extracted_fields,
                "error_message": None,
            })
            update_attachment(attachment_id, {"processing_status": "ocr_completed"})
            return jsonify({"status": "success", "ocr_result": result, "processing_status": "ocr_completed"})
        except AIOcrError as exc:
            result = create_ocr_result({
                "attachment_id": attachment_id,
                "attempt_number": attempt_number,
                "status": "failed",
                "engine": engine,
                "raw_text": raw_text,
                "extracted_fields": {},
                "error_message": str(exc)[:1000],
            })
            update_attachment(attachment_id, {"processing_status": "failed"})
            return jsonify({"status": "success", "ocr_result": result, "processing_status": "failed"})
    except SupabaseStoreError:
        app.logger.exception("Could not retry OCR for attachment")
        return jsonify({"status": "error", "message": "Could not retry OCR"}), 503


@app.route("/api/attachments/<attachment_id>/ocr-result", methods=["PATCH"])
def api_update_ocr_result(attachment_id):
    auth_error = _assert_api_token()
    if auth_error:
        return auth_error
    if not re.fullmatch(r"[0-9a-fA-F-]{36}", attachment_id):
        return jsonify({"status": "error", "message": "Invalid attachment id"}), 400

    payload = request.get_json(silent=True)
    if not isinstance(payload, dict):
        return jsonify({"status": "error", "message": "Request body must be an object"}), 400
    fields = payload.get("extracted_fields")
    if not isinstance(fields, dict):
        return jsonify({"status": "error", "message": "extracted_fields must be an object"}), 400

    try:
        latest = latest_ocr_result(attachment_id)
        if latest is None:
            return jsonify({"status": "error", "message": "OCR result not found"}), 404

        line_items = fields.get("lineItems")
        valid_amount = lambda value: isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)
        if (
            not all(isinstance(fields.get(name), str) for name in ("vendor", "documentNumber", "date", "currency", "category"))
            or not all(valid_amount(fields.get(name)) for name in ("subtotal", "tax", "total"))
            or not isinstance(line_items, list)
            or len(line_items) > 500
            or any(
                not isinstance(item, dict)
                or not isinstance(item.get("description"), str)
                or not valid_amount(item.get("amount"))
                for item in line_items
            )
        ):
            return jsonify({"status": "error", "message": "OCR fields have an invalid format"}), 400

        updated = update_ocr_result(attachment_id, latest["id"], fields)
        if updated is None:
            return jsonify({"status": "error", "message": "OCR result not found"}), 404
        return jsonify({"status": "success", "ocr_result": updated})
    except SupabaseStoreError:
        app.logger.exception("Could not update OCR review fields")
        return jsonify({"status": "error", "message": "Could not save OCR fields"}), 503


@app.errorhandler(413)
def request_too_large(_error):
    return jsonify({"status": "error", "message": "Email payload exceeds the configured size limit"}), 413


# Vercel's Python runtime imports this callable.
application = app


if __name__ == "__main__":
    port = int(os.getenv("PORT", "5000"))
    debug = os.getenv("FLASK_DEBUG", "false").lower() == "true"
    app.run(host="0.0.0.0", port=port, debug=debug)
