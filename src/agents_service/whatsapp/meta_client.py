"""Thin client for the WhatsApp Business Platform (Meta Cloud API, httpx, no SDK).
Mirrors the slice of `TwilioClient` the WhatsApp path uses, so the service can pick either.

Docs: https://developers.facebook.com/documentation/business-messaging/whatsapp/overview
      https://developers.facebook.com/documentation/business-messaging/whatsapp/templates/overview

- Send:      POST /{phone_number_id}/messages            (Bearer access token)
- Templates: POST/GET/DELETE /{waba_id}/message_templates
- Delivery status is only pushed by Meta to a webhook (there is no status lookup API),
  so `fetch_message` returns None; see `service.apply_meta_webhook`.
Dry-run is the default; nothing leaves the process.
"""

import asyncio
import re
import uuid
from dataclasses import dataclass

import httpx
from agents_service.whatsapp.twilio_client import TwilioError
from common.log_utils import setup_logger

logger = setup_logger(__name__)

DEFAULT_API_VERSION = "v21.0"
_BASE = "https://graph.facebook.com"
_RETRY_STATUSES = {429, 500, 502, 503, 504}
_MAX_ATTEMPTS = 3
_VAR_RE = re.compile(r"\{\{\s*([^{}\s]+)\s*\}\}")


class MetaError(TwilioError):
    """Subclasses TwilioError so the shared send/refresh error handling covers every provider."""


@dataclass(frozen=True)
class MetaConfig:
    """One organization's resolved Meta Cloud API settings (secrets stored as-is)."""

    access_token: str = ""
    phone_number_id: str = ""
    waba_id: str = ""
    api_version: str = DEFAULT_API_VERSION
    dry_run: bool = True
    default_country_code: str = "91"

    @property
    def complete(self) -> bool:
        return bool(self.access_token and self.phone_number_id and self.waba_id)

    @property
    def simulated(self) -> bool:
        return self.dry_run or not self.complete


def to_meta_body(body: str, variables: list[str]) -> str:
    """Rewrites `{{field}}` placeholders to Meta's positional `{{1}}`, `{{2}}`… (in order of `variables`)."""
    index = {v: i + 1 for i, v in enumerate(variables)}
    return _VAR_RE.sub(lambda m: "{{%d}}" % index[m.group(1)] if m.group(1) in index else m.group(0), body)


