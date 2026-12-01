"""Logout must work with the private Blob API's minimum cache duration."""

import json
from types import SimpleNamespace

import pytest
import requests
from fastapi.testclient import TestClient

from catalog import auth, blob_versioning
from catalog.bootstrap import create_app


@pytest.mark.parametrize("browser", [
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_0 like Mac OS X) AppleWebKit/605.1.15 Version/18.0 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Linux; Android 14) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Mobile Safari/537.36",
], ids=["iphone-safari", "android-chrome"])
@pytest.mark.parametrize("compressed", [False, True], ids=["identity", "compressed"])
def test_mobile_logout_persists_revocation_in_private_blob(monkeypatch, browser, compressed):
    monkeypatch.setenv("CATALOG_STATE_BACKEND", "blob")
    monkeypatch.setenv("BLOB_READ_WRITE_TOKEN", "synthetic-token")
    monkeypatch.setenv("CATALOG_REQUIRE_REPRESENTATIVE_LOGIN", "true")
    monkeypatch.setenv("CATALOG_REPRESENTATIVE_USERS_JSON", json.dumps([
        {"email": "rep@example.test", "name": "Rep", "password": "test-password"},
    ]))
    stored = {"content": b'{"users": []}', "etag": '"version-1"'}
    monkeypatch.setattr("vercel.blob.get", lambda *args, **kwargs: SimpleNamespace(
        content=stored["content"], etag=("W/" if compressed else "") + stored["etag"],
    ))

    def provider_put(url, *, params, data, headers, **kwargs):
        response = requests.Response()
        response.url = url
        # Vercel requires cacheControlMaxAge >= 60 even for private blobs.
        if int(headers["x-cache-control-max-age"]) < 60:
            response.status_code = 400
            payload = {"error": {"code": "bad_request", "message": "cacheControlMaxAge must be at least 60"}}
        elif headers.get("x-if-match") != stored["etag"]:
            response.status_code = 412
            payload = {"error": {"code": "precondition_failed"}}
        else:
            stored.update(content=data, etag='"version-2"')
            response.status_code = 200
            payload = {"etag": stored["etag"]}
        response._content = json.dumps(payload).encode("utf-8")
        return response

    monkeypatch.setattr(blob_versioning.requests, "put", provider_put)
    client = TestClient(create_app(), base_url="https://catalog.example.test", headers={
        "Origin": "https://catalog.example.test", "X-Catalog-Request": "1",
        "Sec-Fetch-Site": "same-origin", "User-Agent": browser,
    })
    login = client.post("/auth/representative/login", json={
        "email": "rep@example.test", "password": "test-password",
    })
    assert login.status_code == 200
    token = login.json()["access_token"]

    logout = client.post("/auth/representative/logout")
    assert logout.status_code == 200, logout.text
    assert logout.json() == {"success": True, "authenticated": False}
    assert client.cookies.get(auth.REPRESENTATIVE_COOKIE_NAME) is None
    assert client.get("/auth/representative/session").json()["authenticated"] is False
    # A copied cookie/token must also be invalid on another server instance.
    replay = TestClient(create_app()).get("/auth/representative/session", headers={
        "Authorization": "Bearer " + token,
    })
    assert replay.json()["authenticated"] is False
    assert json.loads(stored["content"])["revoked_sessions"]
