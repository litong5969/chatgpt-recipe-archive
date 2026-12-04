"""「只存最终成品」:原始生成图(C2PA)与加工成品配对规则。"""
import base64
import json
import struct
import zlib

from conftest import make_image

from caipu.imageinfo import has_c2pa
from caipu.web import Service


class QuietNotifier:
    def __init__(self):
        self.sent = []

    def async_send(self, *a, **kw):
        self.sent.append(a)


def with_c2pa(png: bytes) -> bytes:
    """在 IHDR 后插入一个 caBX 块,模拟 OpenAI 生成图自带的内容凭证。"""
    body = b"jumbc2pa-fake-manifest"
    chunk = struct.pack(">I", len(body)) + b"caBX" + body + struct.pack(">I", zlib.crc32(b"caBX" + body))
    return png[:33] + chunk + png[33:]


def push(svc, img, **meta):
    return svc.ingest("application/json", json.dumps({**meta, "image_base64": base64.b64encode(img).decode()}).encode())


def test_detect_c2pa():
    plain = make_image("PNG", (100, 120))
    assert not has_c2pa(plain, "image/png")
    assert has_c2pa(with_c2pa(plain), "image/png")


def test_original_then_final_keeps_final(store):
    n = QuietNotifier()
    svc = Service(store, notifier=n)
    orig = with_c2pa(make_image("PNG", (1199, 1312), (10, 20, 30)))
    final = make_image("PNG", (1199, 1599), (10, 20, 31))
    s1, r1 = push(svc, orig, dish_name="地三鲜", source_id="gen-1")
    s2, r2 = push(svc, final, dish_name="地三鲜", source_id="fin-1")
    assert r1["status"] == r2["status"] == "created"
    d = store.dish(r2["dish_id"])
    assert [(v["width"], v["height"], v["provenance"]) for v in d["versions"]] == [(1199, 1599, "processed")]
    assert push(svc, orig, dish_name="地三鲜", source_id="gen-1")[1]["status"] == "deleted"  # 重推不收回
    assert len(n.sent) == 1  # 只为第一张发过一次「新菜谱」通知,成品替换不再重复通知


def test_final_then_original_is_superseded(store):
    svc = Service(store, notifier=QuietNotifier())
    final = make_image("PNG", (1199, 1599), (1, 2, 3))
    orig = with_c2pa(make_image("PNG", (1199, 1312), (1, 2, 4)))
    push(svc, final, dish_name="地三鲜")
    s, r = push(svc, orig, dish_name="地三鲜")
    assert s == 200 and r["status"] == "superseded"
    assert store.stats()["versions"] == 1


def test_two_originals_both_kept(store):
    svc = Service(store, notifier=QuietNotifier())
    push(svc, with_c2pa(make_image("PNG", (1086, 1448), (5, 5, 5))), dish_name="水饺")
    push(svc, with_c2pa(make_image("PNG", (1086, 1448), (6, 6, 6))), dish_name="水饺")
    assert store.stats()["versions"] == 2
    assert {v["provenance"] for v in store.dishes()[0]["versions"]} == {"generated"}


def test_unrelated_sizes_not_paired(store):
    svc = Service(store, notifier=QuietNotifier())
    push(svc, with_c2pa(make_image("PNG", (1086, 1448), (7, 7, 7))), dish_name="可乐鸡翅")
    push(svc, make_image("PNG", (800, 1000), (8, 8, 8)), dish_name="可乐鸡翅")
    assert store.stats()["versions"] == 2
