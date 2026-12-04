"""起真实 HTTP 服务(随机端口)测两个端口的路由、鉴权、写保护。"""
import base64
import http.client
import json
import threading
from http.server import ThreadingHTTPServer

import pytest
from conftest import make_image

from caipu.web import Service, make_internal_handler, make_public_handler


class QuietNotifier:
    def async_send(self, *a, **kw):
        pass


@pytest.fixture
def servers(store):
    svc = Service(store, notifier=QuietNotifier())
    pub = ThreadingHTTPServer(("127.0.0.1", 0), make_public_handler(svc))
    internal = ThreadingHTTPServer(("127.0.0.1", 0), make_internal_handler(svc))
    for s in (pub, internal):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    yield pub.server_address[1], internal.server_address[1]
    pub.shutdown()
    internal.shutdown()


def req(port, method, path, body=None, headers=None, chunked=False):
    c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    c.request(method, path, body=body, headers=headers or {}, encode_chunked=chunked)
    r = c.getresponse()
    data = r.read()
    c.close()
    try:
        return r.status, json.loads(data)
    except ValueError:
        return r.status, data


AUTH = {"Authorization": "Bearer t0ken-for-tests", "Content-Type": "application/json"}


def payload(**kw):
    return json.dumps({"dish_name": "麻婆豆腐", "image_base64": base64.b64encode(make_image()).decode(), **kw})


def test_public_requires_token(servers):
    pub, _ = servers
    assert req(pub, "POST", "/api/v1/recipes", payload(), {"Content-Type": "application/json"})[0] == 401
    assert req(pub, "POST", "/api/v1/recipes", payload(), {**AUTH, "Authorization": "Bearer wrong"})[0] == 401
    assert req(pub, "GET", "/api/v1/ping", headers=AUTH)[0] == 200


def test_public_only_api_paths(servers):
    pub, _ = servers
    assert req(pub, "GET", "/", headers=AUTH)[0] == 404
    assert req(pub, "GET", "/api/dishes", headers=AUTH)[0] == 404
    assert req(pub, "DELETE", "/api/versions/1", headers=AUTH)[0] in (404, 501)


def test_push_then_list_and_missing(servers):
    pub, internal = servers
    s, r = req(pub, "POST", "/api/v1/recipes", payload(source_id="m1"), AUTH)
    assert s == 201
    s, r2 = req(pub, "POST", "/api/v1/recipes", payload(source_id="m1"), AUTH, chunked=True)
    assert s == 200 and r2["status"] == "duplicate"
    s, m = req(pub, "POST", "/api/v1/recipes/missing", json.dumps({"source_ids": ["m1", "m2"]}), AUTH)
    assert m["missing"] == ["m2"]
    s, lst = req(internal, "GET", "/api/dishes")
    v = lst["dishes"][0]["versions"][0]
    s, data = req(internal, "GET", "/files/" + v["file"])
    assert s == 200 and data[:4] == b"\x89PNG"
    assert req(internal, "GET", "/files/../caipu.db")[0] == 404
    assert req(internal, "GET", "/files/caipu.db")[0] == 404


def test_internal_writes_need_header(servers):
    pub, internal = servers
    _, r = req(pub, "POST", "/api/v1/recipes", payload(), AUTH)
    body = json.dumps({"favorite": True})
    assert req(internal, "PATCH", f"/api/dishes/{r['dish_id']}", body)[0] == 403
    assert req(internal, "PATCH", f"/api/dishes/{r['dish_id']}", body, {"X-Caipu": "1"})[0] == 200
    s, d = req(internal, "GET", f"/api/dishes/{r['dish_id']}")
    assert d["favorite"] == 1
    assert req(internal, "DELETE", f"/api/versions/{r['version_id']}", headers={"X-Caipu": "1"})[0] == 200
    assert req(internal, "GET", "/healthz")[1]["ok"] is True


def test_openapi_and_error_codes(servers):
    pub, _ = servers
    s, spec = req(pub, "GET", "/api/v1/openapi.json", headers={"Host": "recipes.example.org", "X-Forwarded-Proto": "https"})
    assert s == 200 and spec["openapi"].startswith("3.1")
    assert spec["servers"][0]["url"] == "https://recipes.example.org"
    s, e = req(pub, "GET", "/api/v1/ping")
    assert s == 401 and e["code"] == "unauthorized"
    s, e = req(pub, "POST", "/api/v1/recipes", json.dumps({"image_base64": "aGk="}), AUTH)
    assert s == 400 and e["code"] == "missing_dish_name"
    s, e = req(pub, "POST", "/api/v1/recipes/missing", json.dumps({"source_ids": "x"}), AUTH)
    assert s == 400 and e["code"] == "invalid_request"
    s, p = req(pub, "GET", "/api/v1/ping", headers=AUTH)
    assert p["api_version"]


def test_spec_error_codes_cover_code():
    """openapi.json 的错误码枚举必须覆盖代码里出现的全部 code。"""
    import re
    from pathlib import Path
    root = Path(__file__).resolve().parent.parent / "caipu"
    spec = json.loads((root / "openapi.json").read_text(encoding="utf-8"))
    enum = set(spec["components"]["schemas"]["Error"]["properties"]["code"]["enum"])
    used = set()
    for f in ("ingest.py", "web.py"):
        used |= set(re.findall(r'code[=:]\s*"([a-z_]+)"', (root / f).read_text(encoding="utf-8")))
        used |= set(re.findall(r'"code": "([a-z_]+)"', (root / f).read_text(encoding="utf-8")))
    used.discard("bad_request")
    assert used <= enum, used - enum
