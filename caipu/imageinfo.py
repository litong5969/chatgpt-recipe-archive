"""只读文件头识别图片格式与宽高(纯标准库;不解码、不改字节)。"""
from __future__ import annotations

import struct

EXT = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}


class NotAnImage(ValueError):
    pass


def sniff(data: bytes) -> tuple[str, int, int]:
    """返回 (mime, 宽, 高);不是 PNG/JPEG/WebP 或文件头损坏时抛 NotAnImage。"""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and data[12:16] == b"IHDR":
        w, h = struct.unpack(">II", data[16:24])
        return "image/png", w, h
    if data[:3] == b"\xff\xd8\xff":
        return ("image/jpeg",) + _jpeg_size(data)
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return ("image/webp",) + _webp_size(data)
    raise NotAnImage("不是 PNG/JPEG/WebP 图片")


def _jpeg_size(data: bytes) -> tuple[int, int]:
    i = 2
    n = len(data)
    while i + 4 <= n:
        if data[i] != 0xFF:
            i += 1
            continue
        marker = data[i + 1]
        if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7 or marker == 0xFF:
            i += 1 if marker == 0xFF else 2
            continue
        seg = struct.unpack(">H", data[i + 2:i + 4])[0]
        # SOF0..SOF15,排除 DHT(C4)/JPG(C8)/DAC(CC)
        if 0xC0 <= marker <= 0xCF and marker not in (0xC4, 0xC8, 0xCC):
            if i + 9 > n:
                break
            h, w = struct.unpack(">HH", data[i + 5:i + 9])
            return w, h
        i += 2 + seg
    raise NotAnImage("JPEG 缺少尺寸段")


def _webp_size(data: bytes) -> tuple[int, int]:
    chunk = data[12:16]
    if chunk == b"VP8X" and len(data) >= 30:
        w = int.from_bytes(data[24:27], "little") + 1
        h = int.from_bytes(data[27:30], "little") + 1
        return w, h
    if chunk == b"VP8 " and len(data) >= 30:
        w, h = struct.unpack("<HH", data[26:30])
        return w & 0x3FFF, h & 0x3FFF
    if chunk == b"VP8L" and len(data) >= 25:
        b = data[21:25]
        w = 1 + (((b[1] & 0x3F) << 8) | b[0])
        h = 1 + (((b[3] & 0x0F) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
        return w, h
    raise NotAnImage("WebP 文件头无法识别")


def has_c2pa(data: bytes, mime: str) -> bool:
    """是否带 C2PA 内容凭证(OpenAI 生成图自带签名清单;用代码二次保存后通常丢失)。"""
    if mime == "image/png":
        i = 8
        n = len(data)
        while i + 8 <= n:
            size = struct.unpack(">I", data[i:i + 4])[0]
            ctype = data[i + 4:i + 8]
            if ctype == b"caBX":
                return True
            if ctype == b"IEND":
                return False
            i += 12 + size
        return False
    # JPEG(APP11 JUMBF)/ WebP(C2PA 块):清单里一定有 "c2pa" 标签
    return b"c2pa" in data[:2 * 1024 * 1024] or b"C2PA" in data[:64]
