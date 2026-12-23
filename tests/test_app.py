"""API tests against a fake Solr, plus ingest/convert behaviour. No Docker needed."""
import json
import os
import pathlib
import sys

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path[:0] = [str(ROOT), str(ROOT / "app")]
os.chdir(ROOT / "app")  # main.py mounts ./static, as in the container

import convert  # noqa: E402
import ingest  # noqa: E402
import main  # noqa: E402

ALICE = ingest.sha256_hex("alice@example.com")


@pytest.fixture
def solr(monkeypatch):
    calls = []

    def handler(request):
        calls.append(request)
        if request.url.path.endswith("/select"):
            q = request.url.params["q"]
            if q == "boom":
                return httpx.Response(500, json={"error": {"msg": "solr broke"}})
            if q == "bad:":
                return httpx.Response(400, json={"error": {"msg": "bad query"}})
            hit = ALICE in q
            return httpx.Response(200, json={"response": {
                "numFound": int(hit), "start": 0, "docs": [{"id": "1", "source": "x"}] if hit else []}})
        return httpx.Response(200, json={"copyFields": [], "fields": [], "status": "OK"})

    monkeypatch.setattr(main, "client", httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    return calls


@pytest.fixture
def api(solr):
    with TestClient(main.app, base_url="http://localhost:3000") as c:
        yield c


def test_post_check_matches_regardless_of_case(api):
    r = api.post("/api/check", json={"email": "  Alice@Example.COM "})
    assert r.status_code == 200 and r.json()["found"] and r.json()["checked"] == ["email"]


def test_get_check_still_works(api):
    assert api.get("/api/check", params={"email": "alice@example.com"}).json()["count"] == 1


def test_plaintext_identifier_never_reaches_solr(api, solr):
    api.post("/api/check", json={"email": "alice@example.com"})
    assert not any("alice" in str(c.url) for c in solr)


def test_check_needs_an_identifier(api):
    assert api.post("/api/check", json={}).status_code == 400


@pytest.mark.parametrize("host", ["evil.example", "localhost.evil.example"])
def test_dns_rebinding_hosts_are_refused(api, host):
    assert api.post("/api/check", json={"email": "alice@example.com"}, headers={"Host": host}).status_code == 400


def test_security_headers(api):
    r = api.get("/api/health")
    assert r.headers["cache-control"] == "no-store"
    assert "frame-ancestors 'none'" in api.get("/check.html").headers["content-security-policy"]


def test_solr_errors_map_to_clean_statuses(api):
    assert api.get("/api/search", params={"q": "boom"}).status_code == 502
    assert api.get("/api/search", params={"q": "bad:"}).status_code == 400


def test_rows_are_clamped(api, solr):
    api.get("/api/search", params={"rows": 99999, "start": -5})
    q = [c for c in solr if c.url.path.endswith("/select")][-1].url.params
    assert q["rows"] == str(main.MAX_ROWS) and q["start"] == "0"


@pytest.mark.parametrize("kind,value", [("email", " A@B.com "), ("username", "Bob_99"), ("phone", "+1 (555) 0143"), ("phone", "")])
def test_app_and_ingest_normalise_identically(kind, value):
    assert main._normalize(value, kind) == ingest.normalize(value, kind)


def test_ingest_drops_plaintext():
    rec = {"email": ["A@b.com", "c@d.com"], "source": "x"}
    assert ingest.hash_identifier(rec, "email", "email_h", "email", False)
    assert "email" not in rec and len(rec["email_h"]) == 2


def test_convert_csv_canonicalises_headers(tmp_path, monkeypatch):
    src, out = tmp_path / "s.csv", tmp_path / "o.jsonl"
    src.write_text("E-Mail,Mobile,Note\na@b.com,123,hello\nc@d.com,456,there\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["convert.py", str(src), "--has-header", "--out", str(out)])
    convert.main()
    rows = [json.loads(x) for x in out.read_text(encoding="utf-8").splitlines()]
    assert rows[0] == {"email": "a@b.com", "phone": "123", "note": "hello", "source_file": "s"}
