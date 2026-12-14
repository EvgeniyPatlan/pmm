import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from urllib.parse import parse_qs, urlparse

import pytest

from spike import pmmq
from spike.pmmq import PmmError, export, query

SECRET = "s3cr3t-pass-value"


class FakePmm:
    """A local HTTP server standing in for PMM: records requests, answers from `routes`."""

    def __init__(self):
        self.requests = []
        self.routes = {}
        self.truncated = set()
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                url = urlparse(self.path)
                fake.requests.append((url.path, parse_qs(url.query), self.headers.get("Authorization")))
                status, body = fake.routes.get(url.path, (404, b"not found"))
                data = body if isinstance(body, bytes) else json.dumps(body).encode()
                self.send_response(status)
                if url.path in fake.truncated:     # promise more bytes than are sent, then hang up
                    self.send_header("Content-Length", str(len(data) + 100))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *a):
                pass

        self.server = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def close(self):
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def fake(monkeypatch):
    f = FakePmm()
    monkeypatch.setenv("PMM_URL", f.url)
    monkeypatch.setenv("PMM_USER", "admin")
    monkeypatch.setenv("PMM_PASS", SECRET)
    yield f
    f.close()


def ok(result, **extra):
    return 200, {"status": "success", "data": {"resultType": "vector", "result": result}, **extra}


def test_query_returns_result_list_and_sends_time_and_auth(fake):
    fake.routes["/prometheus/api/v1/query"] = ok([{"metric": {"a": "b"}, "value": [1.0, "2"]}])
    assert query("up", at=1700000000.5) == [{"metric": {"a": "b"}, "value": [1.0, "2"]}]
    path, params, auth = fake.requests[0]
    assert params == {"query": ["up"], "time": ["1700000000.5"]}
    assert auth.startswith("Basic ")


def test_query_without_at_sends_no_time(fake):
    fake.routes["/prometheus/api/v1/query"] = ok([])
    assert query("up") == []
    assert "time" not in fake.requests[0][1]


def test_query_http_error_names_status_and_path_not_credentials(fake):
    fake.routes["/prometheus/api/v1/query"] = (500, b"boom")
    with pytest.raises(PmmError) as e:
        query("up")
    text = str(e.value)
    assert "500" in text and "/prometheus/api/v1/query" in text
    assert SECRET not in text and "admin" not in text


def test_query_status_error_in_a_200_raises(fake):
    fake.routes["/prometheus/api/v1/query"] = 200, {"status": "error", "error": "bad things"}
    with pytest.raises(PmmError, match="bad things"):
        query("up")


def test_query_partial_result_raises(fake):
    fake.routes["/prometheus/api/v1/query"] = ok([], isPartial=True)
    with pytest.raises(PmmError, match="partial"):
        query("up")


def test_query_malformed_body_raises(fake):
    fake.routes["/prometheus/api/v1/query"] = 200, b"<html>"
    with pytest.raises(PmmError):
        query("up")


def test_query_missing_result_raises(fake):
    fake.routes["/prometheus/api/v1/query"] = 200, {"status": "success", "data": {}}
    with pytest.raises(PmmError):
        query("up")


def test_unreachable_server_error_has_path_not_credentials(fake, monkeypatch):
    monkeypatch.setenv("PMM_URL", "http://127.0.0.1:1")
    with pytest.raises(PmmError) as e:
        query("up")
    assert "/prometheus/api/v1/query" in str(e.value) and SECRET not in str(e.value)


def test_missing_environment_names_the_variable_only(monkeypatch):
    monkeypatch.delenv("PMM_URL", raising=False)
    monkeypatch.setenv("PMM_USER", "admin")
    monkeypatch.setenv("PMM_PASS", SECRET)
    with pytest.raises(PmmError, match="PMM_URL") as e:
        query("up")
    assert SECRET not in str(e.value)


def lines(*objs):
    return ("\n".join(json.dumps(o) for o in objs) + "\n").encode()


