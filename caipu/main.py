"""进程入口:python -m caipu.main(容器 PostArgs)。"""
from __future__ import annotations

import os
import signal
import sys
import threading
from http.server import ThreadingHTTPServer
from pathlib import Path

from . import imageinfo, thumbs
from .store import Store
from .web import Service, make_internal_handler, make_public_handler

PUBLIC_PORT = int(os.environ.get("CAIPU_PUBLIC_PORT", "8943"))
INTERNAL_PORT = int(os.environ.get("CAIPU_INTERNAL_PORT", "8942"))


def backfill_thumbs(store: Store) -> None:
    """启动时补做缺失的缩略图(比如 Pillow 后装、或上次中途重启)。"""
    for v in store.versions_without_thumb():
        try:
            rel = thumbs.make(store.dir, v["file"], v["sha256"])
            if rel:
                store.set_thumb(v["id"], rel)
        except Exception as e:
            store.log("warn", "thumb", f"补缩略图失败 v{v['id']}:{e!r}")


def backfill_provenance(store: Store) -> None:
    """v1.0 → v1.1:给旧版本补「原始生成 / 加工」标记。"""
    for r in store.db.execute("SELECT id, file, mime FROM versions WHERE provenance='unknown'").fetchall():
        try:
            data = (store.dir / r["file"]).read_bytes()
            with store.lock:
                store.db.execute("UPDATE versions SET provenance=? WHERE id=?",
                                 ("generated" if imageinfo.has_c2pa(data, r["mime"]) else "processed", r["id"]))
        except OSError as e:
            store.log("warn", "provenance", f"补标记失败 v{r['id']}:{e!r}")


def main():
    # 容器里是 PID 1:不装处理器时 SIGTERM 被忽略,docker stop 要等 10 秒强杀
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    store = Store(Path(os.environ.get("CAIPU_DATA", "/caipu/data")))
    if not store.secrets.get("ingest_token"):
        store.log("error", "config", "secrets.json 缺 ingest_token,接收口将拒绝一切推送")
    svc = Service(store)
    backfill_provenance(store)
    threading.Thread(target=backfill_thumbs, args=(store,), daemon=True, name="thumbs").start()
    pub = ThreadingHTTPServer(("0.0.0.0", PUBLIC_PORT), make_public_handler(svc))
    threading.Thread(target=pub.serve_forever, daemon=True, name="public").start()
    internal = ThreadingHTTPServer(("0.0.0.0", INTERNAL_PORT), make_internal_handler(svc))
    store.log("info", "start", f"caipu 启动:接收口 :{PUBLIC_PORT} / 菜谱页 :{INTERNAL_PORT}")
    internal.serve_forever()


if __name__ == "__main__":
    main()
