"""两个 HTTP 端口:接收口(公网经 CF 隧道,只有 /api/v1/*,Bearer 令牌)与菜谱页(内网,页面 + 编辑 API)。"""
from __future__ import annotations

import datetime as dt
import hmac
import json
import mimetypes
import re
import threading
import time
from collections import deque
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

from . import __version__, imageinfo, ingest, mcp, thumbs
from .notify import Notifier
from .store import Store

STATIC = Path(__file__).parent / "static"
OPENAPI = Path(__file__).parent / "openapi.json"
MAX_BODY = 60 * 1024 * 1024  # base64 膨胀后的 40 MB 图片
PAIR_WINDOW = 600  # 秒:原始生成图与加工成品视为同一份教程的时间窗
AUTH_ALERT = 20  # 10 分钟内鉴权失败次数达到即告警


class Service:
    """入库流程:解析 → 校验 → 去重 → 落盘 → 缩略图 → 日志/通知。两个端口共用。"""

    def __init__(self, store: Store, notifier: Notifier | None = None, fetch=None):
        self.store = store
        self.notifier = notifier or Notifier(store)
        self.fetch = fetch
        self.auth_fail: deque[float] = deque()
        self._auth_lock = threading.Lock()

    def ingest(self, content_type: str, body: bytes, origin: str = "push") -> tuple[int, dict]:
        try:
            fields, data = ingest.parse_request(content_type, body, self.fetch)
        except ingest.BadRequest as e:
            self.store.log("warn", "reject", f"拒收({origin}):{e}")
            return e.status, {"ok": False, "code": e.code, "error": str(e)}
        except ingest.FetchFailed as e:
            self.store.log("error", "fetch", str(e))
            self.notifier.async_send("fetch", "电子菜谱:取图失败", f"{e}(推送方可重试)")
            return 502, {"ok": False, "code": "image_fetch_failed", "error": str(e), "retry": True}
        return self.ingest_fields(fields, data, origin)

    def ingest_fields(self, fields: dict, data: bytes, origin: str = "push") -> tuple[int, dict]:
        """已拿到字段与图片字节时的入库入口(HTTP 推送与 MCP 工具共用)。"""
        try:
            meta = ingest.validate_meta(fields)
            mime, w, h = ingest.check_image(data)
        except ingest.BadRequest as e:
            self.store.log("warn", "reject", f"拒收({origin}):{e}")
            return e.status, {"ok": False, "code": e.code, "error": str(e)}
        except ingest.FetchFailed as e:
            self.store.log("error", "fetch", str(e))
            self.notifier.async_send("fetch", "电子菜谱:取图失败", f"{e}(推送方可重试)")
            return 502, {"ok": False, "code": "image_fetch_failed", "error": str(e), "retry": True}
        provenance = "generated" if imageinfo.has_c2pa(data, mime) else "processed"
        try:
            r = self.store.add_version(meta, data, mime, w, h, origin=origin, provenance=provenance)
        except Exception as e:  # 磁盘/数据库异常:让推送方重试
            self.store.log("error", "store", f"入库失败:{e!r}")
            self.notifier.async_send("store", "电子菜谱:入库失败", repr(e)[:200])
            return 500, {"ok": False, "code": "store_failed", "error": "服务器入库失败,请稍后重试", "retry": True}
        if r["status"] != "created":
            if r["status"] == "duplicate" and meta.get("conversation_url") and \
                    self.store.fill_conversation_url(r["version_id"], meta["conversation_url"]):
                r["linked"] = True
                self.store.log("info", "linked", f"{meta['dish_name']}:已存在,补上会话链接")
            else:
                self.store.log("info", r["status"], f"{meta['dish_name']}:{'已存在' if r['status'] == 'duplicate' else '曾被删除'},跳过")
            return 200, {"ok": True, **r}
        replaced = self._pair_final(r["dish_id"], r["version_id"], provenance, w, h, meta["dish_name"])
        if replaced == "superseded":
            return 200, {"ok": True, "status": "superseded", "dish_id": r["dish_id"], "sha256": r["sha256"]}
        try:
            rel = thumbs.make(self.store.dir, r["file"], r["sha256"])
            if rel:
                self.store.set_thumb(r["version_id"], rel)
        except Exception as e:  # 缩略图失败不影响入库,前端回退原图
            self.store.log("warn", "thumb", f"缩略图失败:{e!r}")
        dish = self.store.dish(r["dish_id"])
        no = next((v["no"] for v in dish["versions"] if v["id"] == r["version_id"]), 1) if dish else 1
        self.store.log("info", "created",
                       f"{meta['dish_name']} v{no}({w}×{h},{len(data) // 1024} KB,{origin})")
        if self.store.setting("notify_new", True) and not replaced:
            base = self.store.config.get("public_base") or ""
            self.notifier.async_send("new", "电子菜谱:新菜谱入库",
                                     f"{meta['dish_name']}" + (f"(第 {no} 版)" if no > 1 else ""),
                                     f"{base}/#dish-{r['dish_id']}" if base else "", throttle=False)
        return 201, {"ok": True, "status": "created", "dish_id": r["dish_id"],
                     "version_id": r["version_id"], "version_no": no, "sha256": r["sha256"],
                     "width": w, "height": h}

    def _pair_final(self, dish_id: int, vid: int, provenance: str, w: int, h: int, name: str) -> str | None:
        """「只存最终成品」:同一道菜 PAIR_WINDOW 内先后收到原始生成图(带 C2PA)与由它加工出的成品
        (不带 C2PA,宽或高与原图相同),只留成品;被替换者删文件、留墓碑。
        返回 "replaced"(新图是成品,替换了旧原图)/ "superseded"(新图是原图,已有成品)/ None。"""
        since = (dt.datetime.now(dt.timezone.utc) - dt.timedelta(seconds=PAIR_WINDOW)).isoformat(timespec="seconds")
        others = [o for o in self.store.pair_candidates(dish_id, vid, since)
                  if (o["width"] == w or o["height"] == h) and {o["provenance"], provenance} == {"generated", "processed"}]
        if not others:
            return None
        if provenance == "generated":
            self.store.delete_version(vid)
            self.store.log("info", "superseded", f"{name}:已有加工成品,原始生成图不再单独保存")
            return "superseded"
        for o in others:
            self.store.delete_version(o["id"])
            self.store.log("info", "replaced", f"{name}:收到加工成品,移除同批原始生成图 {o['width']}×{o['height']}")
        return "replaced"

    def note_auth_failure(self, ip: str) -> None:
        now = time.monotonic()
        with self._auth_lock:
            self.auth_fail.append(now)
            while self.auth_fail and now - self.auth_fail[0] > 600:
                self.auth_fail.popleft()
            n = len(self.auth_fail)
        self.store.log("warn", "auth", f"鉴权失败(来源 {ip})")
        if n >= AUTH_ALERT:
            self.notifier.async_send("auth", "电子菜谱:接收口频繁鉴权失败", f"10 分钟内 {n} 次,最近来源 {ip}")


