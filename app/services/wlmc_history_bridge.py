"""Read-only WLMC Extended API v0.1.1. No redirects, proxies or SQL fallback."""
import base64
from datetime import datetime
from decimal import Decimal
import hashlib
import hmac
import http.client
import ipaddress
import json
import os
import secrets
import time
from urllib.parse import urlencode

from flask import current_app


class BridgeError(RuntimeError):
    """Messages are controlled by this module, never remote content."""

    def __init__(self, message, *, authenticated=None):
        super().__init__(message)
        self.authenticated = authenticated


class CheckpointError(BridgeError):
    """Source identity/coverage needs operator review."""


class _Transient(BridgeError):
    pass


class Bridge:
    MONITOR_ROUTES = frozenset({"health", "capabilities", "provider", "status", "queue", "repair/status"})

    def __init__(self, ip, key, timeout=10):
        try:
            self.ip = str(ipaddress.IPv4Address(ip))
            self.key = base64.b64decode(key, validate=True)
            if len(self.key) != 32:
                raise ValueError()
        except (ValueError, TypeError):
            raise BridgeError("Configure a fixed IPv4 address and valid 32-byte WLMC API key") from None
        self.timeout = timeout

    def _mac(self, data):
        return base64.b64encode(hmac.digest(self.key, data, hashlib.sha256)).decode("ascii")

    def _get(self, params, *, route="history"):
        if route != "history" and (route not in self.MONITOR_ROUTES or params):
            raise BridgeError("Invalid bridge monitoring route")
        target = "/api/v1/" + route
        if params or route == "history":
            target += "?" + urlencode(params)
        nonce, stamp = secrets.token_hex(16), str(int(time.time()))
        sig = self._mac(f"GET\n{target}\n{stamp}\n{nonce}".encode("ascii"))
        conn = http.client.HTTPConnection(self.ip, 4567, timeout=self.timeout)
        try:
            conn.request("GET", target, headers={
                "X-WLMC-Time": stamp, "X-WLMC-Nonce": nonce, "X-WLMC-Signature": sig,
                "Connection": "close",
            })
            res = conn.getresponse()
            body = res.read(16777217)
            if len(body) > 16777216:
                raise BridgeError("Bridge response too large")
            given = res.getheader("X-WLMC-Response", "")
            expected = self._mac(f"{nonce}\n{res.status}\n".encode("ascii") + body)
            if not given or not given.isascii() or not hmac.compare_digest(given, expected):
                raise BridgeError("Bridge response signature invalid", authenticated=False)
            if res.status in (408, 429, 500, 502, 503, 504):
                raise _Transient(f"Bridge temporarily unavailable (HTTP {res.status})", authenticated=True)
            if res.status != 200:
                raise BridgeError(f"Bridge rejected read request (HTTP {res.status})", authenticated=True)
            try:
                data = json.loads(body.decode("utf-8"), parse_float=Decimal)
            except (UnicodeError, ValueError):
                raise BridgeError("Bridge response is not valid JSON", authenticated=True) from None
            if not isinstance(data, dict):
                raise BridgeError("Unexpected bridge payload", authenticated=True)
            return data
        except (OSError, http.client.HTTPException):
            raise _Transient("Bridge connection interrupted or unreachable") from None
        finally:
            conn.close()

    def read(self, route):
        """Allowlisted monitoring GET, one attempt. Caller handles cache and backoff."""
        if route not in self.MONITOR_ROUTES:
            raise BridgeError("Invalid bridge monitoring route")
        return self._get({}, route=route)

    def get(self, **params):
        if set(params) - {"after_id", "through_id", "limit", "from", "to"}:
            raise BridgeError("Invalid bridge history parameters")
        for attempt in range(3):
            try:
                return self._get(params)
            except _Transient:
                if attempt == 2:
                    raise
                time.sleep(0.25 * (attempt + 1))


def connect_bridge(timeout=10):
    # Never put the key into Flask config, user_config.json, templates, or backups.
    return Bridge(current_app.config.get("WLMC_API_HOST"), os.environ.get("WLMC_API_KEY"), timeout=timeout)


def local_timestamp(value):
    if isinstance(value, datetime):
        result = value
    elif isinstance(value, str):
        result = datetime.fromisoformat(value)
    else:
        raise ValueError("Invalid timestamp")
    if result.tzinfo is not None:
        raise ValueError("Expected a naive database timestamp")
    return result


