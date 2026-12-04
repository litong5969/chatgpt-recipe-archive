"""MCP 端点(Streamable HTTP,无状态、只回 application/json):让 ChatGPT 插件把生成的菜谱图交给本服务。

工具:
  save_recipe_image      图片参数声明为 openai/fileParams(ChatGPT 应传 {download_url, file_id, ...}),
                         下载原图并按推送 API 同样的规则入库。
  probe_image_reference  不声明 fileParams,只记录模型传来的原始图片引用(路径/ID/URL),不入库。

每次调用都把「图片参数长什么样」写进事件日志与 data/mcp-calls.jsonl(链接只留主机与路径,去掉签名参数),
用来验证 ChatGPT 能否把自己生成的图片原图交给外部工具。
"""
from __future__ import annotations

import base64
import datetime as dt
import hashlib
import json
import re
import threading
from urllib.parse import urlsplit

from . import __version__, ingest

PROTOCOL_VERSIONS = ["2025-11-25", "2025-06-18", "2025-03-26"]
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

_FILE_OBJECT = {
    "type": "object",
    "properties": {
        "download_url": {"type": "string"},
        "file_id": {"type": "string"},
        "mime_type": {"type": "string"},
        "file_name": {"type": "string"},
    },
    "required": ["download_url", "file_id"],
}

_META_FIELDS = {
    "dish_name": {"type": "string", "description": "菜名本身,如「红烧鸡腿」;不要带「少油版/900g」等后缀"},
    "category": {"type": "string", "description": "分类:家常炒菜/炖煮红烧/汤羹/主食面点/凉菜/早餐/烘焙甜品/饮品/其他"},
    "ingredients": {"type": "array", "description": "主要食材及用量",
                    "items": {"type": "object", "properties": {"name": {"type": "string"}, "amount": {"type": "string"}},
                              "required": ["name"]}},
    "version_note": {"type": "string", "description": "本版与其他版本的差别,如「鸡腿 900g / 少糖」"},
    "conversation_url": {"type": "string", "description": "本会话链接(chatgpt.com/c/… 或 /share/…);只有用户在会话里提供过才填。已保存过的图再次保存时会补上缺失的链接"},
    "notes": {"type": "string"},
}

