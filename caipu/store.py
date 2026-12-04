"""SQLite + 文件存储:菜(dish)→ 版本(version),墓碑、事件日志、设置。

原图按 sha256 内容寻址落盘,字节原样;所有写操作在一把锁内完成(ThreadingHTTPServer 多线程)。
"""
from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import threading
import unicodedata
from pathlib import Path

from .imageinfo import EXT

SCHEMA = """
CREATE TABLE IF NOT EXISTS dishes(
  id INTEGER PRIMARY KEY,
  name TEXT NOT NULL,
  name_key TEXT NOT NULL UNIQUE,
  category TEXT NOT NULL DEFAULT '',
  favorite INTEGER NOT NULL DEFAULT 0,
  created_at TEXT NOT NULL,
  updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS versions(
  id INTEGER PRIMARY KEY,
  dish_id INTEGER NOT NULL REFERENCES dishes(id),
  source_id TEXT UNIQUE,
  sha256 TEXT NOT NULL UNIQUE,
  file TEXT NOT NULL,
  mime TEXT NOT NULL,
  width INTEGER NOT NULL,
  height INTEGER NOT NULL,
  bytes INTEGER NOT NULL,
  thumb TEXT,
  generated_at TEXT,
  synced_at TEXT NOT NULL,
  conversation_url TEXT NOT NULL DEFAULT '',
  version_note TEXT NOT NULL DEFAULT '',
  ingredients TEXT NOT NULL DEFAULT '[]',
  notes TEXT NOT NULL DEFAULT '',
  fulltext TEXT NOT NULL DEFAULT '',
  origin TEXT NOT NULL DEFAULT 'push',
  provenance TEXT NOT NULL DEFAULT 'unknown',
  raw TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS versions_dish ON versions(dish_id);
CREATE TABLE IF NOT EXISTS tombstones(
  sha256 TEXT NOT NULL,
  source_id TEXT,
  dish_name TEXT NOT NULL DEFAULT '',
  deleted_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS tomb_sha ON tombstones(sha256);
CREATE INDEX IF NOT EXISTS tomb_src ON tombstones(source_id);
CREATE TABLE IF NOT EXISTS events(
  id INTEGER PRIMARY KEY,
  time TEXT NOT NULL,
  level TEXT NOT NULL,
  kind TEXT NOT NULL,
  message TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT NOT NULL);
"""

DEFAULT_CATEGORY = "未分类"
MAX_EVENTS = 3000


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def name_key(name: str) -> str:
    """菜名规范化键:NFKC、小写、去空白/标点/符号。「番茄 炒蛋!」与「番茄炒蛋」视为同一道菜。"""
    s = unicodedata.normalize("NFKC", name).lower()
    return "".join(ch for ch in s if unicodedata.category(ch)[0] not in "PZSC")


def parse_time(value) -> str | None:
    """ISO8601 字符串或 epoch 秒 → UTC ISO(秒精度);无法解析返回 None。无时区的按 UTC 处理。"""
    if value in (None, ""):
        return None
    try:
        if isinstance(value, (int, float)) or re.fullmatch(r"\d{9,13}(\.\d+)?", str(value)):
            v = float(value)
            if v > 1e12:  # 毫秒
                v /= 1000
            t = dt.datetime.fromtimestamp(v, dt.timezone.utc)
        else:
            t = dt.datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=dt.timezone.utc)
        return t.astimezone(dt.timezone.utc).isoformat(timespec="seconds")
    except (ValueError, OverflowError, OSError):
        return None


_SPLIT = re.compile("[\n,\uff0c\u3001;\uff1b]+")
_AMOUNT = re.compile("^(.+?)\\s*[:\uff1a]?\\s*((?:\u7ea6|\u5927\u7ea6)?\\s*(?:\\d|\u534a|\u9002\u91cf|\u5c11\u8bb8|\u82e5\u5e72)[\\s\\S]*)$")


def normalize_ingredients(value) -> list[dict]:
    """接受 [{name, amount}] / ["鸡腿 600g"] / "鸡腿 600g,土豆 2 个" → [{name, amount}]。"""
    if value in (None, ""):
        return []
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith("["):
            try:
                return normalize_ingredients(json.loads(stripped))
            except ValueError:
                pass
        value = [p for p in _SPLIT.split(value)]
    out = []
    if not isinstance(value, list):
        return out
    for item in value:
        if isinstance(item, dict):
            name = str(item.get("name") or item.get("名称") or "").strip()
            amount = str(item.get("amount") or item.get("用量") or "").strip()
        else:
            text = str(item).strip()
            if not text:
                continue
            m = _AMOUNT.match(text)
            if m:
                name, amount = m.group(1).strip(), m.group(2).strip()
            elif re.search(r"\s", text):
                name, amount = (x.strip() for x in text.rsplit(None, 1))
            else:
                name, amount = text, ""
        if name:
            out.append({"name": name[:40], "amount": amount[:40]})
    return out[:60]