class _Base(BaseHTTPRequestHandler):
    server_version = "caipu/1.0"
    sys_version = ""

    def log_message(self, fmt, *args):  # 访问日志太吵,入库事件另有记录
        pass

    def client_ip(self) -> str:
        return self.headers.get("CF-Connecting-IP") or self.headers.get("X-Real-IP") or self.client_address[0]

    def send_json(self, status: int, obj) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Caipu-Api-Version", __version__)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def openapi(self, store: Store) -> dict:
        """规范原文 + 按实际访问地址改写 servers(或用 ingest_base 配置)。"""
        spec = json.loads(OPENAPI.read_text(encoding="utf-8"))
        base = store.config.get("ingest_base") or ""
        if not base:
            host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or ""
            proto = (self.headers.get("X-Forwarded-Proto") or "http").split(",")[0].strip()
            base = f"{proto}://{host}" if host else ""
        if base:
            spec["servers"] = [{"url": base.rstrip("/")}]
        return spec

    def read_body(self) -> bytes | None:
        """支持 Content-Length 与 chunked(CF 隧道可能转成 chunked);超限回 413 并返回 None。"""
        if "chunked" in (self.headers.get("Transfer-Encoding") or "").lower():
            chunks, total = [], 0
            while True:
                line = self.rfile.readline(1024)
                size = int(line.split(b";")[0].strip() or b"0", 16)
                if size == 0:
                    self.rfile.readline(1024)
                    break
                total += size
                if total > MAX_BODY:
                    self.send_json(413, {"ok": False, "code": "payload_too_large", "error": "请求体过大"})
                    self.close_connection = True
                    return None
                chunks.append(self.rfile.read(size))
                self.rfile.readline(1024)
            return b"".join(chunks)
        n = int(self.headers.get("Content-Length") or 0)
        if n > MAX_BODY:
            self.send_json(413, {"ok": False, "code": "payload_too_large", "error": "请求体过大"})
            self.close_connection = True
            return None
        return self.rfile.read(n) if n else b""


