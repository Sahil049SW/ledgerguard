"""LedgerGuard HTTP API on stdlib http.server.

Webhooks, reconciliation and approvals all run in this one process against one LedgerGuardEngine,
so they share its per-customer locks. Don't run reconciliation from a separate cron process:
schedule it as `POST /reconcile` against this server instead.

    STRIPE_API_KEY=sk_... STRIPE_WEBHOOK_SECRET=whsec_... LEDGERGUARD_ADMIN_TOKEN=... \
        python3 -m src.api --db ledger.db --port 8080

Routes
    GET  /health
    POST /webhooks/stripe                   Stripe-Signature HMAC; 200 projected|duplicate_ignored|ignored_event_type,
                                            401 bad signature, 400 malformed event, 502 Stripe API failure
    POST /reconcile                         admin; JSON body {"auto_restore_payers": bool} optional
    POST /repairs/{repair_id}/approve       admin
    GET  /entitlements/{customer_id}        admin

Admin routes require `Authorization: Bearer <admin_token>` when an admin token is configured.
"""
import argparse
import hmac
import json
import logging
import os
import re
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Dict, Optional, Tuple
from urllib.parse import unquote

from src.ledger_engine import LedgerGuardEngine
from src.reconciler import LedgerReconciler, ReconciliationAborted
from src.report import build_report, render_markdown, write_report
from src.stripe_adapter import StripeAPIError, StripeHTTPClient

log = logging.getLogger("ledgerguard.api")

MAX_BODY_BYTES = 1024 * 1024  # Stripe events are far smaller; refuse anything bigger before reading it.
DEFAULT_REQUEST_TIMEOUT = 10.0  # seconds a connection may sit idle or stall mid-request before it is dropped

_APPROVE = re.compile(r"^/repairs/([^/]+)/approve$")
_ENTITLEMENT = re.compile(r"^/entitlements/([^/]+)$")


class ApiError(Exception):
    def __init__(self, status: HTTPStatus, message: str):
        super().__init__(message)
        self.status = status