def _env(mapping: dict) -> dict:
    return {k: os.environ[v].strip() for k, v in mapping.items() if os.environ.get(v, "").strip()}


class Store:
    def __init__(self, data_dir: Path):
        self.dir = Path(data_dir)
        (self.dir / "originals").mkdir(parents=True, exist_ok=True)
        (self.dir / "thumbs").mkdir(parents=True, exist_ok=True)
        self.lock = threading.RLock()
        self.db = sqlite3.connect(self.dir / "caipu.db", check_same_thread=False, isolation_level=None)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA foreign_keys=ON")
        self.db.executescript(SCHEMA)
        cols = {r[1] for r in self.db.execute("PRAGMA table_info(versions)")}
        if "provenance" not in cols:  # v1.0 → v1.1 迁移
            self.db.execute("ALTER TABLE versions ADD COLUMN provenance TEXT NOT NULL DEFAULT 'unknown'")
        # 优先级:环境变量 > data/*.json > 默认值(环境变量便于 docker compose 部署)
        self.secrets = {**self._json_file("secrets.json"), **_env({
            "ingest_token": "CAIPU_INGEST_TOKEN", "ha_webhook_id": "CAIPU_HA_WEBHOOK_ID", "mcp_token": "CAIPU_MCP_TOKEN"})}
        self.config = {"ha_base": "", "public_base": "", "ingest_base": "", **self._json_file("config.json"),
                       **_env({"ha_base": "CAIPU_HA_BASE", "public_base": "CAIPU_PUBLIC_BASE",
                               "ingest_base": "CAIPU_INGEST_BASE"})}

    def _json_file(self, name: str) -> dict:
        p = self.dir / name
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}

    # ---------- 设置与日志 ----------
    def setting(self, key: str, default=None):
        row = self.db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return json.loads(row["value"]) if row else default

    def set_setting(self, key: str, value) -> None:
        with self.lock:
            self.db.execute("INSERT INTO settings(key,value) VALUES(?,?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                            (key, json.dumps(value, ensure_ascii=False)))

    def log(self, level: str, kind: str, message: str) -> None:
        print(f"[{level}] {kind}: {message}", flush=True)
        with self.lock:
            self.db.execute("INSERT INTO events(time,level,kind,message) VALUES(?,?,?,?)",
                            (now_iso(), level, kind, message[:1000]))
            self.db.execute("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - ?", (MAX_EVENTS,))

    def events(self, limit: int = 200) -> list[dict]:
        rows = self.db.execute("SELECT * FROM events ORDER BY id DESC LIMIT ?", (limit,)).fetchall()
        return [dict(r) for r in rows]

    # ---------- 入库 ----------
    def lookup(self, source_id: str | None, sha: str) -> dict | None:
        """已存在(按来源 id 或 sha256)→ 返回 {status: duplicate|deleted, ...};否则 None。"""
        q = "SELECT id, dish_id FROM versions WHERE sha256=?" + (" OR source_id=?" if source_id else "")
        row = self.db.execute(q, (sha, source_id) if source_id else (sha,)).fetchone()
        if row:
            return {"status": "duplicate", "version_id": row["id"], "dish_id": row["dish_id"]}
        q = "SELECT 1 FROM tombstones WHERE sha256=?" + (" OR source_id=?" if source_id else "")
        if self.db.execute(q, (sha, source_id) if source_id else (sha,)).fetchone():
            return {"status": "deleted"}
        return None

    def add_version(self, meta: dict, data: bytes, mime: str, width: int, height: int, origin: str = "push",
                    provenance: str = "unknown") -> dict:
        """meta 已经过 ingest.validate_meta 规范化。返回 {status: created|duplicate|deleted, dish_id, version_id}。"""
        sha = hashlib.sha256(data).hexdigest()
        source_id = meta.get("source_id") or None
        with self.lock:
            hit = self.lookup(source_id, sha)
            if hit:
                return hit
            gen = meta.get("generated_at")
            when = dt.datetime.fromisoformat(gen) if gen else dt.datetime.now(dt.timezone.utc)
            rel = f"originals/{when:%Y/%m}/{sha}.{EXT[mime]}"
            path = self.dir / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".part")
            tmp.write_bytes(data)
            os.replace(tmp, path)
            ts = now_iso()
            try:
                self.db.execute("BEGIN")
                dish_id = self._ensure_dish(meta["dish_name"], meta.get("category") or "", ts)
                cur = self.db.execute(
                    "INSERT INTO versions(dish_id,source_id,sha256,file,mime,width,height,bytes,generated_at,synced_at,"
                    "conversation_url,version_note,ingredients,notes,fulltext,origin,provenance,raw) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (dish_id, source_id, sha, rel, mime, width, height, len(data), gen, ts,
                     meta.get("conversation_url", ""), meta.get("version_note", ""),
                     json.dumps(meta.get("ingredients", []), ensure_ascii=False), meta.get("notes", ""),
                     meta.get("text", ""), origin, provenance,
                     json.dumps(meta.get("raw", {}), ensure_ascii=False)[:20000]))
                self.db.execute("UPDATE dishes SET updated_at=? WHERE id=?", (ts, dish_id))
                self.db.execute("COMMIT")
            except Exception:
                self.db.execute("ROLLBACK")
                path.unlink(missing_ok=True)
                raise
            return {"status": "created", "dish_id": dish_id, "version_id": cur.lastrowid, "sha256": sha, "file": rel}

    def _ensure_dish(self, name: str, category: str, ts: str) -> int:
        key = name_key(name) or name
        row = self.db.execute("SELECT id, category FROM dishes WHERE name_key=?", (key,)).fetchone()
        if row:
            if category and row["category"] in ("", DEFAULT_CATEGORY):
                self.db.execute("UPDATE dishes SET category=? WHERE id=?", (category, row["id"]))
            return row["id"]
        cur = self.db.execute("INSERT INTO dishes(name,name_key,category,created_at,updated_at) VALUES(?,?,?,?,?)",
                              (name, key, category or DEFAULT_CATEGORY, ts, ts))
        return cur.lastrowid

    def set_thumb(self, version_id: int, rel: str) -> None:
        with self.lock:
            self.db.execute("UPDATE versions SET thumb=? WHERE id=?", (rel, version_id))

    def missing(self, source_ids: list[str]) -> list[str]:
        out = []
        for sid in source_ids:
            if not self.db.execute("SELECT 1 FROM versions WHERE source_id=? UNION ALL "
                                   "SELECT 1 FROM tombstones WHERE source_id=?", (sid, sid)).fetchone():
                out.append(sid)
        return out

    # ---------- 查询 ----------
    @staticmethod
    def _version_dict(r: sqlite3.Row) -> dict:
        d = {k: r[k] for k in r.keys() if k not in ("raw",)}
        d["ingredients"] = json.loads(d["ingredients"] or "[]")
        return d

    def dishes(self) -> list[dict]:
        """全部菜 + 各自版本(按生成时间升序编号 v1..vn)。菜谱规模百~千级,前端一次拿全量做搜索筛选。"""
        dishes = {r["id"]: {**dict(r), "versions": []} for r in self.db.execute("SELECT * FROM dishes")}
        rows = self.db.execute("SELECT * FROM versions ORDER BY COALESCE(generated_at, synced_at), id")
        for r in rows:
            d = dishes.get(r["dish_id"])
            if d is not None:
                v = self._version_dict(r)
                v["no"] = len(d["versions"]) + 1
                d["versions"].append(v)
        return [d for d in dishes.values() if d["versions"]]

    def dish(self, dish_id: int) -> dict | None:
        return next((d for d in self.dishes() if d["id"] == dish_id), None)

    def stats(self) -> dict:
        one = lambda q: self.db.execute(q).fetchone()[0]  # noqa: E731
        return {"dishes": one("SELECT COUNT(*) FROM dishes"), "versions": one("SELECT COUNT(*) FROM versions"),
                "bytes": one("SELECT COALESCE(SUM(bytes),0) FROM versions"),
                "last_synced": one("SELECT MAX(synced_at) FROM versions")}

    def categories(self) -> list[str]:
        return [r[0] for r in self.db.execute("SELECT DISTINCT category FROM dishes ORDER BY category")]

    # ---------- 编辑 ----------
    def update_dish(self, dish_id: int, name: str | None = None, category: str | None = None,
                    favorite: bool | None = None) -> int:
        """返回编辑后的 dish_id(改名撞上已有菜名时并入那道菜,返回对方 id)。"""
        with self.lock:
            row = self.db.execute("SELECT * FROM dishes WHERE id=?", (dish_id,)).fetchone()
            if not row:
                raise KeyError(dish_id)
            ts = now_iso()
            target = dish_id
            if name is not None and name.strip() and name.strip() != row["name"]:
                key = name_key(name) or name.strip()
                other = self.db.execute("SELECT id FROM dishes WHERE name_key=? AND id<>?", (key, dish_id)).fetchone()
                if other:
                    target = other["id"]
                    self.db.execute("UPDATE versions SET dish_id=? WHERE dish_id=?", (target, dish_id))
                    if row["favorite"]:
                        self.db.execute("UPDATE dishes SET favorite=1 WHERE id=?", (target,))
                    self.db.execute("DELETE FROM dishes WHERE id=?", (dish_id,))
                else:
                    self.db.execute("UPDATE dishes SET name=?, name_key=?, updated_at=? WHERE id=?",
                                    (name.strip(), key, ts, dish_id))
            if category is not None:
                self.db.execute("UPDATE dishes SET category=?, updated_at=? WHERE id=?",
                                (category.strip() or DEFAULT_CATEGORY, ts, target))
            if favorite is not None:
                self.db.execute("UPDATE dishes SET favorite=? WHERE id=?", (1 if favorite else 0, target))
            return target

    def fill_conversation_url(self, version_id: int, url: str) -> bool:
        """只在原记录没有会话链接时补上(不覆盖);返回是否补了。"""
        with self.lock:
            cur = self.db.execute("UPDATE versions SET conversation_url=? WHERE id=? AND conversation_url=''",
                                  (url, version_id))
            return cur.rowcount > 0

    def update_version(self, version_id: int, version_note: str | None = None, ingredients=None,
                       notes: str | None = None, conversation_url: str | None = None) -> None:
        with self.lock:
            if not self.db.execute("SELECT 1 FROM versions WHERE id=?", (version_id,)).fetchone():
                raise KeyError(version_id)
            if version_note is not None:
                self.db.execute("UPDATE versions SET version_note=? WHERE id=?", (version_note.strip()[:200], version_id))
            if ingredients is not None:
                self.db.execute("UPDATE versions SET ingredients=? WHERE id=?",
                                (json.dumps(normalize_ingredients(ingredients), ensure_ascii=False), version_id))
            if notes is not None:
                self.db.execute("UPDATE versions SET notes=? WHERE id=?", (notes.strip()[:4000], version_id))
            if conversation_url is not None:
                url = conversation_url.strip()[:500]
                if url and not url.startswith(("https://", "http://")):
                    raise ValueError("会话链接必须是 http(s) 链接")
                self.db.execute("UPDATE versions SET conversation_url=? WHERE id=?", (url, version_id))

    def move_version(self, version_id: int, dish_id: int | None = None, new_name: str | None = None) -> int:
        """把版本挪到另一道菜(dish_id)或拆成新菜(new_name;撞名则并入)。返回目标 dish_id。"""
        with self.lock:
            v = self.db.execute("SELECT dish_id FROM versions WHERE id=?", (version_id,)).fetchone()
            if not v:
                raise KeyError(version_id)
            old = v["dish_id"]
            if dish_id is None:
                if not (new_name and new_name.strip()):
                    raise ValueError("需要 dish_id 或 new_name")
                cat = self.db.execute("SELECT category FROM dishes WHERE id=?", (old,)).fetchone()["category"]
                dish_id = self._ensure_dish(new_name.strip(), cat, now_iso())
            elif not self.db.execute("SELECT 1 FROM dishes WHERE id=?", (dish_id,)).fetchone():
                raise KeyError(dish_id)
            self.db.execute("UPDATE versions SET dish_id=? WHERE id=?", (dish_id, version_id))
            self._drop_if_empty(old)
            return dish_id

    def pair_candidates(self, dish_id: int, exclude_id: int, since_iso: str) -> list[dict]:
        """同一道菜、指定时间之后入库的其他版本(用于「原始生成图 ↔ 加工成品」配对)。"""
        rows = self.db.execute("SELECT id, width, height, provenance, synced_at FROM versions "
                               "WHERE dish_id=? AND id<>? AND synced_at>=?", (dish_id, exclude_id, since_iso))
        return [dict(r) for r in rows]

    def delete_version(self, version_id: int) -> None:
        with self.lock:
            v = self.db.execute("SELECT v.*, d.name AS dish_name FROM versions v JOIN dishes d ON d.id=v.dish_id "
                                "WHERE v.id=?", (version_id,)).fetchone()
            if not v:
                raise KeyError(version_id)
            self.db.execute("INSERT INTO tombstones(sha256,source_id,dish_name,deleted_at) VALUES(?,?,?,?)",
                            (v["sha256"], v["source_id"], v["dish_name"], now_iso()))
            self.db.execute("DELETE FROM versions WHERE id=?", (version_id,))
            self._drop_if_empty(v["dish_id"])
        for rel in (v["file"], v["thumb"]):
            if rel:
                (self.dir / rel).unlink(missing_ok=True)

    def _drop_if_empty(self, dish_id: int) -> None:
        if not self.db.execute("SELECT 1 FROM versions WHERE dish_id=?", (dish_id,)).fetchone():
            self.db.execute("DELETE FROM dishes WHERE id=?", (dish_id,))

    def versions_without_thumb(self) -> list[dict]:
        return [dict(r) for r in self.db.execute("SELECT id, file, sha256 FROM versions WHERE thumb IS NULL")]
