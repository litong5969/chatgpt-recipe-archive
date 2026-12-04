import base64
import json

import pytest
from conftest import make_image

from caipu import ingest
from caipu.imageinfo import NotAnImage, sniff
from caipu.store import name_key, normalize_ingredients, parse_time
from caipu.web import Service


class QuietNotifier:
    def __init__(self):
        self.sent = []

    def async_send(self, *a, **kw):
        self.sent.append(a)


def svc_for(store, fetch=None):
    return Service(store, notifier=QuietNotifier(), fetch=fetch)


def push_json(svc, img, **meta):
    body = json.dumps({**meta, "image_base64": base64.b64encode(img).decode()}).encode()
    return svc.ingest("application/json", body)


def multipart(fields: dict, image: bytes, boundary="----caipuTEST"):
    out = b""
    for k, v in fields.items():
        out += f'--{boundary}\r\nContent-Disposition: form-data; name="{k}"\r\n\r\n'.encode() + v.encode() + b"\r\n"
    out += (f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="a.png"\r\n'
            f"Content-Type: image/png\r\n\r\n").encode() + image + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return f"multipart/form-data; boundary={boundary}", out


# ---------- 图片识别 ----------
@pytest.mark.parametrize("fmt", ["PNG", "JPEG", "WEBP"])
def test_sniff_formats(fmt):
    mime, w, h = sniff(make_image(fmt, (1024, 1365)))
    assert (w, h) == (1024, 1365)
    assert mime.endswith(fmt.lower().replace("jpeg", "jpeg"))


def test_sniff_rejects_garbage():
    with pytest.raises(NotAnImage):
        sniff(b"hello world, not an image")


# ---------- 规范化 ----------
def test_name_key_ignores_spacing_and_punctuation():
    assert name_key("番茄 炒蛋!") == name_key("番茄炒蛋") == name_key("番茄炒蛋。")


def test_ingredients_forms():
    assert normalize_ingredients([{"name": "鸡腿", "amount": "600g"}]) == [{"name": "鸡腿", "amount": "600g"}]
    assert normalize_ingredients("鸡腿 600g,土豆 2 个、盐适量") == [
        {"name": "鸡腿", "amount": "600g"}, {"name": "土豆", "amount": "2 个"}, {"name": "盐", "amount": "适量"}]
    assert normalize_ingredients(["鸡腿600克", "鸡蛋 两个", "葱花"]) == [
        {"name": "鸡腿", "amount": "600克"}, {"name": "鸡蛋", "amount": "两个"}, {"name": "葱花", "amount": ""}]
    assert normalize_ingredients('[{"name":"米","amount":"1 杯"}]') == [{"name": "米", "amount": "1 杯"}]


def test_parse_time():
    assert parse_time("2026-12-03T18:30:00-05:00") == "2026-12-03T23:30:00+00:00"
    assert parse_time(1796340000) == parse_time("2026-12-03T23:20:00Z") == parse_time(1796340000000)
    assert parse_time("昨天") is None


# ---------- 入库 ----------
def test_ingest_json_preserves_bytes_and_dims(store):
    svc = svc_for(store)
    img = make_image("PNG", (768, 1024))
    status, r = push_json(svc, img, dish_name="红烧鸡腿", category="家常菜", ingredients="鸡腿 600g",
                          generated_at="2026-12-01T18:00:00Z", conversation_url="https://chatgpt.com/c/abc",
                          source_id="file_1")
    assert status == 201 and r["status"] == "created" and (r["width"], r["height"]) == (768, 1024)
    d = store.dish(r["dish_id"])
    v = d["versions"][0]
    assert (store.dir / v["file"]).read_bytes() == img  # 原图字节不变
    assert v["file"].startswith("originals/2026/12/") and v["file"].endswith(".png")
    assert v["thumb"] and (store.dir / v["thumb"]).exists()
    assert d["category"] == "家常菜" and v["ingredients"] == [{"name": "鸡腿", "amount": "600g"}]


def test_multipart_byte_exact(store):
    svc = svc_for(store)
    img = make_image("PNG", (300, 400)) + b"\r\n--trailing\r\n\x00\xff"  # 含 CRLF 与边界样字节
    ctype, body = multipart({"meta": json.dumps({"dish_name": "清蒸鲈鱼", "source_id": "s-mp"})}, img)
    # 结尾垃圾字节不影响 PNG 头识别;关键是落盘字节完全一致
    status, r = svc.ingest(ctype, body)
    assert status == 201
    v = store.dish(r["dish_id"])["versions"][0]
    assert (store.dir / v["file"]).read_bytes() == img


def test_multipart_plain_fields(store):
    svc = svc_for(store)
    ctype, body = multipart({"dish_name": "蒜蓉西兰花", "ingredients": "西兰花 300g\n蒜 4 瓣"}, make_image())
    status, r = svc.ingest(ctype, body)
    assert status == 201
    assert store.dish(r["dish_id"])["versions"][0]["ingredients"][1] == {"name": "蒜", "amount": "4 瓣"}


def test_dedup_by_source_id_and_sha(store):
    svc = svc_for(store)
    img = make_image()
    assert push_json(svc, img, dish_name="A", source_id="x1")[0] == 201
    s, r = push_json(svc, img, dish_name="A", source_id="x2")  # 同字节不同 id
    assert s == 200 and r["status"] == "duplicate"
    s, r = push_json(svc, make_image(color=(1, 2, 3)), dish_name="A", source_id="x1")  # 同 id 不同字节
    assert s == 200 and r["status"] == "duplicate"
    assert store.stats()["versions"] == 1