class MetaClient:
    def __init__(self, config: MetaConfig):
        self.config = config
        self.dry_run = config.simulated

    def _url(self, path: str) -> str:
        return f"{_BASE}/{self.config.api_version or DEFAULT_API_VERSION}/{path.lstrip('/')}"

    async def _request(self, method: str, path: str, **kwargs) -> dict:
        headers = {"Authorization": f"Bearer {self.config.access_token}"}  # never logged
        last: MetaError | None = None
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                async with httpx.AsyncClient(timeout=20.0) as http:
                    resp = await http.request(method, self._url(path), headers=headers, **kwargs)
            except httpx.HTTPError as e:
                last = MetaError(f"Network error talking to Meta: {type(e).__name__}", retryable=True)
            else:
                try:
                    body = resp.json() if resp.content else {}
                except ValueError:
                    body = {}
                if resp.status_code < 300:
                    return body if isinstance(body, dict) else {}
                err = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else {}
                detail = err.get("error_user_msg") or err.get("message") or f"Meta HTTP {resp.status_code}"
                last = MetaError(
                    str(detail), code=err.get("code") or resp.status_code, retryable=resp.status_code in _RETRY_STATUSES
                )
            if not last.retryable or attempt == _MAX_ATTEMPTS:
                break
            await asyncio.sleep(0.5 * 2 ** (attempt - 1))
        assert last is not None
        raise last

    async def fetch_message(self, message_id: str) -> dict[str, str] | None:
        """Meta has no message-status lookup; delivery statuses arrive on the webhook. None = unknown."""
        return None

    async def verify_credentials(self) -> str:
        """Reads the phone number and the WABA with the saved token; returns a human label."""
        if self.dry_run and not self.config.complete:
            return "Simulated (dry-run)"
        if not self.config.complete:
            raise MetaError("Meta needs the access token, phone number ID and WhatsApp Business Account ID")
        if self.config.dry_run:
            return "Simulated (dry-run)"
        phone = await self._request("GET", self.config.phone_number_id, params={"fields": "display_phone_number,verified_name"})
        await self._request("GET", self.config.waba_id, params={"fields": "name"})
        label = " · ".join(str(x) for x in (phone.get("verified_name"), phone.get("display_phone_number")) if x)
        return label or self.config.phone_number_id

    # ---- messages ----
    async def send_message(
        self,
        *,
        to: str,
        template_name: str = "",
        language: str = "en",
        params: list[str] | None = None,
        param_names: list[str] | None = None,
        text: str = "",
        **_: object,
    ) -> str:
        """Sends one template message (or, inside the 24h window, plain text); returns the `wamid…` id.
        `to` is E.164 (`+91…`); Meta wants digits only."""
        if self.dry_run:
            logger.info("[dry-run] Meta WhatsApp to=%s template=%s", to[-4:].rjust(len(to), "*"), template_name or "-")
            return f"DRY{uuid.uuid4().hex}"
        payload: dict = {"messaging_product": "whatsapp", "recipient_type": "individual", "to": to.lstrip("+")}
        if template_name:
            template: dict = {"name": template_name, "language": {"code": language}}
            if params:
                # Templates written with named variables ({{first_name}}) need `parameter_name`.
                named = bool(param_names) and not all(n.isdigit() for n in param_names or [])
                template["components"] = [
                    {
                        "type": "body",
                        "parameters": [
                            {"type": "text", "text": str(p) or "-", **({"parameter_name": param_names[i]} if named else {})}
                            for i, p in enumerate(params)
                        ],
                    }
                ]
            payload.update(type="template", template=template)
        else:
            payload.update(type="text", text={"body": text, "preview_url": False})
        res = await self._request("POST", f"{self.config.phone_number_id}/messages", json=payload)
        msgs = res.get("messages") or []
        if not msgs or not msgs[0].get("id"):
            raise MetaError("Meta accepted the request but returned no message id")
        return str(msgs[0]["id"])

    # ---- templates (Message Templates API on the WABA) ----
    async def create_template(
        self, *, name: str, language: str, category: str, body: str, samples: list[str]
    ) -> tuple[str, str]:
        """Creates the template and submits it for review. `body` already uses `{{1}}…`.
        Returns (template id, status). Dry-run returns a fake id, already approved."""
        if self.dry_run:
            return f"DRY{uuid.uuid4().hex[:20]}", "APPROVED"
        component: dict = {"type": "BODY", "text": body}
        if samples:
            component["example"] = {"body_text": [samples]}
        res = await self._request(
            "POST",
            f"{self.config.waba_id}/message_templates",
            json={"name": name, "language": language, "category": category.upper(), "components": [component]},
        )
        return str(res["id"]), str(res.get("status") or "PENDING")

    async def list_templates(self) -> list[dict]:
        """Every message template in the WABA: [{sid, name, language, body, variables, approval_status,
        category, rejection_reason, unsupported}] (`sid` = Meta's template id). Only the BODY text and its
        variables are used; templates whose HEADER is media or whose BUTTONS take variables are flagged
        `unsupported` because sends here fill the body only. Dry-run returns two samples."""
        if self.dry_run:
            return [
                {"sid": "DRYSAMPLE000000000001", "name": "sample_appointment", "language": "en",
                 "body": "Your appointment is coming up on {{1}} at {{2}}", "variables": ["1", "2"],
                 "approval_status": "approved", "category": "utility", "rejection_reason": None, "unsupported": None},
                {"sid": "DRYSAMPLE000000000002", "name": "sample_greeting", "language": "en",
                 "body": "Hello {{1}}, thanks for choosing us.", "variables": ["1"],
                 "approval_status": "pending", "category": "marketing", "rejection_reason": None, "unsupported": None},
            ]  # fmt: skip
        out: list[dict] = []
        params: dict | None = {
            "fields": "id,name,status,category,language,components,rejected_reason", "limit": 100,
        }
        path = f"{self.config.waba_id}/message_templates"
        for _ in range(10):  # up to 1000 templates
            res = await self._request("GET", path, params=params)
            for t in res.get("data") or []:
                comps = t.get("components") or []
                body = next((c.get("text") or "" for c in comps if c.get("type") == "BODY"), "")
                names = list(dict.fromkeys(_VAR_RE.findall(body)))
                unsupported = None
                for c in comps:
                    if c.get("type") == "HEADER" and (c.get("format") or "TEXT") != "TEXT":
                        unsupported = "has a media header"
                    elif c.get("type") == "HEADER" and _VAR_RE.search(c.get("text") or ""):
                        unsupported = "has a header variable"
                    elif c.get("type") == "BUTTONS" and any(_VAR_RE.search(b.get("url") or "") for b in c.get("buttons") or []):
                        unsupported = "has a button variable"
                reason = t.get("rejected_reason")
                out.append({
                    "sid": str(t["id"]), "name": t.get("name") or str(t["id"]), "language": t.get("language") or "en",
                    "body": body, "variables": names, "approval_status": str(t.get("status") or "PENDING").lower(),
                    "category": (t.get("category") or "").lower() or None,
                    "rejection_reason": None if not reason or reason == "NONE" else str(reason), "unsupported": unsupported,
                })  # fmt: skip
            nxt = (res.get("paging") or {}).get("cursors", {}).get("after") if (res.get("paging") or {}).get("next") else None
            if not nxt:
                break
            params = {**(params or {}), "after": nxt}
        return out

    async def approval_status(self, template_id: str) -> tuple[str, str | None]:
        """Returns (Meta status, rejection reason). Dry-run auto-approves."""
        if self.dry_run or template_id.startswith("DRY"):
            return "APPROVED", None
        res = await self._request("GET", template_id, params={"fields": "status,rejected_reason"})
        reason = res.get("rejected_reason")
        return str(res.get("status") or "PENDING"), (None if not reason or reason == "NONE" else str(reason))

    async def delete_template(self, name: str) -> None:
        if self.dry_run:
            return
        await self._request("DELETE", f"{self.config.waba_id}/message_templates", params={"name": name})
