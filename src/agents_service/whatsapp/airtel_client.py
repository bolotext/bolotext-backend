"""Thin Airtel IQ SMS client (httpx, no SDK). SMS only; mirrors the slice of
`TwilioClient` that the SMS send path uses, so the service can pick either.

[TO CONFIRM] The endpoint, payload field names and response shape below follow
Airtel IQ's prepaid-SMS REST API as best recalled; verify against the API doc
Airtel issued for your account before enabling real sending. Dry-run is the default.
"""

import asyncio
import uuid
from dataclasses import dataclass

import httpx
from agents_service.whatsapp.twilio_client import TwilioError
from common.log_utils import setup_logger

logger = setup_logger(__name__)

_SEND_URL = "https://iqsms.airtel.in/api/v1/send-prepaid-sms"  # [TO CONFIRM]
_RETRY_STATUSES = {429, 500, 502, 503, 504}
_MAX_ATTEMPTS = 3


class AirtelError(TwilioError):
    """Subclasses TwilioError so the shared send/refresh error handling covers both providers."""


@dataclass(frozen=True)
class AirtelConfig:
    """One organization's resolved Airtel settings (password already decrypted)."""

    username: str = ""
    password: str = ""
    customer_id: str = ""
    entity_id: str = ""  # DLT Principal Entity ID
    sender_id: str = ""  # DLT-registered header / source address
    dlt_template_id: str = ""  # default DLT content template id
    dry_run: bool = True
    default_country_code: str = "91"

    @property
    def complete(self) -> bool:
        return all((self.username, self.password, self.customer_id, self.entity_id, self.sender_id))

    @property
    def simulated(self) -> bool:
        return self.dry_run or not self.complete


class AirtelClient:
    def __init__(self, config: AirtelConfig):
        self.config = config
        self.dry_run = config.simulated

    async def verify_credentials(self) -> str:
        """Airtel exposes no side-effect-free auth check, so this only validates that
        every required field is saved. A real send is the true test.
        """
        if self.dry_run and not self.config.complete:
            return "Simulated (dry-run)"
        if not self.config.complete:
            raise AirtelError("Airtel needs username, password, customer ID, DLT entity ID and sender ID")
        return f"Airtel credentials saved for customer {self.config.customer_id} (not verified with Airtel until the first send)"

    async def fetch_message(self, message_id: str) -> dict[str, str] | None:
        """No delivery-report lookup is wired for Airtel yet; None = status unknown."""
        return None

    async def send_message(self, *, to: str, sender: str, body: str | None = None, dlt_template_id: str = "", **_: object) -> str:
        """Returns Airtel's message request id. `sender` is ignored in favour of the org's DLT sender ID."""
        if self.dry_run:
            logger.info("[dry-run] Airtel SMS to=%s", to[-4:].rjust(len(to), "*"))
            return f"DRY{uuid.uuid4().hex}"
        payload = {
            "customerId": self.config.customer_id,
            "destinationAddress": [to.lstrip("+")],
            "message": body or "",
            "sourceAddress": self.config.sender_id,
            "messageType": "SERVICE_IMPLICIT",
            "dltTemplateId": dlt_template_id or self.config.dlt_template_id,
            "entityId": self.config.entity_id,
        }
        last: AirtelError | None = None
        for attempt in range(1, _MAX_ATTEMPTS + 1):
            try:
                async with httpx.AsyncClient(timeout=20.0) as http:
                    resp = await http.post(_SEND_URL, json=payload, auth=(self.config.username, self.config.password))
            except httpx.HTTPError as e:
                last = AirtelError(f"Network error talking to Airtel: {e}", retryable=True)
            else:
                try:
                    data = resp.json() if resp.content else {}
                except ValueError:
                    data = {}
                if resp.status_code < 300 and isinstance(data, dict):
                    mid = data.get("messageRequestId") or data.get("requestId") or data.get("id")
                    if mid:
                        return str(mid)
                    last = AirtelError(f"Airtel accepted the request but returned no message id: {str(data)[:200]}")
                else:
                    msg = data.get("message") or data.get("error") if isinstance(data, dict) else None
                    last = AirtelError(
                        str(msg or f"Airtel HTTP {resp.status_code}"),
                        code=resp.status_code,
                        retryable=resp.status_code in _RETRY_STATUSES,
                    )
            if not last.retryable or attempt == _MAX_ATTEMPTS:
                break
            await asyncio.sleep(0.5 * 2 ** (attempt - 1))
        assert last is not None
        raise last
