"""Read-only PMM metrics queries (VictoriaMetrics behind PMM's /prometheus proxy). Standard library only.

Reads metrics only; never touches PMM's inventory or settings API. Arguments are in seconds, the
timestamps in `export` results are in milliseconds. Credentials come from PMM_URL, PMM_USER and
PMM_PASS and never appear in an error message.
"""
import base64
import http.client
import json
import math
import os
import ssl
import urllib.error
import urllib.parse
import urllib.request

QUERY_PATH = "/prometheus/api/v1/query"
EXPORT_PATH = "/prometheus/api/v1/export"   # live check: PMM 3.11's proxy allows both routes
TIMEOUT_S = 60


class PmmError(RuntimeError):
    pass


def _context():
    ctx = ssl.create_default_context()
    # Verification is off only because the lab server's certificate is self-signed (lab use only).
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def _get(path, params):
    try:
        base, user, password = os.environ["PMM_URL"], os.environ["PMM_USER"], os.environ["PMM_PASS"]
    except KeyError as e:
        raise PmmError(f"environment variable {e.args[0]} is not set") from None
    auth = base64.b64encode(f"{user}:{password}".encode()).decode()
    url = f"{base.rstrip('/')}{path}?{urllib.parse.urlencode(params, doseq=True)}"
    req = urllib.request.Request(url, headers={"Authorization": f"Basic {auth}"})
    try:
        with urllib.request.urlopen(req, timeout=TIMEOUT_S, context=_context()) as r:
            status = r.status
            try:
                return r.read()
            except (http.client.HTTPException, OSError):
                raise PmmError(f"truncated or unreadable response (HTTP {status}) from {path}") from None
    except urllib.error.HTTPError as e:
        raise PmmError(f"HTTP {e.code} from {path}") from None
    except (urllib.error.URLError, http.client.HTTPException, OSError) as e:
        raise PmmError(f"cannot reach PMM for {path}: {type(e).__name__}") from None


def _num(x):
    return f"{x:.6f}".rstrip("0").rstrip(".") if isinstance(x, float) else str(x)


def query(expr, at=None):
    """Instant query. `at` is a Unix time in seconds (default: now). Returns the result list.

    A range selector such as `m[5m]` returns a matrix (series with a `values` list).
    """
    params = {"query": expr}
    if at is not None:
        params["time"] = _num(at)
    body = _get(QUERY_PATH, params)
    try:
        doc = json.loads(body)
    except ValueError:
        raise PmmError(f"{QUERY_PATH} returned a body that is not JSON") from None
    if not isinstance(doc, dict) or doc.get("status") != "success":
        detail = doc.get("error", "no error text") if isinstance(doc, dict) else "unexpected body"
        raise PmmError(f"{QUERY_PATH} reported an error: {detail}")
    if doc.get("isPartial"):
        raise PmmError(f"{QUERY_PATH} returned partial results")
    result = (doc.get("data") or {}).get("result")
    if not isinstance(result, list):
        raise PmmError(f"{QUERY_PATH} response has no result list")
    return result


def _timestamp(t):
    if isinstance(t, bool) or not isinstance(t, (int, float)):
        raise TypeError("timestamp is not a number")
    return int(t)


def export(selector, start, end):
    """Raw samples of every series matching `selector` between start and end (Unix seconds).

    Returns [(labels, timestamps_ms, values)]. A null value (NaN) comes back as float('nan').
    """
    if end < start:
        raise ValueError("end is before start")
    body = _get(EXPORT_PATH, {"match[]": selector, "start": _num(start), "end": _num(end)})
    series = []
    for line in body.decode("utf-8", "replace").splitlines():
        if not line.strip():
            continue
        try:
            doc = json.loads(line)
        except ValueError:
            raise PmmError(f"{EXPORT_PATH} returned a line that is not JSON") from None
        if not isinstance(doc, dict):
            raise PmmError(f"{EXPORT_PATH} returned an unexpected line")
        if doc.get("status") == "error":
            raise PmmError(f"{EXPORT_PATH} reported an error: {doc.get('error', 'no error text')}")
        if doc.get("isPartial"):
            raise PmmError(f"{EXPORT_PATH} returned partial results")
        timestamps, values = doc.get("timestamps"), doc.get("values")
        if not isinstance(timestamps, list) or not isinstance(values, list) or len(timestamps) != len(values):
            raise PmmError(f"{EXPORT_PATH} returned a series with mismatched timestamps and values")
        try:
            series.append((doc.get("metric", {}), [_timestamp(t) for t in timestamps],
                           [math.nan if v is None else float(v) for v in values]))
        except (TypeError, ValueError, OverflowError):
            raise PmmError(f"{EXPORT_PATH} returned a series with a malformed number") from None
    return series