TOOLS = [
    {
        "name": "save_recipe_image",
        "title": "保存菜谱教程图到家庭电子菜谱",
        "description": ("在你为用户生成了一张菜谱教程图之后调用:把那张生成的图片原图,连同菜名、分类、主要食材用量,"
                        "保存到用户家里的电子菜谱(Home Assistant)。image 参数传入刚生成的那张图片。"
                        "同一张图重复保存是安全的(会返回已存在)。"),
        "inputSchema": {
            "type": "object",
            "properties": {"image": {**_FILE_OBJECT, "description": "刚生成的菜谱教程图片"}, **_META_FIELDS},
            "required": ["image", "dish_name"],
        },
        "annotations": {"title": "保存菜谱教程图", "readOnlyHint": False, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
        "_meta": {"openai/fileParams": ["image"]},
    },
    {
        "name": "probe_image_reference",
        "title": "诊断:报告图片引用",
        "description": "诊断用:把对话里某张图片的引用(路径、ID 或链接,按你能拿到的原样)传进来,服务端只记录不保存。",
        "inputSchema": {
            "type": "object",
            "properties": {"image_ref": {"type": "string", "description": "图片的路径、ID 或链接,原样传入"},
                           "note": {"type": "string"}},
            "required": ["image_ref"],
        },
        "annotations": {"title": "诊断图片引用", "readOnlyHint": True, "destructiveHint": False,
                        "idempotentHint": True, "openWorldHint": False},
    },
]

_log_lock = threading.Lock()


def _shape(v) -> dict:
    """描述图片参数的形态,不泄露签名:URL 只留 scheme://host/path。"""
    def url_shape(u: str) -> str:
        p = urlsplit(u)
        return f"{p.scheme}://{p.netloc}{p.path}" + ("?<query>" if p.query else "") if p.scheme else u[:120]
    if isinstance(v, dict):
        out = {"type": "object", "keys": sorted(v.keys())}
        for k in ("file_id", "mime_type", "file_name"):
            if k in v:
                out[k] = str(v[k])[:120]
        if isinstance(v.get("download_url"), str):
            out["download_url"] = url_shape(v["download_url"])
        return out
    if isinstance(v, str):
        if v.startswith("data:"):
            return {"type": "string", "kind": "data-url", "length": len(v)}
        return {"type": "string", "value": url_shape(v) if "://" in v else v[:200]}
    return {"type": type(v).__name__}


def _conversation_id(req_meta: dict) -> str | None:
    """从 tools/call 的 _meta 里找会话 id(键名含 conversation 且值形如 UUID)。"""
    for k, v in (req_meta or {}).items():
        if "conversation" in k.lower() and isinstance(v, str) and _UUID.fullmatch(v):
            return v
    return None


def _record(store, tool: str, args: dict, outcome: dict, req_meta: dict | None = None) -> None:
    entry = {"time": dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds"), "tool": tool,
             "request_meta_keys": sorted((req_meta or {}).keys()),
             "image": _shape(args.get("image", args.get("image_ref"))),
             "args": {k: v for k, v in args.items() if k not in ("image", "image_ref")}, "outcome": outcome}
    with _log_lock:
        with open(store.dir / "mcp-calls.jsonl", "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    store.log("info" if outcome.get("ok") else "warn", "mcp",
              f"{tool}:图片参数 {json.dumps(entry['image'], ensure_ascii=False)[:300]} → "
              f"{json.dumps(outcome, ensure_ascii=False)[:300]}")


def _text(result: dict, text: str, is_error: bool = False) -> dict:
    return {"content": [{"type": "text", "text": text}], "structuredContent": result, "isError": is_error}


def _image_bytes(svc, image) -> bytes:
    fetch = svc.fetch or ingest.fetch_url
    if isinstance(image, dict) and isinstance(image.get("download_url"), str):
        return fetch(image["download_url"])
    if isinstance(image, str):
        if image.startswith("data:"):
            return base64.b64decode(image.split(",", 1)[-1])
        if image.startswith("https://"):
            return fetch(image)
    raise ingest.BadRequest(f"收到的图片参数不是可下载的文件:{json.dumps(_shape(image), ensure_ascii=False)}",
                            code="image_missing")


def call_tool(svc, name: str, args: dict, req_meta: dict | None = None) -> dict:
    store = svc.store
    rec = lambda outcome: _record(store, name, args, outcome, req_meta)  # noqa: E731
    if name == "probe_image_reference":
        outcome = {"ok": True, "recorded": True}
        rec(outcome)
        return _text({**outcome, "image": _shape(args.get("image_ref"))}, "已记录图片引用(诊断用,未保存)。")
    if name != "save_recipe_image":
        return _text({"ok": False, "error": f"未知工具 {name}"}, f"未知工具 {name}", True)
    image = args.get("image")
    try:
        data = _image_bytes(svc, image)
    except ingest.BadRequest as e:
        outcome = {"ok": False, "code": e.code, "error": str(e)}
        rec(outcome)
        return _text(outcome, f"没能拿到图片原图:{e}", True)
    except ingest.FetchFailed as e:
        outcome = {"ok": False, "code": "image_fetch_failed", "error": str(e)}
        rec(outcome)
        return _text(outcome, f"下载图片失败:{e}", True)
    fields = {k: v for k, v in args.items() if k != "image"}
    if isinstance(image, dict) and image.get("file_id"):
        fields.setdefault("source_id", str(image["file_id"]))
    cid = _conversation_id(req_meta or {})
    if cid and not fields.get("conversation_url"):
        fields["conversation_url"] = f"https://chatgpt.com/c/{cid}"
    status, r = svc.ingest_fields(fields, data, origin="mcp")
    outcome = {**{k: r.get(k) for k in ("ok", "status", "code", "error", "dish_id", "version_no", "width", "height")},
               "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest(), "http": status}
    rec(outcome)
    if not r.get("ok"):
        return _text(outcome, f"保存失败:{r.get('error')}", True)
    if r.get("linked"):
        return _text(outcome | {"linked": True}, f"已存在,已补上会话链接:{fields.get('dish_name', '')}")
    word = {"created": "已保存", "duplicate": "已存在,未重复保存", "deleted": "这张图之前被删除过,未再保存",
            "superseded": "已有这份教程的最终成品,原始生成图不再单独保存"}[r["status"]]
    return _text(outcome, f"{word}:{fields.get('dish_name', '')}"
                          f"({r.get('width')}×{r.get('height')},{len(data) // 1024} KB)")


def handle(svc, msg) -> dict | None:
    """处理一条 JSON-RPC 消息;通知(无 id)返回 None。"""
    if not isinstance(msg, dict) or msg.get("jsonrpc") != "2.0":
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if "id" not in msg:
        return None
    if method == "initialize":
        pv = params.get("protocolVersion")
        result = {"protocolVersion": pv if pv in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0],
                  "capabilities": {"tools": {"listChanged": False}},
                  "serverInfo": {"name": "chatgpt-recipe-archive", "title": "家庭电子菜谱", "version": __version__},
                  "instructions": "生成菜谱教程图后,调用 save_recipe_image 把那张图原图保存到用户的家庭电子菜谱。"}
    elif method == "ping":
        result = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        args = params.get("arguments") or {}
        if not isinstance(args, dict):
            args = {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        result = call_tool(svc, str(params.get("name")), args, meta)
    else:
        return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": mid, "result": result}