def test_export_parses_lines_and_sends_seconds(fake):
    fake.routes["/prometheus/api/v1/export"] = 200, lines(
        {"metric": {"__name__": "m", "i": "1"}, "values": [1, 2.5], "timestamps": [1700000000000, 1700000001000]},
        {"metric": {"__name__": "m", "i": "2"}, "values": [3], "timestamps": [1700000000000]})
    got = export("m", 1700000000, 1700000002.5)
    assert got == [({"__name__": "m", "i": "1"}, [1700000000000, 1700000001000], [1.0, 2.5]),
                   ({"__name__": "m", "i": "2"}, [1700000000000], [3.0])]
    _, params, _ = fake.requests[0]
    assert params == {"match[]": ["m"], "start": ["1700000000"], "end": ["1700000002.5"]}
    assert isinstance(got[0][1][0], int)


def test_export_empty_is_empty_list(fake):
    fake.routes["/prometheus/api/v1/export"] = 200, b""
    assert export("m", 0, 1) == []


def test_export_null_value_becomes_nan(fake):
    fake.routes["/prometheus/api/v1/export"] = 200, lines({"metric": {}, "values": [None], "timestamps": [1]})
    assert export("m", 0, 1)[0][2][0] != export("m", 0, 1)[0][2][0]


def test_export_http_error_names_status_and_path_not_credentials(fake):
    fake.routes["/prometheus/api/v1/export"] = (403, b"forbidden")
    with pytest.raises(PmmError) as e:
        export("m", 0, 1)
    assert "403" in str(e.value) and "/prometheus/api/v1/export" in str(e.value)
    assert SECRET not in str(e.value)


def test_export_error_line_raises(fake):
    fake.routes["/prometheus/api/v1/export"] = 200, lines(
        {"metric": {}, "values": [1], "timestamps": [1]}, {"status": "error", "error": "mid-stream failure"})
    with pytest.raises(PmmError, match="mid-stream failure"):
        export("m", 0, 1)


def test_export_partial_line_raises(fake):
    fake.routes["/prometheus/api/v1/export"] = 200, lines(
        {"metric": {}, "values": [1], "timestamps": [1], "isPartial": True})
    with pytest.raises(PmmError, match="partial"):
        export("m", 0, 1)


def test_export_length_mismatch_raises(fake):
    fake.routes["/prometheus/api/v1/export"] = 200, lines({"metric": {}, "values": [1, 2], "timestamps": [1]})
    with pytest.raises(PmmError):
        export("m", 0, 1)


def test_export_garbage_raises(fake):
    fake.routes["/prometheus/api/v1/export"] = 200, b"not json\n"
    with pytest.raises(PmmError):
        export("m", 0, 1)


def test_export_start_after_end_raises(fake):
    with pytest.raises(ValueError):
        export("m", 5, 1)


@pytest.mark.parametrize("path,call", [
    ("/prometheus/api/v1/query", lambda: query("up")),
    ("/prometheus/api/v1/export", lambda: export("m", 0, 1)),
])
def test_truncated_body_raises_pmm_error_with_path_not_credentials(fake, path, call):
    fake.routes[path] = ok([]) if "query" in path else (200, lines({"metric": {}, "values": [1], "timestamps": [1]}))
    fake.truncated.add(path)
    with pytest.raises(PmmError) as e:
        call()
    assert path in str(e.value) and "200" in str(e.value)
    assert SECRET not in str(e.value) and "admin" not in str(e.value)


@pytest.mark.parametrize("doc", [
    {"metric": {}, "values": ["abc"], "timestamps": [1]},
    {"metric": {}, "values": [1], "timestamps": ["x"]},
    {"metric": {}, "values": [1], "timestamps": [None]},
    {"metric": {}, "values": [[1]], "timestamps": [1]},
    {"metric": {}, "values": [1], "timestamps": [1e999]},
])
def test_export_malformed_numbers_raise_pmm_error(fake, doc):
    fake.routes["/prometheus/api/v1/export"] = 200, lines(doc)
    with pytest.raises(PmmError) as e:
        export("m", 0, 1)
    assert "/prometheus/api/v1/export" in str(e.value) and SECRET not in str(e.value)
