"""Reserve a CMS Notification_Log decision before touching a delivery transport."""

from __future__ import annotations

import json
from typing import Any, Dict, Optional
from urllib.parse import quote, urlencode

from synapse.module_api import ModuleApi

from synapse_pangea_chat.cms_http import cms_request, service_headers
from synapse_pangea_chat.config import PangeaChatConfig
from synapse_pangea_chat.notice_delivery.request import DecisionContext, NoticeRequest


class DeliveryLogError(Exception):
    """No send may follow an uncertain reservation."""


class DeliveryConflict(DeliveryLogError):
    """A run/person is already reserved or belongs to another notice."""


def _cms_error(payload: Any) -> str:
    """The CMS's own words for a refusal, so the log names the cause. Only its
    error messages are read, never the request; one that holds an "@" is
    withheld, since it could be quoting an address back."""
    errors = payload.get("errors") if isinstance(payload, dict) else None
    messages = [
        str(error["message"])[:200]
        for error in (errors if isinstance(errors, list) else [])[:3]
        if isinstance(error, dict) and error.get("message")
    ]
    if not messages:
        return "no error message"
    return "; ".join(
        "[withheld: holds an @]" if "@" in message else message for message in messages
    )


class DeliveryLog:
    def __init__(self, api: ModuleApi, config: PangeaChatConfig):
        self._http = api.http_client
        self._reactor = api._hs.get_reactor()
        self._url = config.cms_base_url.rstrip("/") + "/api/notification-log"
        self._headers = service_headers(config.cms_service_api_key, json_body=True)

    async def _request(
        self,
        method: str,
        suffix: str = "",
        body: Optional[Dict[str, Any]] = None,
        *,
        collection: str = "notification-log",
    ):
        if collection not in {"notification-log", "activities-v2"}:
            raise ValueError("Unsupported notice CMS collection")
        code, raw = await cms_request(
            self._http,
            method,
            self._url.removesuffix("notification-log") + collection + suffix,
            self._headers,
            max_bytes=256_000,
            body=body,
            timeout_seconds=20,
            reactor=self._reactor,
        )
        try:
            payload = json.loads(raw)
        except (ValueError, UnicodeDecodeError) as error:
            raise DeliveryLogError(f"CMS returned non-JSON ({code})") from error
        return code, payload

    @staticmethod
    def _context(req: NoticeRequest) -> DecisionContext:
        # Reservation and finish run only for requests the module records itself;
        # a caller-owned record never reaches here (deliver.py).
        if req.log is None:
            raise DeliveryLogError(
                "Decision context is required unless the caller owns the record"
            )
        return req.log

    @staticmethod
    def _decision(req: NoticeRequest) -> Dict[str, Any]:
        log = DeliveryLog._context(req)
        return {
            "outcome": "send",
            "category": req.category,
            "variant": req.variant,
            "copy_key": log.copy_key,
            "channel": "none",
            "notice_event_id": req.notice_event_id,
            "notice_room_id": req.notice_room_id,
            "delivery": {"status": "pending"},
        }

    async def reserve(self, req: NoticeRequest) -> tuple[str, Optional[Dict[str, Any]]]:
        log = self._context(req)
        row = {
            "run": log.run,
            "subject": {
                "kind": "account",
                "subject_id": req.user_id,
                "matrix_user_id": req.user_id,
            },
            "state": log.state,
            "decision": self._decision(req),
        }
        status, payload = await self._request("POST", body=row)
        if 200 <= status < 300:
            doc = payload.get("doc", payload)
            if not doc.get("id"):
                raise DeliveryLogError("CMS reservation returned no id")
            return str(doc["id"]), None
        if status not in (400, 409):
            raise DeliveryLogError(f"CMS reservation failed ({status})")
        # Read after any conflict-shaped response. A failed create must never be
        # retried here: a timeout could have committed the reservation already.
        key = self._decision_key(log.run["run_id"], req.user_id)
        code, found = await self._request(
            "GET", "?" + urlencode({"where[decision_key][equals]": key, "limit": 1})
        )
        docs = found.get("docs", [])
        if code != 200 or len(docs) != 1:
            raise DeliveryLogError(f"CMS reservation rejected ({status})")
        doc = docs[0]
        decision = doc["decision"]
        for field in (
            "category",
            "variant",
            "notice_event_id",
            "notice_room_id",
            "copy_key",
        ):
            if decision.get(field) != row["decision"][field]:
                raise DeliveryConflict(
                    "Run/person already belongs to a different notice"
                )
        delivery = decision.get("delivery") or {}
        if delivery.get("status") != "complete":
            raise DeliveryConflict(
                "Delivery is pending or uncertain; reconcile before any resend"
            )
        return str(doc["id"]), delivery["response"]

    @staticmethod
    def _decision_key(run_id: str, user_id: str) -> str:
        # The CMS keys a row by its run and subject (computeDecisionKey); the
        # subject of a row this module writes is the account.
        return json.dumps([run_id, user_id], separators=(",", ":"), ensure_ascii=False)

    async def get(self, record_id: str) -> Optional[Dict[str, Any]]:
        """The row with this id, or None when the CMS has none."""
        status, payload = await self._request(
            "GET", "/" + quote(record_id, safe="") + "?depth=0"
        )
        if status == 404:
            return None
        if status != 200 or not isinstance(payload, dict):
            raise DeliveryLogError(f"CMS row read failed ({status})")
        return payload

    async def find(self, run_id: str, user_id: str) -> Optional[Dict[str, Any]]:
        """The row this module reserved for a run and person, or None."""
        key = self._decision_key(run_id, user_id)
        status, found = await self._request(
            "GET",
            "?"
            + urlencode({"where[decision_key][equals]": key, "limit": 1, "depth": 0}),
        )
        docs = found.get("docs") if isinstance(found, dict) else None
        if status != 200 or not isinstance(docs, list):
            raise DeliveryLogError(f"CMS row lookup failed ({status})")
        return docs[0] if docs else None

    @staticmethod
    def finished(
        decision: Dict[str, Any], result: Dict[str, Any], status: str
    ) -> Dict[str, Any]:
        """``decision`` as a delivery's result finishes it, with the record at ``status``."""
        # Device tokens, bodies and addresses must never enter Notification_Log.
        # The recipient's id stays out too: the row's subject holds it, and the
        # CMS refuses a delivery record holding any "@" (#414).
        safe = {
            key: result[key]
            for key in (
                "category",
                "channel",
                "reason",
                "email",
                "push_rule_installed",
            )
        }
        push = result.get("push")
        safe["push"] = (
            {key: push[key] for key in ("attempted", "sent", "failed")}
            if push
            else None
        )
        sent = result["channel"] in {"email", "push", "in_app"}
        return {
            **decision,
            "outcome": "send" if sent else "skip",
            "channel": result["channel"] if sent else "none",
            "no_send_reason": None if sent else result["reason"],
            "delivery": {"status": status, "response": safe},
        }

    async def update(self, record_id: str, decision: Dict[str, Any]) -> None:
        status, payload = await self._request(
            "PATCH", "/" + quote(record_id, safe=""), {"decision": decision}
        )
        if not 200 <= status < 300:
            raise DeliveryLogError(
                f"CMS delivery update failed ({status}): {_cms_error(payload)}"
            )

    async def finish(
        self, record_id: str, req: NoticeRequest, result: Dict[str, Any]
    ) -> None:
        await self.update(
            record_id,
            self.finished(
                self._decision(req), result, result.get("log_status", "complete")
            ),
        )
