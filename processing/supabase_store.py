"""Small server-side Supabase REST/Storage adapter for InvoiceFlowDemo."""
import json
import os
import re
from urllib.error import HTTPError, URLError
from urllib.parse import quote, urlencode, urlsplit, urlunsplit
from urllib.request import Request, urlopen


class SupabaseStoreError(RuntimeError):
    pass


def _config():
    base_url = os.getenv("SUPABASE_URL", "").strip().rstrip("/")
    # Prefer the current secret key. The legacy service-role key remains supported.
    api_key = (os.getenv("SUPABASE_SECRET_KEY") or os.getenv("SUPABASE_SERVICE_ROLE_KEY") or "").strip()
    if not base_url or not api_key:
        raise SupabaseStoreError("Supabase is not configured (set SUPABASE_URL and a server-side key)")
    return base_url, api_key


def _request(method, path, *, query=None, body=None, extra_headers=None):
    base_url, api_key = _config()
    url = f"{base_url}{path}"
    if query:
        url += "?" + urlencode(query, doseq=True, safe="(),.*")
    headers = {
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Accept": "application/json",
    }
    if body is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(body, ensure_ascii=False).encode("utf-8")
    if extra_headers:
        headers.update(extra_headers)
    req = Request(url, data=body, headers=headers, method=method)
    try:
        with urlopen(req, timeout=float(os.getenv("SUPABASE_HTTP_TIMEOUT", "30"))) as response:
            raw = response.read()
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        raise SupabaseStoreError(f"Supabase returned HTTP {exc.code}: {detail}") from None
    except (URLError, TimeoutError) as exc:
        raise SupabaseStoreError(f"Could not reach Supabase: {getattr(exc, 'reason', exc)}") from None
    if not raw:
        return None
    try:
        return json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return raw.decode("utf-8", errors="replace")


def _rest(table, method, *, query=None, body=None, prefer=None):
    headers = {"Prefer": prefer} if prefer else None
    return _request(method, f"/rest/v1/{table}", query=query, body=body, extra_headers=headers)


def find_email_by_provider_id(provider_message_id):
    if not provider_message_id:
        return None
    rows = _rest("emails", "GET", query={
        "select": "id,processing_status",
        "provider_message_id": f"eq.{provider_message_id}",
        "limit": "1",
    })
    return rows[0] if rows else None


def create_email(email):
    rows = _rest("emails", "POST", body=email, prefer="return=representation")
    if not rows:
        raise SupabaseStoreError("Supabase did not return the created email record")
    return rows[0]


def update_email(email_id, values):
    _rest("emails", "PATCH", query={"id": f"eq.{email_id}"}, body=values, prefer="return=minimal")


def find_attachment_by_hash(file_hash):
    rows = _rest("attachments", "GET", query={
        "select": "*",
        "file_hash": f"eq.{file_hash}",
        "limit": "1",
    })
    return rows[0] if rows else None


def upload_attachment(bucket, storage_path, content_type, data):
    base_url, api_key = _config()
    encoded_path = "/".join(quote(part, safe="") for part in storage_path.split("/"))
    url = f"{base_url}/storage/v1/object/{quote(bucket, safe='')}/{encoded_path}"
    req = Request(url, data=data, method="POST", headers={
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
        "Content-Type": content_type or "application/octet-stream",
        "x-upsert": "true",
    })
    try:
        with urlopen(req, timeout=float(os.getenv("SUPABASE_HTTP_TIMEOUT", "30"))) as response:
            response.read()
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:1000]
        raise SupabaseStoreError(f"Supabase Storage returned HTTP {exc.code}: {detail}") from None
    except (URLError, TimeoutError) as exc:
        raise SupabaseStoreError(f"Could not upload attachment: {getattr(exc, 'reason', exc)}") from None


def download_attachment(bucket, storage_path):
    base_url, api_key = _config()
    encoded_path = "/".join(quote(part, safe="") for part in storage_path.split("/"))
    url = f"{base_url}/storage/v1/object/{quote(bucket, safe='')}/{encoded_path}"
    req = Request(url, headers={
        "apikey": api_key,
        "Authorization": f"Bearer {api_key}",
    }, method="GET")
    try:
        with urlopen(req, timeout=float(os.getenv("SUPABASE_HTTP_TIMEOUT", "30"))) as response:
            return response.read()
    except HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace")[:500]
        raise SupabaseStoreError(f"Supabase Storage returned HTTP {exc.code}: {detail}") from None
    except (URLError, TimeoutError) as exc:
        raise SupabaseStoreError(f"Could not download attachment: {getattr(exc, 'reason', exc)}") from None


