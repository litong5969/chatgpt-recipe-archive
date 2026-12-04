"""经 Home Assistant 的 webhook 自动化发通知(服务只持有 webhook id,不持有 HA 令牌)。

需要配置 ha_base(CAIPU_HA_BASE)与 ha_webhook_id(CAIPU_HA_WEBHOOK_ID);任一缺失则不发通知。

同一 kind 的告警在 THROTTLE 秒内只发一次;new_recipe 不节流。
"""
from __future__ import annotations

import json
import threading
import time
import urllib.request

THROTTLE = 6 * 3600


class Notifier:
    def __init__(self, store):
        self.store = store
        self._last: dict[str, float] = {}
        self._lock = threading.Lock()

    def send(self, kind: str, title: str, message: str, url: str = "", throttle: bool = True) -> bool:
        with self._lock:
            now = time.monotonic()
            if throttle and now - self._last.get(kind, -1e9) < THROTTLE:
                return False
            self._last[kind] = now
        wid = self.store.secrets.get("ha_webhook_id")
        if not wid or not self.store.config.get("ha_base"):
            return False
        body = json.dumps({"title": title, "message": message, "url": url}).encode()
        req = urllib.request.Request(f"{self.store.config['ha_base'].rstrip('/')}/api/webhook/{wid}",
                                     data=body, method="POST", headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                return 200 <= r.status < 300
        except Exception as e:  # 通知失败只记日志,不影响入库
            self.store.log("warn", "notify", f"推送失败:{e}")
            return False

    def async_send(self, *a, **kw) -> None:
        threading.Thread(target=self.send, args=a, kwargs=kw, daemon=True).start()