def test_versions_grouped_and_numbered_by_generated_time(store):
    svc = svc_for(store)
    _, r2 = push_json(svc, make_image(color=(2, 2, 2)), dish_name="番茄炒蛋", generated_at="2026-11-02T00:00:00Z",
                      version_note="少油")
    _, r1 = push_json(svc, make_image(color=(1, 1, 1)), dish_name="番茄 炒蛋", generated_at="2026-10-01T00:00:00Z")
    assert r1["dish_id"] == r2["dish_id"]
    assert r1["version_no"] == 1  # 补推的旧图排在前面
    d = store.dish(r1["dish_id"])
    assert [v["version_note"] for v in d["versions"]] == ["", "少油"]
    assert [v["no"] for v in d["versions"]] == [1, 2]


def test_delete_leaves_tombstone(store):
    svc = svc_for(store)
    img = make_image()
    _, r = push_json(svc, img, dish_name="凉拌黄瓜", source_id="del-1")
    v = store.dish(r["dish_id"])["versions"][0]
    store.delete_version(r["version_id"])
    assert not (store.dir / v["file"]).exists()
    assert store.dish(r["dish_id"]) is None  # 最后一个版本删掉,菜也没了
    s, r2 = push_json(svc, img, dish_name="凉拌黄瓜", source_id="del-1")
    assert s == 200 and r2["status"] == "deleted"
    assert store.missing(["del-1", "never"]) == ["never"]


def test_rename_into_existing_dish_merges(store):
    svc = svc_for(store)
    _, a = push_json(svc, make_image(color=(1, 0, 0)), dish_name="可乐鸡翅")
    _, b = push_json(svc, make_image(color=(0, 1, 0)), dish_name="可乐鸡翅中")
    store.update_dish(b["dish_id"], favorite=True)
    target = store.update_dish(b["dish_id"], name="可乐鸡翅")
    assert target == a["dish_id"]
    d = store.dish(a["dish_id"])
    assert len(d["versions"]) == 2 and d["favorite"] == 1


def test_move_split_version(store):
    svc = svc_for(store)
    _, a = push_json(svc, make_image(color=(1, 0, 0)), dish_name="红烧肉")
    _, b = push_json(svc, make_image(color=(0, 1, 0)), dish_name="红烧肉")
    new_id = store.move_version(b["version_id"], new_name="东坡肉")
    assert new_id != a["dish_id"] and len(store.dish(new_id)["versions"]) == 1
    back = store.move_version(b["version_id"], dish_id=a["dish_id"])
    assert back == a["dish_id"] and store.dish(new_id) is None


def test_rejects(store):
    svc = svc_for(store)
    assert push_json(svc, make_image(), category="x")[0] == 400  # 缺菜名
    assert svc.ingest("application/json", b'{"dish_name":"a","image_base64":"!!!"}')[0] == 400
    assert push_json(svc, b"GIF89a....", dish_name="a")[0] == 415
    assert svc.ingest("text/plain", b"hi")[0] == 415
    assert push_json(svc, make_image(), dish_name="a", generated_at="不是时间")[0] == 400


def test_image_url_uses_fetch(store):
    img = make_image()
    seen = []
    svc = svc_for(store, fetch=lambda u: seen.append(u) or img)
    body = json.dumps({"dish_name": "葱油拌面", "image_url": "https://files.example/x.png"}).encode()
    assert svc.ingest("application/json", body)[0] == 201 and seen == ["https://files.example/x.png"]


def test_fetch_url_blocks_internal_and_http():
    with pytest.raises(ingest.BadRequest):
        ingest.fetch_url("http://example.com/a.png")
    with pytest.raises(ingest.BadRequest):
        ingest.fetch_url("https://127.0.0.1/a.png")
    with pytest.raises(ingest.BadRequest):
        ingest.fetch_url("https://192.168.1.10/a.png")


def test_openai_file_id_refs(store):
    img = make_image()
    seen = []
    svc = svc_for(store, fetch=lambda u: seen.append(u) or img)
    body = json.dumps({"dish_name": "可乐鸡翅", "openaiFileIdRefs": [
        {"name": "x.txt", "id": "file-txt", "mime_type": "text/plain", "download_link": "https://f.example/t"},
        {"name": "a.png", "id": "file-abc", "mime_type": "image/png", "download_link": "https://f.example/a"}]}).encode()
    status, r = svc.ingest("application/json", body)
    assert status == 201 and seen == ["https://f.example/a"]
    assert store.missing(["file-abc"]) == []  # 未给 source_id 时用文件 id


def test_duplicate_push_backfills_conversation_url(store):
    svc = svc_for(store)
    img = make_image(color=(9, 9, 9))
    _, r = push_json(svc, img, dish_name="小鸡炖蘑菇", source_id="file_x")
    s, r2 = push_json(svc, img, dish_name="小鸡炖蘑菇", source_id="file_x",
                      conversation_url="https://chatgpt.com/share/abc")
    assert s == 200 and r2["status"] == "duplicate" and r2["linked"] is True
    v = store.dish(r["dish_id"])["versions"][0]
    assert v["conversation_url"] == "https://chatgpt.com/share/abc"
    s, r3 = push_json(svc, img, dish_name="小鸡炖蘑菇", source_id="file_x",
                      conversation_url="https://chatgpt.com/c/other")
    assert "linked" not in r3  # 不覆盖已有链接
    assert store.dish(r["dish_id"])["versions"][0]["conversation_url"] == "https://chatgpt.com/share/abc"
    store.update_version(v["id"], conversation_url="https://chatgpt.com/c/manual")
    assert store.dish(r["dish_id"])["versions"][0]["conversation_url"] == "https://chatgpt.com/c/manual"
