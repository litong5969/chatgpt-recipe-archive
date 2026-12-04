"""MCP 端点:握手、工具清单(fileParams)、生成图对象/裸路径两种入参、通知、鉴权。"""
import json
import threading
from http.server import ThreadingHTTPServer

import pytest
from conftest import make_image
from test_http import AUTH, req

from caipu.web import Service, make_public_handler


class QuietNotifier:
    def async_send(self, *a, **kw):
        pass


@pytest.fixture
def mcp_srv(store):
    store.secrets["mcp_token"] = "mcp-secret-path"
    img = make_image("PNG", (1024, 1536))
    svc = Service(store, notifier=QuietNotifier(), fetch=lambda u: img)
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_public_handler(svc))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv.server_address[1], store, img
    srv.shutdown()


def rpc(port, method, params=None, mid=1, path="/api/v1/mcp/mcp-secret-path", headers=None):
    msg = {"jsonrpc": "2.0", "method": method, **({"params": params} if params is not None else {})}
    if mid is not None:
        msg["id"] = mid
    return req(port, "POST", path, json.dumps(msg), {"Content-Type": "application/json", **(headers or {})})


def test_handshake_and_tools(mcp_srv):
    port, _, _ = mcp_srv
    s, r = rpc(port, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t"}})
    assert s == 200 and r["result"]["protocolVersion"] == "2025-06-18"
    assert "tools" in r["result"]["capabilities"]
    s, _ = rpc(port, "notifications/initialized", mid=None)
    assert s == 202
    s, r = rpc(port, "tools/list", mid=2)
    tools = {t["name"]: t for t in r["result"]["tools"]}
    assert tools["save_recipe_image"]["_meta"]["openai/fileParams"] == ["image"]
    props = tools["save_recipe_image"]["inputSchema"]["properties"]["image"]["properties"]
    assert set(props) == {"download_url", "file_id", "mime_type", "file_name"}


def test_save_with_file_object(mcp_srv):
    port, store, img = mcp_srv
    args = {"image": {"download_url": "https://files.example/x?sig=SECRET", "file_id": "file_gen1", "mime_type": "image/png"},
            "dish_name": "红烧鸡腿", "ingredients": [{"name": "鸡腿", "amount": "600g"}]}
    s, r = rpc(port, "tools/call", {"name": "save_recipe_image", "arguments": args})
    res = r["result"]
    assert not res["isError"] and res["structuredContent"]["status"] == "created"
    assert res["structuredContent"]["width"] == 1024 and res["structuredContent"]["height"] == 1536
    assert store.missing(["file_gen1"]) == []  # file_id 作为 source_id
    log = (store.dir / "mcp-calls.jsonl").read_text()
    assert "SECRET" not in log and "files.example/x?<query>" in log  # 签名不落盘
    s, r = rpc(port, "tools/call", {"name": "save_recipe_image", "arguments": args}, mid=3)
    assert r["result"]["structuredContent"]["status"] == "duplicate"


def test_save_with_bare_path_reports_shape(mcp_srv):
    port, store, _ = mcp_srv
    s, r = rpc(port, "tools/call", {"name": "save_recipe_image",
                                    "arguments": {"image": "/mnt/data/recipe.png", "dish_name": "番茄炒蛋"}})
    res = r["result"]
    assert res["isError"] and "/mnt/data/recipe.png" in res["content"][0]["text"]
    assert store.stats()["versions"] == 0


def test_probe_records_only(mcp_srv):
    port, store, _ = mcp_srv
    s, r = rpc(port, "tools/call", {"name": "probe_image_reference", "arguments": {"image_ref": "sediment://file_abc"}})
    assert not r["result"]["isError"]
    assert "sediment://file_abc" in (store.dir / "mcp-calls.jsonl").read_text()


def test_auth(mcp_srv):
    port, _, _ = mcp_srv
    assert rpc(port, "ping", path="/api/v1/mcp/wrong")[0] == 404
    assert rpc(port, "ping", path="/api/v1/mcp")[0] == 401
    s, r = rpc(port, "ping", path="/api/v1/mcp", headers=AUTH)
    assert s == 200 and r["result"] == {}
    assert req(port, "GET", "/api/v1/mcp/mcp-secret-path")[0] == 405
    s, r = rpc(port, "nope/method")
    assert r["error"]["code"] == -32601


def test_conversation_id_from_meta(mcp_srv):
    port, store, _ = mcp_srv
    cid = "6930a1b2-1234-4abc-9def-0123456789ab"
    params = {"name": "save_recipe_image", "_meta": {"openai/conversationId": cid, "openai/locale": "zh-CN"},
              "arguments": {"image": {"download_url": "https://f.example/a", "file_id": "file_meta1"}, "dish_name": "鱼香肉丝"}}
    s, r = rpc(port, "tools/call", params)
    v = store.dishes()[0]["versions"][0]
    assert v["conversation_url"] == f"https://chatgpt.com/c/{cid}"
    entry = json.loads((store.dir / "mcp-calls.jsonl").read_text().splitlines()[-1])
    assert entry["request_meta_keys"] == ["openai/conversationId", "openai/locale"]
    assert "zh-CN" not in json.dumps(entry)  # 只记键名不记值
