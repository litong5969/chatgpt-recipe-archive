"""解析推送请求(JSON 或 multipart)→ (规范化字段, 图片字节)。格式见 docs/电子菜谱/推送接口.md。"""
from __future__ import annotations

import base64
import binascii
import ipaddress
import json
import socket
import time
import urllib.error
import urllib.request
from email.parser import BytesParser
from email.policy import HTTP
from urllib.parse import urlsplit

from .imageinfo import NotAnImage, sniff
from .store import normalize_ingredients, parse_time

MAX_IMAGE = 40 * 1024 * 1024
UA = "caipu/1.0 (+home recipe archive)"


class BadRequest(ValueError):
    """推送内容有误(4xx),message 直接回给推送方。"""

    def __init__(self, message: str, status: int = 400, code: str = "bad_request"):
        super().__init__(message)
        self.status = status
        self.code = code


class FetchFailed(RuntimeError):
    """按 image_url 取图失败(502),推送方应稍后重试。"""


def _text(v, limit: int) -> str:
    if v is None:
        return ""
    if not isinstance(v, str):
        v = str(v)
    return v.strip()[:limit]


def validate_meta(d: dict) -> dict:
    name = _text(d.get("dish_name") or d.get("菜品名称"), 60)
    if not name:
        raise BadRequest("缺少 dish_name(菜品名称)", code="missing_dish_name")
    gen_raw = d.get("generated_at")
    gen = parse_time(gen_raw)
    if gen_raw not in (None, "") and gen is None:
        raise BadRequest("generated_at 不是合法的 ISO8601 时间或 epoch 秒", code="invalid_generated_at")
    conv = _text(d.get("conversation_url"), 500)
    if conv and not conv.startswith(("https://", "http://")):
        raise BadRequest("conversation_url 必须是 http(s) 链接", code="invalid_conversation_url")
    raw = {k: v for k, v in d.items() if k not in ("image_base64", "image")}
    return {
        "dish_name": name,
        "category": _text(d.get("category") or d.get("分类"), 20),
        "ingredients": normalize_ingredients(d.get("ingredients") or d.get("主要食材")),
        "generated_at": gen,
        "conversation_url": conv,
        "version_note": _text(d.get("version_note"), 200),
        "notes": _text(d.get("notes"), 4000),
        "text": _text(d.get("text"), 20000),
        "source_id": _text(d.get("source_id") or (_file_ref(d) or {}).get("id"), 200) or None,
        "raw": raw,
    }


def check_image(data: bytes) -> tuple[str, int, int]:
    if not data:
        raise BadRequest("图片为空", code="image_missing")
    if len(data) > MAX_IMAGE:
        raise BadRequest(f"图片超过 {MAX_IMAGE // 1024 // 1024} MB", 413, code="image_too_large")
    try:
        return sniff(data)
    except NotAnImage as e:
        raise BadRequest(f"图片无法识别:{e}", 415, code="image_unsupported") from None


def parse_request(content_type: str, body: bytes, fetch=None) -> tuple[dict, bytes]:
    """返回 (原始字段 dict, 图片字节)。fetch 可注入(测试用),默认 fetch_url。"""
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype == "application/json":
        try:
            d = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            raise BadRequest("JSON 解析失败", code="invalid_json") from None
        if not isinstance(d, dict):
            raise BadRequest("JSON 顶层必须是对象", code="invalid_json")
        data = _image_from_json(d, fetch or fetch_url)
        return d, data
    if ctype == "multipart/form-data":
        return _parse_multipart(content_type, body, fetch or fetch_url)
    raise BadRequest("Content-Type 只支持 application/json 或 multipart/form-data", 415, code="unsupported_content_type")


def _image_from_json(d: dict, fetch) -> bytes:
    b64 = d.get("image_base64")
    if b64:
        if not isinstance(b64, str):
            raise BadRequest("image_base64 必须是字符串", code="invalid_base64")
        if b64.startswith("data:"):
            b64 = b64.split(",", 1)[-1]
        try:
            return base64.b64decode("".join(b64.split()), validate=True)
        except (binascii.Error, ValueError):
            raise BadRequest("image_base64 不是合法的 Base64", code="invalid_base64") from None
    url = d.get("image_url")
    if url:
        return fetch(str(url))
    ref = _file_ref(d)
    if ref:
        return fetch(str(ref["download_link"]))
    raise BadRequest("缺少图片:image(multipart 文件)、image_base64 或 image_url 三选一", code="image_missing")


def _file_ref(d: dict) -> dict | None:
    """GPT Actions 的 openaiFileIdRefs:[{name, id, mime_type, download_link}],取第一张图片。"""
    refs = d.get("openaiFileIdRefs")
    if not isinstance(refs, list):
        return None
    for r in refs:
        if isinstance(r, dict) and r.get("download_link") and str(r.get("mime_type", "image/")).startswith("image/"):
            return r
    return None


def _parse_multipart(content_type: str, body: bytes, fetch) -> tuple[dict, bytes]:
    msg = BytesParser(policy=HTTP).parsebytes(
        b"Content-Type: " + content_type.encode("latin-1") + b"\r\nMIME-Version: 1.0\r\n\r\n" + body)
    if not msg.is_multipart():
        raise BadRequest("multipart 解析失败", code="invalid_multipart")
    fields: dict = {}
    image = None
    for part in msg.iter_parts():
        name = part.get_param("name", header="content-disposition")
        if not name:
            continue
        payload = part.get_payload(decode=True) or b""
        if name == "image":
            image = payload
        elif name == "meta":
            try:
                meta = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                raise BadRequest("meta 字段不是合法 JSON", code="invalid_meta") from None
            if not isinstance(meta, dict):
                raise BadRequest("meta 必须是 JSON 对象", code="invalid_meta")
            fields.update(meta)
        else:
            fields[name] = payload.decode("utf-8", "replace")
    if image is None:
        image = _image_from_json(fields, fetch)
    return fields, image


# ---------- 按 URL 取图(仅 https、拒绝内网地址、限大小、重试) ----------
def _check_host(host: str) -> None:
    try:
        infos = socket.getaddrinfo(host, 443, proto=socket.IPPROTO_TCP)
    except socket.gaierror:
        raise FetchFailed(f"域名解析失败:{host}") from None
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if not ip.is_global:
            raise BadRequest("image_url 指向内网/保留地址,拒绝", code="image_url_forbidden")


class _SafeRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _check_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _check_url(url: str) -> None:
    u = urlsplit(url)
    if u.scheme != "https" or not u.hostname:
        raise BadRequest("image_url 必须是 https 链接", code="image_url_forbidden")
    _check_host(u.hostname)


def fetch_url(url: str, attempts: int = 3) -> bytes:
    _check_url(url)
    opener = urllib.request.build_opener(_SafeRedirect)
    last = ""
    for i in range(attempts):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "image/*"})
            with opener.open(req, timeout=30) as r:
                data = r.read(MAX_IMAGE + 1)
            if len(data) > MAX_IMAGE:
                raise BadRequest("image_url 图片超过大小上限", 413, code="image_too_large")
            return data
        except urllib.error.HTTPError as e:
            last = f"HTTP {e.code}"
            if 400 <= e.code < 500 and e.code not in (408, 429):
                break  # 链接本身失效(过期签名等),重试无用
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            last = str(getattr(e, "reason", e))
        if i < attempts - 1:
            time.sleep((1, 3, 6)[i])
    raise FetchFailed(f"按 image_url 取图失败:{last}")
