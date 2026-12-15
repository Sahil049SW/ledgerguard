"""Stripe REST client for LedgerGuard, stdlib only (urllib). Implements StripeClientProtocol.

    client = StripeHTTPClient()  # reads STRIPE_API_KEY
    engine = LedgerGuardEngine("ledger.db", webhook_secret, client)

Subscriptions are normalized to the shape the engine and reconciler use:
    {"id", "customer", "plan", "status", "created"}

`plan` must be one of PLAN_MRR's keys. It is resolved from the first subscription item's price,
in this order: `price_to_plan[price.id]`, then `price.lookup_key`, then `price.metadata["plan"]`.
A price that maps to none of them raises StripeAPIError rather than silently booking $0 MRR.
LedgerGuard models one plan per subscription, so any further items (add-ons) are ignored.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Dict, List, Optional

from src.ledger_engine import PLAN_MRR

DEFAULT_BASE_URL = "https://api.stripe.com/v1"


class StripeAPIError(RuntimeError):
    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message if status is None else f"Stripe API error {status}: {message}")
        self.status = status


class StripeNotFound(StripeAPIError, LookupError):
    """404. Also a LookupError, which LedgerReconciler reads as "this subscription does not exist"."""


class StripeHTTPClient:
    def __init__(
        self,
        api_key: Optional[str] = None,
        *,
        price_to_plan: Optional[Dict[str, str]] = None,
        base_url: str = DEFAULT_BASE_URL,
        stripe_version: Optional[str] = None,
        page_size: int = 100,
        timeout: float = 10.0,
        urlopen: Callable[..., Any] = urllib.request.urlopen,
    ):
        self.api_key = api_key or os.environ.get("STRIPE_API_KEY")
        if not self.api_key:
            raise ValueError("Stripe API key missing: pass api_key or set STRIPE_API_KEY")
        if not 1 <= page_size <= 100:
            raise ValueError("page_size must be between 1 and 100 (Stripe's list limit)")
        self.price_to_plan = dict(price_to_plan or {})
        self.base_url = base_url.rstrip("/")
        self.stripe_version = stripe_version
        self.page_size = page_size
        self.timeout = timeout
        self._urlopen = urlopen

    def retrieve_subscription(self, sub_id: str) -> Dict[str, Any]:
        if not sub_id:
            raise StripeNotFound("No such subscription: ''", 404)
        return self._normalize(self._get(f"/subscriptions/{urllib.parse.quote(sub_id, safe='')}"))

    def list_subscriptions(self) -> List[Dict[str, Any]]:
        """Every subscription, canceled ones included, following Stripe's starting_after pagination."""
        params = {"status": "all", "limit": str(self.page_size)}
        subs: List[Dict[str, Any]] = []
        while True:
            page = self._get("/subscriptions", params)
            data = page.get("data") or []
            subs.extend(self._normalize(s) for s in data)
            if not page.get("has_more") or not data:
                return subs
            params["starting_after"] = data[-1]["id"]

    def _get(self, path: str, params: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
        url = self.base_url + path + (f"?{urllib.parse.urlencode(params)}" if params else "")
        headers = {"Authorization": f"Bearer {self.api_key}", "Accept": "application/json"}
        if self.stripe_version:
            headers["Stripe-Version"] = self.stripe_version
        request = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with self._urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read().decode("utf-8"))
        except urllib.error.HTTPError as exc:
            error_cls = StripeNotFound if exc.code == 404 else StripeAPIError
            raise error_cls(_error_message(exc), exc.code) from exc
        except urllib.error.URLError as exc:
            raise StripeAPIError(f"network error: {exc.reason}") from exc

    def _normalize(self, sub: Dict[str, Any]) -> Dict[str, Any]:
        customer = sub["customer"]
        if isinstance(customer, dict):  # expanded customer object
            customer = customer["id"]
        items = (sub.get("items") or {}).get("data") or []
        if not items:
            raise StripeAPIError(f"subscription {sub['id']} has no items to map to a plan")
        price = items[0].get("price") or {}
        return {
            "id": sub["id"],
            "customer": customer,
            "plan": self._plan_for(price, sub["id"]),
            "status": sub["status"],
            "created": int(sub.get("created") or 0),
        }

    def _plan_for(self, price: Dict[str, Any], sub_id: str) -> str:
        price_id = price.get("id")
        if price_id in self.price_to_plan:
            return self.price_to_plan[price_id]
        for candidate in (price.get("lookup_key"), (price.get("metadata") or {}).get("plan")):
            if candidate in PLAN_MRR:
                return candidate
        raise StripeAPIError(
            f"cannot map price {price_id!r} on subscription {sub_id} to a LedgerGuard plan "
            f"({', '.join(PLAN_MRR)}); set its lookup_key or pass price_to_plan"
        )


def _error_message(exc: urllib.error.HTTPError) -> str:
    try:
        return json.loads(exc.read().decode("utf-8"))["error"]["message"]
    except Exception:
        return str(exc.reason)
