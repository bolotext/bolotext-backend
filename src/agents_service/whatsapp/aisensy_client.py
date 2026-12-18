"""Thin AiSensy client (httpx, no SDK) for WhatsApp template messages. Mirrors the
slice of `TwilioClient` the WhatsApp send path uses, so the service can pick either.

AiSensy's public docs describe one send endpoint: the API Campaign API
(`POST /campaign/t1/api/v2`). A message is sent through a *Live API campaign* that is
linked to an approved template in the AiSensy dashboard, so templates and their
approval are managed in AiSensy, not here. Auth is the campaign API key in the JSON
body. The success response schema, error codes and any status/webhook API are not
documented [TO CONFIRM with AiSensy], so delivery status is unknown after a send.
Dry-run is the default; nothing leaves the process.
"""

import asyncio
import uuid
from dataclasses import dataclass

import httpx
from agents_service.whatsapp.twilio_client import TwilioError
from common.log_utils import setup_logger

logger = setup_logger(__name__)

_SEND_URL = "https://backend.aisensy.com/campaign/t1/api/v2"
_RETRY_STATUSES = {429, 500, 502, 503, 504}
_MAX_ATTEMPTS = 3


class AiSensyError(TwilioError):
    """Subclasses TwilioError so the shared send/refresh error handling covers every provider."""


@dataclass(frozen=True)
class AiSensyConfig:
    """One organization's resolved AiSensy settings."""

    api_key: str = ""
    dry_run: bool = True
    default_country_code: str = "91"

    @property
    def complete(self) -> bool:
        return bool(self.api_key)

    @property
    def simulated(self) -> bool:
        return self.dry_run or not self.complete


class AiSensyClient:
    def __init__(self, config: AiSensyConfig):
        self.config = config
        self.dry_run = config.simulated

    async def verify_credentials(self) -> str:
        """AiSensy documents no side-effect-free auth check, so this only validates that a
        key is saved. A real send is the true test."""
        if self.dry_run and not self.config.complete:
            return "Simulated (dry-run)"
        if not self.config.complete:
            raise AiSensyError("AiSensy needs the campaign API key")
        return "AiSensy API key saved (not verified with AiSensy until the first send)"

    async def fetch_message(self, message_id: str) -> dict[str, str] | None:
        """No delivery-status lookup is documented for AiSensy; None = status unknown."""
        return None

    async def send_message(
        self,
        *,
        to: str,
        campaign_name: str,
        user_name: str,
        params: list[str] | None = None,
        media_url: str = "",
        media_filename: str = "",
        source: str = "",
        **_: object,
    ) -> str:
        """Sends one template message through a Live API campaign; returns a reference id.
        `to` includes the country code (`+91…`). The payload carries the API key, so it is never logged."""
        if self.dry_run:
            logger.info("[dry-run] AiSensy WhatsApp to=%s campaign=%s", to[-4:].rjust(len(to), "*"), campaign_name)
            return f"DRY{uuid.uuid4().hex}"
        payload: dict = {
            "apiKey": self.config.api_key,
            "campaignName": campaign_name,
            "destination": to if to.startswith("+") else f"+{to}",
            "userName": user_name or "-",
            "templateParams": list(params or []),
        }
        if source:
            payload["source"] = source
        if media_url:
            payload["media"] = {"url": media_url, "filename": media_filename or "file"}
        last: AiSensyError | None = None
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                async with httpx.AsyncClient(timeout=20.0) as http:
                    resp = await http.post(_SEND_URL, json=payload)
            except httpx.HTTPError as e:
                last = AiSensyError(f"Network error talking to AiSensy: {type(e).__name__}", retryable=True)
            else:
                if resp.status_code < 300:
                    try:
                        data = resp.json() if resp.content else {}
                    except ValueError:
                        data = {}
                    mid = None
                    if isinstance(data, dict):
                        mid = data.get("id") or data.get("messageId") or data.get("message_id") or data.get("submitted_message_id")
                    # The success body is undocumented; keep a local reference when it carries no id.
                    return str(mid) if mid else f"aisensy-{uuid.uuid4().hex}"
                detail = (resp.text or "").strip()[:200]
                last = AiSensyError(
                    f"AiSensy rejected the request ({resp.status_code}){': ' + detail if detail else ''}",
                    code=resp.status_code,
                    retryable=resp.status_code in _RETRY_STATUSES,
                )
            if last is not None and (not last.retryable or attempt == _MAX_ATTEMPTS):
                raise last
            await asyncio.sleep(0.5 * 2 ** (attempt - 1))
        raise last or AiSensyError("AiSensy send failed")
