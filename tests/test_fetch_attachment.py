import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

import owner_send_service as svc
from pw_engine import _FIND_ATTACHMENT_JS, _sha256_file


def test_public_route_whitelisted():
    assert ("POST", "/fetch-attachment") in svc.PUBLIC_ROUTES
    assert svc._public_request_allowed(
        "POST", b"/fetch-attachment", "/fetch-attachment")
    assert not svc._public_request_allowed(
        "GET", b"/fetch-attachment", "/fetch-attachment")


def test_js_excludes_user_bubble():
    assert "chat-user-bubble" in _FIND_ATTACHMENT_JS
    assert "download" in _FIND_ATTACHMENT_JS.lower()


def test_sha256_file(tmp_path):
    p = tmp_path / "x.bin"
    p.write_bytes(b"abc")
    assert _sha256_file(str(p)) == (
        "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad")


def test_manager_unknown_worker():
    out = svc.MANAGER.fetch_attachment("nope", "x.bin")
    assert out["ok"] is False and out["error"] == "unknown_worker"