def canonical_row(row, fields):
    """Type-stable evidence comparison, retaining null vs empty and decimal precision."""
    if not isinstance(row, dict) or set(row) != set(fields):
        raise BridgeError("History row does not contain the 19 canonical fields")
    value = dict(row)
    for key in ("ID", "trackID", "song_type", "id_subcat", "id_genre"):
        item = value[key]
        if item is None and key in {"id_subcat", "id_genre"}:
            continue
        if type(item) is not int or item < 0:
            raise BridgeError("Invalid history identifier or song type")
    try:
        value["date_played"] = str(local_timestamp(value["date_played"]))
        if value["duration"] is not None:
            if isinstance(value["duration"], bool):
                raise ValueError()
            number = Decimal(str(value["duration"]))
            if not number.is_finite() or number < 0 or abs(number.as_tuple().exponent) > 100:
                raise ValueError()
            # format(..., "f") avoids Decimal.normalize()'s context rounding.
            rendered = format(number, "f")
            value["duration"] = ("0" if number.is_zero() else rendered.rstrip("0").rstrip(".") if "." in rendered else rendered)
    except (ArithmeticError, ValueError, TypeError):
        raise BridgeError("Invalid history timestamp or reported duration") from None
    for key in fields:
        if value[key] is not None and type(value[key]) not in (str, int):
            raise BridgeError("Unexpected history metadata type")
    return value


def validate_page(page, after, limit, through, fields, expected_anchor=None):
    """Verify boundaries and full anchor; a filtered empty page is not an empty table."""
    required = {"rows", "next_after_id", "has_more", "through_id", "max_id", "min_id",
                "oldest_available", "anchor", "missing_fields", "timezone",
                "checkpoint_missing", "ids_reversed"}
    if not isinstance(page, dict) or not required <= page.keys():
        raise CheckpointError("Incomplete history page; source review required")
    if page["timezone"] != "America/New_York":
        raise CheckpointError("Unexpected history timezone; source review required")
    if any(type(page[k]) is not bool for k in ("has_more", "checkpoint_missing", "ids_reversed")):
        raise CheckpointError("Invalid history flags; source review required")
    if page["ids_reversed"] or page["checkpoint_missing"]:
        raise CheckpointError("History checkpoint missing or IDs moved backwards; source review required")
    maximum, minimum, high = page["max_id"], page["min_id"], page["through_id"]
    if maximum is None and minimum is None:
        raise CheckpointError("RadioDJ history is empty; coverage cannot be verified")
    if (any(type(x) is not int for x in (maximum, minimum, high, page["next_after_id"]))
            or minimum <= 0 or minimum > maximum or not after <= high <= maximum
            or (through is not None and high != through) or (through is None and high != maximum)):
        raise CheckpointError("History boundary changed or is inconsistent; source review required")
    try:
        local_timestamp(page["oldest_available"])
    except (ValueError, TypeError):
        raise CheckpointError("Invalid oldest history timestamp; source review required") from None
    missing = page["missing_fields"]
    if (not isinstance(missing, list) or any(not isinstance(k, str) or k not in fields for k in missing)
            or set(missing) & {"ID", "date_played", "trackID", "title", "song_type"}):
        raise CheckpointError("History schema is incompatible; source review required")
    anchor = page["anchor"]
    if after:
        if minimum > after or anchor is None or canonical_row(anchor, fields)["ID"] != after:
            raise CheckpointError("History anchor expired or missing; source review required")
        if expected_anchor is not None and canonical_row(anchor, fields) != canonical_row(expected_anchor, fields):
            raise CheckpointError("History anchor changed between pages; source review required")
    elif anchor is not None:
        raise CheckpointError("Unexpected initial history anchor; source review required")
    rows = page["rows"]
    if not isinstance(rows, list) or len(rows) > limit:
        raise CheckpointError("Invalid history page size; source review required")
    cursor = after
    for row in rows:
        normalized = canonical_row(row, fields)
        identity = normalized["ID"]
        if not max(cursor, minimum - 1) < identity <= high or any(row[k] is not None for k in missing):
            raise CheckpointError("History row outside cursor/schema bounds; source review required")
        cursor = identity
    if cursor != page["next_after_id"] or (page["has_more"] and len(rows) != limit):
        raise CheckpointError("Inconsistent history cursor; source review required")
    return page