def create_attachment(attachment):
    rows = _rest("attachments", "POST", body=attachment, prefer="return=representation")
    if rows:
        return rows[0]
    # Another webhook may have inserted the same hash concurrently.
    existing = find_attachment_by_hash(attachment["file_hash"])
    if existing:
        return existing
    raise SupabaseStoreError("Supabase did not return the created attachment record")


def update_attachment(attachment_id, values):
    _rest("attachments", "PATCH", query={"id": f"eq.{attachment_id}"}, body=values, prefer="return=minimal")


def link_email_attachment(email_id, attachment_id, source_field=None):
    _rest(
        "email_attachments",
        "POST",
        body={"email_id": email_id, "attachment_id": attachment_id, "source_field": source_field},
        prefer="resolution=ignore-duplicates,return=minimal",
    )


def latest_ocr_result(attachment_id):
    rows = _rest("ocr_results", "GET", query={
        "select": "*",
        "attachment_id": f"eq.{attachment_id}",
        "order": "attempt_number.desc",
        "limit": "1",
    })
    return rows[0] if rows else None


def create_ocr_result(result):
    rows = _rest("ocr_results", "POST", body=result, prefer="return=representation")
    if not rows:
        raise SupabaseStoreError("Supabase did not return the OCR result record")
    return rows[0]


def update_ocr_result(attachment_id, result_id, extracted_fields):
    rows = _rest("ocr_results", "PATCH", query={
        "id": f"eq.{result_id}",
        "attachment_id": f"eq.{attachment_id}",
    }, body={"extracted_fields": extracted_fields}, prefer="return=representation")
    return rows[0] if rows else None


def _signed_url(bucket, storage_path):
    encoded_path = "/".join(quote(part, safe="") for part in storage_path.split("/"))
    result = _request(
        "POST",
        f"/storage/v1/object/sign/{quote(bucket, safe='')}/{encoded_path}",
        body={"expiresIn": int(os.getenv("SIGNED_URL_TTL_SECONDS", "600"))},
    )
    signed = result.get("signedURL") or result.get("signedUrl") if isinstance(result, dict) else None
    if signed:
        base_url, _ = _config()
        parts = urlsplit(signed)
        path = parts.path
        if path.startswith("/object/"):
            path = f"/storage/v1{path}"
        if parts.scheme and parts.netloc:
            signed = urlunsplit(parts._replace(path=path))
        else:
            signed = urlunsplit(("", "", path, parts.query, parts.fragment))
            signed = f"{base_url}{signed}"
    return signed


def get_email_details(email_id):
    emails = _rest("emails", "GET", query={
        "select": "*", "id": f"eq.{email_id}", "limit": "1",
    })
    if not emails:
        return None
    email = emails[0]
    links = _rest("email_attachments", "GET", query={
        "select": "attachment_id,source_field,created_at",
        "email_id": f"eq.{email_id}",
        "order": "created_at.asc",
    })
    attachments = []
    for link in links:
        rows = _rest("attachments", "GET", query={
            "select": "*", "id": f"eq.{link['attachment_id']}", "limit": "1",
        })
        if not rows:
            continue
        attachment = rows[0]
        results = _rest("ocr_results", "GET", query={
            "select": "*",
            "attachment_id": f"eq.{attachment['id']}",
            "order": "attempt_number.desc",
            "limit": "1",
        })
        attachment["source_field"] = link.get("source_field")
        attachment["ocr_result"] = results[0] if results else None
        try:
            attachment["signed_url"] = _signed_url(attachment["storage_bucket"], attachment["storage_path"])
        except SupabaseStoreError:
            attachment["signed_url"] = None
        attachments.append(attachment)
    email["attachments"] = attachments
    return email


def get_attachment_details(attachment_id):
    rows = _rest("attachments", "GET", query={
        "select": "*", "id": f"eq.{attachment_id}", "limit": "1",
    })
    if not rows:
        return None
    attachment = rows[0]
    links = _rest("email_attachments", "GET", query={
        "select": "email_id,source_field,created_at",
        "attachment_id": f"eq.{attachment_id}",
        "order": "created_at.asc",
    })
    emails = []
    for link in links:
        email_rows = _rest("emails", "GET", query={
            "select": "id,sender_email,subject,received_at,processing_status",
            "id": f"eq.{link['email_id']}",
            "limit": "1",
        })
        if email_rows:
            emails.append({**email_rows[0], "source_field": link.get("source_field")})
    attachment["emails"] = emails
    attachment["ocr_result"] = latest_ocr_result(attachment_id)
    try:
        attachment["signed_url"] = _signed_url(attachment["storage_bucket"], attachment["storage_path"])
    except SupabaseStoreError:
        attachment["signed_url"] = None
    return attachment


