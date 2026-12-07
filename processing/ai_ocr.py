"""OCR through a vision-capable AI API (Gemini, OpenAI or Anthropic/Claude).

Uses only the standard library (urllib), so no extra dependency is needed.

Settings (environment / .env):
    AI_PROVIDER   gemini | openai | anthropic     (empty = AI disabled)
    AI_API_KEY    the provider's API key
    AI_MODEL      model name (optional, a default is used per provider)
    AI_BASE_URL   override the API address (optional; proxies, testing)
    AI_TIMEOUT    seconds to wait for the API (default 60)
    AI_MAX_MB     largest file to send (default 15)
"""
import base64
import json
import os
import urllib.error
import urllib.request

ACCOUNTING_CATEGORIES = (
    "Office Supplies, Software & Cloud, Travel & Transport, Meals & Entertainment, "
    "Professional Services, Utilities & Rent, Other Expense"
)


def _prompt(filename):
    return " ".join([
        f"Document filename: {filename}",
        "Read this invoice or receipt and extract its accounting details.",
        "Use the printed final total including taxes, and use an ISO YYYY-MM-DD date.",
        "Use CAD when the document does not make its currency clear.",
        "Extract the printed invoice number or receipt number when present; otherwise omit documentNumber.",
        f"Choose the closest category from this schema: {ACCOUNTING_CATEGORIES}.",
        "Do not infer values that are not present. Use an empty string for an unreadable vendor or date, and 0 for an unreadable amount.",
        "Include line items only when they can be read reliably. Keep separately printed discounts, coupons, and instant savings as separate negative line items; do not redistribute them into product prices.",
        "Return only one valid JSON object with this shape: "
        '{"vendor":"","date":"","currency":"CAD","subtotal":0,"tax":0,"total":0,"category":"Other Expense","lineItems":[{"description":"","amount":0}]}. '
        "Use numbers for amounts, an array for lineItems, one of the listed categories for category, and no Markdown fences or extra text.",
    ])

# Defaults are editable via AI_MODEL; model names change over time.
DEFAULT_MODELS = {
    "gemini": "gemini-3.5-flash",
}
DEFAULT_URLS = {
    "gemini": "https://generativelanguage.googleapis.com/v1beta",
}


class AIOcrError(Exception):
    pass


def provider():
    return os.getenv("AI_PROVIDER", "").strip().lower()


def ai_enabled():
    return provider() in DEFAULT_MODELS and bool(os.getenv("AI_API_KEY"))


def _post(url, headers, body):
    req = urllib.request.Request(
        url, data=json.dumps(body).encode(), method="POST",
        headers={"Content-Type": "application/json", **headers},
    )
    try:
        with urllib.request.urlopen(req, timeout=float(os.getenv("AI_TIMEOUT", "60"))) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors="replace")[:300]
        raise AIOcrError(f"API returned HTTP {exc.code}: {detail}") from None
    except (urllib.error.URLError, TimeoutError) as exc:
        raise AIOcrError(f"could not reach the API: {getattr(exc, 'reason', exc)}") from None


def _gemini(model, key, base, mime, b64, filename):
    data = _post(
        f"{base}/models/{model}:generateContent",
        {"x-goog-api-key": key},
        {
            "contents": [{"role": "user", "parts": [
                {"text": _prompt(filename)},
                {"inline_data": {"mime_type": mime, "data": b64}},
            ]}],
            "generationConfig": {"responseMimeType": "application/json"},
        },
    )
    parts = data["candidates"][0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts)


def _openai(model, key, base, mime, b64, filename):
    uri = f"data:{mime};base64,{b64}"
    if mime == "application/pdf":
        doc = {"type": "file", "file": {"filename": filename or "document.pdf", "file_data": uri}}
    else:
        doc = {"type": "image_url", "image_url": {"url": uri}}
    data = _post(
        f"{base}/chat/completions",
        {"Authorization": f"Bearer {key}"},
        {"model": model, "response_format": {"type": "json_object"}, "messages": [{"role": "user", "content": [{"type": "text", "text": _prompt(filename)}, doc]}]},
    )
    return data["choices"][0]["message"]["content"] or ""


def _anthropic(model, key, base, mime, b64, filename):
    kind = "document" if mime == "application/pdf" else "image"
    data = _post(
        f"{base}/messages",
        {"x-api-key": key, "anthropic-version": "2023-06-01"},
        {"model": model, "max_tokens": 4096, "messages": [{"role": "user", "content": [
            {"type": kind, "source": {"type": "base64", "media_type": mime, "data": b64}},
            {"type": "text", "text": _prompt(filename)},
        ]}]},
    )
    return "".join(b.get("text", "") for b in data["content"] if b.get("type") == "text")


def ai_extract_text(filename, mime, data):
    """Send one image/PDF to the configured AI and return the transcribed text."""
    if not ai_enabled():
        raise AIOcrError("AI is not configured (set AI_PROVIDER and AI_API_KEY)")
    max_mb = float(os.getenv("AI_MAX_MB", "15"))
    if len(data) > max_mb * 1024 * 1024:
        raise AIOcrError(f"file is larger than {max_mb:g} MB")

    name = provider()
    model = os.getenv("AI_MODEL") or DEFAULT_MODELS[name]
    base = (os.getenv("AI_BASE_URL") or DEFAULT_URLS[name]).rstrip("/")
    key = os.getenv("AI_API_KEY")
    b64 = base64.b64encode(data).decode()

    try:
        if name == "gemini":
            text = _gemini(model, key, base, mime, b64, filename)
        elif name == "openai":
            text = _openai(model, key, base, mime, b64, filename)
        else:
            text = _anthropic(model, key, base, mime, b64, filename)
    except (KeyError, IndexError, TypeError):
        raise AIOcrError("unexpected response format from the API") from None
    return text.strip()