class LedgerGuardServer(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(
        self,
        address: Tuple[str, int],
        engine: LedgerGuardEngine,
        reconciler: Optional[LedgerReconciler] = None,
        admin_token: Optional[str] = None,
        report_dir: Optional[str] = None,
        request_timeout: Optional[float] = DEFAULT_REQUEST_TIMEOUT,
    ):
        super().__init__(address, LedgerGuardHandler)
        self.request_timeout = request_timeout  # applied to each connection's socket; None disables it
        self.engine = engine
        self.reconciler = reconciler or LedgerReconciler(engine)
        self.admin_token = admin_token
        self.report_dir = report_dir


class LedgerGuardHandler(BaseHTTPRequestHandler):
    server: LedgerGuardServer
    protocol_version = "HTTP/1.1"

    def setup(self) -> None:
        # One thread serves each connection, so a client that connects and goes quiet (or trickles a body)
        # would hold a thread forever. StreamRequestHandler turns `timeout` into a socket timeout.
        self.timeout = self.server.request_timeout
        super().setup()

    def do_GET(self) -> None:
        self._dispatch("GET")

    def do_POST(self) -> None:
        self._dispatch("POST")

    def _dispatch(self, method: str) -> None:
        path = self.path.split("?", 1)[0]
        try:
            for header in self.headers.get_all("Transfer-Encoding") or []:
                if any(token.strip().lower() not in ("", "identity") for token in header.split(",")):
                    self.close_connection = True
                    raise ApiError(HTTPStatus.BAD_REQUEST, "chunked Transfer-Encoding is not supported")
            status, body = self._route(method, path)
        except ApiError as exc:
            status, body = exc.status, {"error": str(exc)}
        except StripeAPIError as exc:
            # Fail fast: the caller (Stripe, a scheduler, an operator) should retry, never accept partial work.
            # A reconciliation that died partway reports what it had already committed, so it is not invisible.
            log.warning("Stripe API failure on %s %s: %s", method, path, exc)
            status, body = HTTPStatus.BAD_GATEWAY, {"error": str(exc)}
            if isinstance(exc, ReconciliationAborted):
                body["partial"] = exc.partial
        except Exception:
            log.exception("Unhandled error on %s %s", method, path)
            status, body = HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "internal error"}
        self._send_json(status, body)

    def _route(self, method: str, path: str) -> Tuple[HTTPStatus, Dict[str, Any]]:
        routes = {
            "/health": ("GET", self._health),
            "/webhooks/stripe": ("POST", self._webhook),
            "/reconcile": ("POST", self._reconcile),
        }
        if path in routes:
            allowed, handler = routes[path]
            self._require_method(method, allowed)
            return handler()

        match = _APPROVE.match(path)
        if match:
            self._require_method(method, "POST")
            return self._approve(match.group(1))

        match = _ENTITLEMENT.match(path)
        if match:
            self._require_method(method, "GET")
            return self._entitlement(unquote(match.group(1)))

        raise ApiError(HTTPStatus.NOT_FOUND, f"no route for {path}")

    # --- routes -------------------------------------------------------------------------------

    def _health(self):
        return HTTPStatus.OK, {"status": "ok"}

    def _webhook(self):
        raw = self._read_body()
        signature = self.headers.get("Stripe-Signature", "")
        engine = self.server.engine
        if not signature or not engine.verify_signature(raw, signature):
            raise ApiError(HTTPStatus.UNAUTHORIZED, "Invalid Stripe webhook signature")
        try:
            event_type = json.loads(raw).get("type", "")
            if not event_type.startswith("customer.subscription."):
                # The engine projects subscriptions only; acknowledge other events so Stripe stops retrying.
                return HTTPStatus.OK, {"result": "ignored_event_type"}
            result = engine.ingest_webhook(raw, signature)
        except StripeAPIError:
            raise
        except (ValueError, KeyError, TypeError, AttributeError) as exc:  # malformed JSON / missing event fields
            raise ApiError(HTTPStatus.BAD_REQUEST, f"malformed Stripe event: {exc!r}")
        return HTTPStatus.OK, {"result": result}

    def _reconcile(self):
        self._require_admin()
        options = self._read_json()
        auto_restore = options.get("auto_restore_payers", True)
        if not isinstance(auto_restore, bool):
            raise ApiError(HTTPStatus.BAD_REQUEST, "auto_restore_payers must be a boolean")

        reconciler = self.server.reconciler
        report = build_report(reconciler, reconciler.run_reconciliation(auto_restore_payers=auto_restore))
        body = {"report": report, "markdown": render_markdown(report)}
        if self.server.report_dir:
            md_path, json_path = write_report(report, self.server.report_dir)
            body["files"] = {"markdown": str(md_path), "json": str(json_path)}
        return HTTPStatus.OK, body

    def _approve(self, raw_id: str):
        self._require_admin()
        self._read_body()  # drain any body so keep-alive stays in sync
        if not raw_id.isdigit():
            raise ApiError(HTTPStatus.NOT_FOUND, f"repair {raw_id!r} not found")
        try:
            return HTTPStatus.OK, self.server.reconciler.approve_repair(int(raw_id))
        except ValueError as exc:
            raise ApiError(HTTPStatus.NOT_FOUND, str(exc))

    def _entitlement(self, customer_id: str):
        self._require_admin()
        ent = self.server.engine.get_entitlement(customer_id)
        if ent is None:
            raise ApiError(HTTPStatus.NOT_FOUND, f"no entitlement for customer {customer_id!r}")
        return HTTPStatus.OK, ent

    # --- helpers ------------------------------------------------------------------------------

    def _require_method(self, method: str, allowed: str) -> None:
        if method != allowed:
            raise ApiError(HTTPStatus.METHOD_NOT_ALLOWED, f"use {allowed}")

    def _require_admin(self) -> None:
        token = self.server.admin_token
        if not token:
            return
        supplied = self.headers.get("Authorization", "")
        if not hmac.compare_digest(supplied.encode("utf-8"), f"Bearer {token}".encode("utf-8")):
            raise ApiError(HTTPStatus.UNAUTHORIZED, "admin token required")

    def _read_body(self) -> bytes:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid Content-Length")
        if length < 0:
            raise ApiError(HTTPStatus.BAD_REQUEST, "invalid Content-Length")
        if length > MAX_BODY_BYTES:
            self.close_connection = True  # don't read it; drop the connection after replying
            raise ApiError(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, f"body exceeds {MAX_BODY_BYTES} bytes")
        if not length:
            return b""
        try:
            return self.rfile.read(length)
        except TimeoutError:  # the client stopped sending mid-body
            self.close_connection = True
            raise ApiError(HTTPStatus.REQUEST_TIMEOUT, "timed out reading request body")

    def _read_json(self) -> Dict[str, Any]:
        raw = self._read_body()
        if not raw.strip():
            return {}
        try:
            data = json.loads(raw)
        except ValueError:
            raise ApiError(HTTPStatus.BAD_REQUEST, "body must be JSON")
        if not isinstance(data, dict):
            raise ApiError(HTTPStatus.BAD_REQUEST, "body must be a JSON object")
        return data

    def _send_json(self, status: HTTPStatus, body: Dict[str, Any]) -> None:
        payload = json.dumps(body, sort_keys=True).encode("utf-8")
        self.send_response(status)
        if status >= 400:
            # The request body may be unread; close rather than let it corrupt the next request on this socket.
            self.send_header("Connection", "close")
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt: str, *args: Any) -> None:
        log.info("%s - %s", self.address_string(), fmt % args)


def serve_in_thread(server: LedgerGuardServer) -> threading.Thread:
    """Run the server in a daemon thread (tests, embedding). A short poll keeps shutdown() fast."""
    thread = threading.Thread(
        target=server.serve_forever, kwargs={"poll_interval": 0.05}, name="ledgerguard-api", daemon=True
    )
    thread.start()
    return thread


def main(argv=None) -> None:
    parser = argparse.ArgumentParser(description="LedgerGuard HTTP API")
    parser.add_argument("--db", default="ledger.db")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--report-dir", default=None, help="also write each /reconcile report here")
    parser.add_argument(
        "--request-timeout", type=float, default=DEFAULT_REQUEST_TIMEOUT,
        help="seconds before an idle or stalled connection is dropped (default: %(default)s)",
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    webhook_secret = os.environ.get("STRIPE_WEBHOOK_SECRET")
    if not webhook_secret:
        parser.error("set STRIPE_WEBHOOK_SECRET")
    admin_token = os.environ.get("LEDGERGUARD_ADMIN_TOKEN")
    if not admin_token:
        log.warning("LEDGERGUARD_ADMIN_TOKEN not set: admin routes are unauthenticated (bind to localhost only)")

    engine = LedgerGuardEngine(args.db, webhook_secret, StripeHTTPClient())  # reads STRIPE_API_KEY
    server = LedgerGuardServer(
        (args.host, args.port), engine, admin_token=admin_token, report_dir=args.report_dir,
        request_timeout=args.request_timeout,
    )
    log.info("LedgerGuard listening on http://%s:%d", *server.server_address[:2])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