def make_public_handler(svc: Service):
    """接收口:只认 /api/v1/*,全部要 Bearer 令牌。"""

    class Public(_Base):
        def _mcp_path_ok(self, path: str) -> bool | None:
            """/api/v1/mcp/<秘密路径> → 路径即凭据;/api/v1/mcp → 需 Bearer;其他 → None。"""
            if path == "/api/v1/mcp":
                return False
            if path.startswith("/api/v1/mcp/"):
                tok = svc.store.secrets.get("mcp_token") or ""
                got = path[len("/api/v1/mcp/"):]
                return bool(tok) and hmac.compare_digest(got.encode(), tok.encode())
            return None

        def _mcp(self, path_ok: bool):
            if not path_ok and not self._auth():
                return
            body = self.read_body()
            if body is None:
                return
            try:
                msg = json.loads(body or b"null")
            except ValueError:
                return self.send_json(400, {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            replies = [r for r in (mcp.handle(svc, m) for m in (msg if isinstance(msg, list) else [msg])) if r is not None]
            if not replies:
                self.send_response(202)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            self.send_json(200, replies if isinstance(msg, list) else replies[0])

        def _auth(self) -> bool:
            token = svc.store.secrets.get("ingest_token") or ""
            got = self.headers.get("Authorization") or ""
            if token and got.startswith("Bearer ") and hmac.compare_digest(got[7:].strip().encode(), token.encode()):
                return True
            svc.note_auth_failure(self.client_ip())
            self.send_json(401, {"ok": False, "code": "unauthorized", "error": "未授权"})
            return False

        def do_GET(self):
            path = urlsplit(self.path).path
            if path == "/api/v1/openapi.json":
                return self.send_json(200, self.openapi(svc.store))
            if self._mcp_path_ok(path) is not None:  # 无状态服务端,不提供 SSE 流
                self.send_response(405)
                self.send_header("Allow", "POST")
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if path != "/api/v1/ping":
                return self.send_json(404, {"ok": False, "code": "not_found", "error": "not found"})
            if self._auth():
                self.send_json(200, {"ok": True, "service": "caipu", "api_version": __version__, **svc.store.stats()})

        def do_POST(self):
            path = urlsplit(self.path).path
            mcp_ok = self._mcp_path_ok(path)
            if mcp_ok is not None:
                if path != "/api/v1/mcp" and not mcp_ok:
                    svc.note_auth_failure(self.client_ip())
                    return self.send_json(404, {"ok": False, "code": "not_found", "error": "not found"})
                return self._mcp(mcp_ok)
            if path not in ("/api/v1/recipes", "/api/v1/recipes/missing"):
                return self.send_json(404, {"ok": False, "code": "not_found", "error": "not found"})
            if not self._auth():
                return
            body = self.read_body()
            if body is None:
                return
            if path == "/api/v1/recipes":
                status, obj = svc.ingest(self.headers.get("Content-Type", ""), body)
                return self.send_json(status, obj)
            try:
                ids = json.loads(body or b"{}").get("source_ids")
            except (ValueError, AttributeError):
                ids = None
            if not isinstance(ids, list) or len(ids) > 5000:
                return self.send_json(400, {"ok": False, "code": "invalid_request", "error": "需要 {\"source_ids\": [...]}(≤5000 个)"})
            self.send_json(200, {"ok": True, "missing": svc.store.missing([str(x) for x in ids])})

    return Public


_DISH = re.compile(r"^/api/dishes/(\d+)$")
_VER = re.compile(r"^/api/versions/(\d+)$")
_MOVE = re.compile(r"^/api/versions/(\d+)/move$")


def make_internal_handler(svc: Service):
    """菜谱页(内网):静态页面 + 图片文件 + 编辑 API。写操作要求 X-Caipu 头(挡跨站表单伪造)。"""
    store = svc.store

    class Internal(_Base):
        def do_HEAD(self):
            self.do_GET()

        def do_GET(self):
            u = urlsplit(self.path)
            p = unquote(u.path)
            if p == "/healthz":
                try:
                    s = store.stats()
                    return self.send_json(200, {"ok": True, **s})
                except Exception as e:
                    return self.send_json(500, {"ok": False, "code": "internal_error", "error": repr(e)})
            if p == "/api/v1/openapi.json":
                return self.send_json(200, self.openapi(store))
            if p == "/api/dishes":
                return self.send_json(200, {"dishes": store.dishes(), "categories": store.categories()})
            m = _DISH.match(p)
            if m:
                d = store.dish(int(m.group(1)))
                return self.send_json(200 if d else 404, d or {"ok": False, "code": "not_found", "error": "not found"})
            if p == "/api/events":
                limit = int(parse_qs(u.query).get("limit", ["200"])[0])
                return self.send_json(200, {"events": store.events(min(limit, 1000))})
            if p == "/api/info":
                return self.send_json(200, {"stats": store.stats(), "notify_new": store.setting("notify_new", True),
                                            "ingest_base": store.config.get("ingest_base", "")})
            if p.startswith("/files/"):
                return self._file(store.dir, p[len("/files/"):], immutable=True, dl=parse_qs(u.query).get("dl", [""])[0])
            if p in ("/", "/index.html"):
                return self._file(STATIC, "index.html")
            if p.startswith("/static/"):
                return self._file(STATIC, p[len("/static/"):])
            self.send_json(404, {"ok": False, "code": "not_found", "error": "not found"})

        def _file(self, root: Path, rel: str, immutable: bool = False, dl: str = ""):
            if immutable and not rel.startswith(("originals/", "thumbs/")):
                return self.send_json(404, {"ok": False, "code": "not_found", "error": "not found"})
            path = (root / rel).resolve()
            if not path.is_relative_to(root.resolve()) or not path.is_file():
                return self.send_json(404, {"ok": False, "code": "not_found", "error": "not found"})
            ctype = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
            if path.suffix == ".js":
                ctype = "text/javascript"
            if ctype.startswith("text/"):
                ctype += "; charset=utf-8"
            data = path.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=31536000, immutable" if immutable else "no-cache")
            if dl:
                fname = re.sub(r'[\\/:*?"<>|]', "_", dl)[:80] + path.suffix
                self.send_header("Content-Disposition", f"attachment; filename*=UTF-8''{quote(fname)}")
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def _guard(self) -> bool:
            if self.headers.get("X-Caipu") != "1":
                self.send_json(403, {"ok": False, "code": "forbidden", "error": "写操作需要请求头 X-Caipu: 1"})
                return False
            return True

        def _json(self):
            body = self.read_body()
            if body is None:
                return None
            try:
                obj = json.loads(body or b"{}")
                if not isinstance(obj, dict):
                    raise ValueError
                return obj
            except ValueError:
                self.send_json(400, {"ok": False, "code": "invalid_json", "error": "JSON 解析失败"})
                return None

        def do_POST(self):
            if not self._guard():
                return
            p = urlsplit(self.path).path
            if p == "/api/upload":  # 手动上传兜底入口,与推送同一流程
                body = self.read_body()
                if body is None:
                    return
                status, obj = svc.ingest(self.headers.get("Content-Type", ""), body, origin="manual")
                return self.send_json(status, obj)
            m = _MOVE.match(p)
            if m:
                obj = self._json()
                if obj is None:
                    return
                try:
                    did = store.move_version(int(m.group(1)), dish_id=obj.get("dish_id"), new_name=obj.get("new_name"))
                except KeyError:
                    return self.send_json(404, {"ok": False, "code": "not_found", "error": "not found"})
                except ValueError as e:
                    return self.send_json(400, {"ok": False, "code": "invalid_request", "error": str(e)})
                store.log("info", "edit", f"版本 {m.group(1)} 移到菜 {did}")
                return self.send_json(200, {"ok": True, "dish_id": did})
            self.send_json(404, {"ok": False, "code": "not_found", "error": "not found"})

        def do_PATCH(self):
            if not self._guard():
                return
            p = urlsplit(self.path).path
            obj = self._json()
            if obj is None:
                return
            try:
                if (m := _DISH.match(p)):
                    did = store.update_dish(int(m.group(1)), name=obj.get("name"), category=obj.get("category"),
                                            favorite=obj.get("favorite"))
                    return self.send_json(200, {"ok": True, "dish_id": did})
                if (m := _VER.match(p)):
                    try:
                        store.update_version(int(m.group(1)), version_note=obj.get("version_note"),
                                             ingredients=obj.get("ingredients"), notes=obj.get("notes"),
                                             conversation_url=obj.get("conversation_url"))
                    except ValueError as e:
                        return self.send_json(400, {"ok": False, "code": "invalid_request", "error": str(e)})
                    return self.send_json(200, {"ok": True})
                if p == "/api/settings":
                    if "notify_new" in obj:
                        store.set_setting("notify_new", bool(obj["notify_new"]))
                    return self.send_json(200, {"ok": True})
            except KeyError:
                return self.send_json(404, {"ok": False, "code": "not_found", "error": "not found"})
            self.send_json(404, {"ok": False, "code": "not_found", "error": "not found"})

        def do_DELETE(self):
            if not self._guard():
                return
            m = _VER.match(urlsplit(self.path).path)
            if not m:
                return self.send_json(404, {"ok": False, "code": "not_found", "error": "not found"})
            try:
                store.delete_version(int(m.group(1)))
            except KeyError:
                return self.send_json(404, {"ok": False, "code": "not_found", "error": "not found"})
            store.log("info", "edit", f"删除版本 {m.group(1)}(已留墓碑,重推不会收回)")
            self.send_json(200, {"ok": True})

    return Internal