def _safe_search_text(value):
    return re.sub(r"[^A-Za-z0-9@._+\-\s]", " ", value or "").strip()[:100]


def _search_filter(fields, value):
    return "(" + ",".join(f"{field}.ilike.*{value}*" for field in fields) + ")"


def list_emails(limit=50, offset=0, search="", status=""):
    query = {
        "select": "id,provider_message_id,sender_email,subject,received_at,processing_status,error_message,created_at",
        "order": "received_at.desc",
        "limit": str(limit),
        "offset": str(offset),
    }
    safe_search = _safe_search_text(search)
    if safe_search:
        query["or"] = _search_filter(("sender_email", "subject"), safe_search)
    if status and status != "all":
        query["processing_status"] = f"eq.{status}"
    rows = _rest("emails", "GET", query=query)
    email_ids = [email["id"] for email in rows]
    if not email_ids:
        return rows
    links = _rest("email_attachments", "GET", query={
        "select": "email_id,attachment_id",
        "email_id": f"in.({','.join(email_ids)})",
    })
    attachment_ids = list({link["attachment_id"] for link in links})
    attachment_rows = _rest("attachments", "GET", query={
        "select": "id,file_name,file_hash,mime_type,file_size,processing_status",
        "id": f"in.({','.join(attachment_ids)})",
    }) if attachment_ids else []
    attachments_by_id = {attachment["id"]: attachment for attachment in attachment_rows}
    attachments_by_email = {email_id: [] for email_id in email_ids}
    for link in links:
        attachment = attachments_by_id.get(link["attachment_id"])
        if attachment:
            attachments_by_email[link["email_id"]].append(attachment)
    for email in rows:
        email["attachments"] = attachments_by_email[email["id"]]
    return rows


def list_attachments(limit=100, offset=0, search=""):
    query = {
        "select": "id,file_hash,file_name,mime_type,file_size,storage_bucket,storage_path,processing_status,created_at",
        "order": "created_at.desc",
        "limit": str(limit),
        "offset": str(offset),
    }
    safe_search = _safe_search_text(search)
    if safe_search:
        email_rows = _rest("emails", "GET", query={
            "select": "id",
            "or": _search_filter(("sender_email", "subject"), safe_search),
            "limit": "1000",
        })
        matching_email_ids = [email["id"] for email in email_rows]
        matching_attachment_ids = []
        if matching_email_ids:
            matching_links = _rest("email_attachments", "GET", query={
                "select": "attachment_id",
                "email_id": f"in.({','.join(matching_email_ids)})",
            })
            matching_attachment_ids = list({link["attachment_id"] for link in matching_links})
        filters = [f"file_name.ilike.*{safe_search}*"]
        if matching_attachment_ids:
            filters.append(f"id.in.({','.join(matching_attachment_ids)})")
        query["or"] = f"({','.join(filters)})"
    rows = _rest("attachments", "GET", query=query)
    attachment_ids = [attachment["id"] for attachment in rows]
    if not attachment_ids:
        return rows
    links = _rest("email_attachments", "GET", query={
        "select": "email_id,attachment_id",
        "attachment_id": f"in.({','.join(attachment_ids)})",
    })
    email_ids = list({link["email_id"] for link in links})
    email_rows = _rest("emails", "GET", query={
        "select": "id,sender_email,subject,received_at",
        "id": f"in.({','.join(email_ids)})",
    }) if email_ids else []
    emails_by_id = {email["id"]: email for email in email_rows}
    links_by_attachment = {attachment_id: [] for attachment_id in attachment_ids}
    for link in links:
        email = emails_by_id.get(link["email_id"])
        if email:
            links_by_attachment[link["attachment_id"]].append(email)
    results = _rest("ocr_results", "GET", query={
        "select": "id,attachment_id,status,engine,attempt_number,processed_at",
        "attachment_id": f"in.({','.join(attachment_ids)})",
        "order": "attempt_number.desc",
    })
    results_by_attachment = {}
    for result in results:
        results_by_attachment.setdefault(result["attachment_id"], result)
    for attachment in rows:
        email_rows = links_by_attachment[attachment["id"]]
        attachment["emails"] = email_rows
        attachment["email_id"] = email_rows[0]["id"] if email_rows else None
        attachment["email_subject"] = email_rows[0].get("subject") if email_rows else None
        attachment["sender_email"] = email_rows[0].get("sender_email") if email_rows else None
        attachment["received_at"] = email_rows[0].get("received_at") if email_rows else attachment["created_at"]
        attachment["email_count"] = len(email_rows)
        attachment["ocr_result"] = results_by_attachment.get(attachment["id"])
    return rows
