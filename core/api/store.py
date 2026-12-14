"""
接口测试数据持久化（SQLite）
============================
存放位置：`~/.vehicle_test_app/api_lab.db`，与用例库分开，互不影响。

内容：
- api_collections  集合树（支持父子）
- api_requests     请求定义（method/url/headers/query/body/auth/断言/提取）
- api_environments 环境变量（{{host}} 之类占位符的取值来源）
- api_history      每次调用的结果摘要（状态码/耗时/大小/断言通过情况）

线程说明：每次操作独立开关连接，避免执行线程与 UI 线程共用 cursor。
"""

import contextlib
import json
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

DB_FILE = str(Path.home() / ".vehicle_test_app" / "api_lab.db")

_REQUEST_FIELDS = (
    "id", "collection_id", "name", "kind", "method", "url", "headers", "query",
    "body", "body_type", "auth", "timeout", "verify", "follow_redirects",
    "assertions", "extract", "messages", "expect", "sort", "tags", "notes",
)

_SCHEMA = """
CREATE TABLE IF NOT EXISTS api_collections (
    id          TEXT PRIMARY KEY,
    name        TEXT NOT NULL,
    parent_id   TEXT DEFAULT '',
    sort        INTEGER DEFAULT 0,
    created_at  REAL,
    updated_at  REAL
);
CREATE TABLE IF NOT EXISTS api_requests (
    id               TEXT PRIMARY KEY,
    collection_id    TEXT DEFAULT '',
    name             TEXT DEFAULT '',
    kind             TEXT DEFAULT 'http',
    method           TEXT DEFAULT 'GET',
    url              TEXT DEFAULT '',
    headers          TEXT DEFAULT '{}',
    query            TEXT DEFAULT '{}',
    body             TEXT DEFAULT '',
    body_type        TEXT DEFAULT 'none',
    auth             TEXT DEFAULT '{}',
    timeout          REAL DEFAULT 10,
    verify           INTEGER DEFAULT 1,
    follow_redirects INTEGER DEFAULT 1,
    assertions       TEXT DEFAULT '[]',
    extract          TEXT DEFAULT '{}',
    messages         TEXT DEFAULT '[]',
    expect           TEXT DEFAULT '{}',
    sort             INTEGER DEFAULT 0,
    tags             TEXT DEFAULT '',
    notes            TEXT DEFAULT '',
    created_at       REAL,
    updated_at       REAL
);
CREATE TABLE IF NOT EXISTS api_environments (
    id         TEXT PRIMARY KEY,
    name       TEXT NOT NULL,
    variables  TEXT DEFAULT '{}',
    is_default INTEGER DEFAULT 0,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS api_history (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id  TEXT,
    name        TEXT,
    ts          REAL,
    status      INTEGER,
    ms          REAL,
    size        INTEGER,
    ok          INTEGER,
    env         TEXT,
    error       TEXT,
    summary     TEXT,
    assertions  TEXT
);
CREATE INDEX IF NOT EXISTS idx_api_req_col ON api_requests(collection_id);
CREATE INDEX IF NOT EXISTS idx_api_hist_req ON api_history(request_id, ts DESC);
"""


def _new_id() -> str:
    return uuid.uuid4().hex[:12]


def _loads(raw: Any, default: Any) -> Any:
    if raw in (None, ""):
        return default
    if isinstance(raw, (dict, list)):
        return raw
    try:
        return json.loads(raw)
    except Exception:
        return default


class ApiStore:
    """接口测试的集合 / 请求 / 环境 / 历史存储"""

    def __init__(self, db_path: str = DB_FILE):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        with self._conn() as conn:
            conn.executescript(_SCHEMA)
            self._migrate(conn)
            if not conn.execute("SELECT 1 FROM api_environments LIMIT 1").fetchall():
                conn.execute(
                    "INSERT INTO api_environments (id,name,variables,is_default,updated_at)"
                    " VALUES (?,?,?,1,?)",
                    (_new_id(), "默认环境", json.dumps({"host": "127.0.0.1"}, ensure_ascii=False),
                     time.time()),
                )

    @contextlib.contextmanager
    def _conn(self):
        """
        事务 + 关闭都要管：sqlite3 的 `with conn:` 只提交不关闭（Windows 上会占住
        文件句柄），而 contextlib.closing 只关闭不提交（写入全被回滚），
        所以自己包一层，调用方仍统一用 `with self._conn() as conn:`。
        """
        conn = sqlite3.connect(self.db_path, timeout=5.0)
        conn.row_factory = sqlite3.Row
        try:
            with conn:
                yield conn
        finally:
            conn.close()

    def _migrate(self, conn: sqlite3.Connection) -> None:
        """给已存在的旧库补列（CREATE TABLE IF NOT EXISTS 不会变更结构）"""
        have = {r["name"] for r in conn.execute("PRAGMA table_info(api_requests)").fetchall()}
        for column, ddl in (("kind", "TEXT DEFAULT 'http'"),
                            ("messages", "TEXT DEFAULT '[]'"),
                            ("expect", "TEXT DEFAULT '{}'")):
            if column not in have:
                conn.execute(f"ALTER TABLE api_requests ADD COLUMN {column} {ddl}")

    # ---------- 集合 ----------

    def list_collections(self) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM api_collections ORDER BY sort, created_at").fetchall()
        return [dict(r) for r in rows]

    def create_collection(self, name: str, parent_id: str = "") -> str:
        cid = _new_id()
        now = time.time()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO api_collections (id,name,parent_id,sort,created_at,updated_at)"
                " VALUES (?,?,?,?,?,?)", (cid, name or "新建集合", parent_id, 0, now, now))
        return cid

    def rename_collection(self, cid: str, name: str) -> None:
        with self._conn() as conn:
            conn.execute("UPDATE api_collections SET name=?, updated_at=? WHERE id=?",
                         (name, time.time(), cid))

    def delete_collection(self, cid: str) -> None:
        """删除集合，并级联删除全部后代集合（不止一层）及其请求与历史"""
        with self._conn() as conn:
            ids = [r["id"] for r in conn.execute(
                "WITH RECURSIVE tree(id) AS ("
                "  SELECT id FROM api_collections WHERE id=?"
                "  UNION ALL"
                "  SELECT c.id FROM api_collections c JOIN tree t ON c.parent_id=t.id)"
                " SELECT id FROM tree", (cid,)).fetchall()] or [cid]
            marks = ",".join("?" * len(ids))
            conn.execute(
                f"DELETE FROM api_history WHERE request_id IN"
                f" (SELECT id FROM api_requests WHERE collection_id IN ({marks}))", ids)
            conn.execute(
                f"DELETE FROM api_requests WHERE collection_id IN ({marks})", ids)
            conn.execute(f"DELETE FROM api_collections WHERE id IN ({marks})", ids)

    # ---------- 请求 ----------

    def _row_to_request(self, row: sqlite3.Row) -> Dict[str, Any]:
        item = dict(row)
        for key, default in (("headers", {}), ("query", {}), ("auth", {}),
                             ("assertions", []), ("extract", {}),
                             ("messages", []), ("expect", {})):
            item[key] = _loads(item.get(key), default)
        item["kind"] = str(item.get("kind") or "http").lower()
        item["verify"] = bool(item.get("verify", 1))
        item["follow_redirects"] = bool(item.get("follow_redirects", 1))
        return item

    def list_requests(self, collection_id: Optional[str] = None) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM api_requests"
        args: tuple = ()
        if collection_id is not None:
            sql += " WHERE collection_id=?"
            args = (collection_id,)
        sql += " ORDER BY sort, created_at"
        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [self._row_to_request(r) for r in rows]

    def get_request(self, rid: str) -> Optional[Dict[str, Any]]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM api_requests WHERE id=?", (rid,)).fetchone()
        return self._row_to_request(row) if row else None

    def create_request(self, defn: Dict[str, Any]) -> str:
        rid = defn.get("id") or _new_id()
        now = time.time()
        with self._conn() as conn:
            conn.execute("""
                INSERT INTO api_requests (
                    id, collection_id, name, kind, method, url, headers, query, body,
                    body_type, auth, timeout, verify, follow_redirects,
                    assertions, extract, messages, expect, sort, tags, notes,
                    created_at, updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            """, (
                rid, defn.get("collection_id", ""), defn.get("name", "新建请求"),
                str(defn.get("kind") or "http").lower(),
                (defn.get("method") or "GET").upper(), defn.get("url", ""),
                json.dumps(defn.get("headers") or {}, ensure_ascii=False),
                json.dumps(defn.get("query") or {}, ensure_ascii=False),
                defn.get("body") if not isinstance(defn.get("body"), (dict, list))
                else json.dumps(defn.get("body"), ensure_ascii=False),
                defn.get("body_type") or "none",
                json.dumps(defn.get("auth") or {}, ensure_ascii=False),
                float(defn.get("timeout") or 10.0),
                1 if defn.get("verify", True) else 0,
                1 if defn.get("follow_redirects", True) else 0,
                json.dumps(defn.get("assertions") or [], ensure_ascii=False),
                json.dumps(defn.get("extract") or {}, ensure_ascii=False),
                json.dumps(defn.get("messages") or [], ensure_ascii=False),
                json.dumps(defn.get("expect") or {}, ensure_ascii=False),
                int(defn.get("sort") or 0), defn.get("tags", ""), defn.get("notes", ""),
                now, now,
            ))
        return rid

    def update_request(self, rid: str, defn: Dict[str, Any]) -> None:
        fields = {
            "collection_id": defn.get("collection_id", ""),
            "name": defn.get("name", ""),
            "kind": str(defn.get("kind") or "http").lower(),
            "method": (defn.get("method") or "GET").upper(),
            "url": defn.get("url", ""),
            "headers": json.dumps(defn.get("headers") or {}, ensure_ascii=False),
            "query": json.dumps(defn.get("query") or {}, ensure_ascii=False),
            "body": defn.get("body") if not isinstance(defn.get("body"), (dict, list))
                    else json.dumps(defn.get("body"), ensure_ascii=False),
            "body_type": defn.get("body_type") or "none",
            "auth": json.dumps(defn.get("auth") or {}, ensure_ascii=False),
            "timeout": float(defn.get("timeout") or 10.0),
            "verify": 1 if defn.get("verify", True) else 0,
            "follow_redirects": 1 if defn.get("follow_redirects", True) else 0,
            "assertions": json.dumps(defn.get("assertions") or [], ensure_ascii=False),
            "extract": json.dumps(defn.get("extract") or {}, ensure_ascii=False),
            "messages": json.dumps(defn.get("messages") or [], ensure_ascii=False),
            "expect": json.dumps(defn.get("expect") or {}, ensure_ascii=False),
            "tags": defn.get("tags", ""),
            "notes": defn.get("notes", ""),
            "updated_at": time.time(),
        }
        sets = ", ".join(f"{k}=?" for k in fields)
        with self._conn() as conn:
            conn.execute(f"UPDATE api_requests SET {sets} WHERE id=?",
                         (*fields.values(), rid))

    def delete_request(self, rid: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM api_requests WHERE id=?", (rid,))
            conn.execute("DELETE FROM api_history WHERE request_id=?", (rid,))

    # ---------- 环境 ----------

    def list_environments(self) -> List[Dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM api_environments ORDER BY is_default DESC, name").fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["variables"] = _loads(item.get("variables"), {})
            item["is_default"] = bool(item.get("is_default"))
            out.append(item)
        return out

    def create_environment(self, name: str, variables: Optional[Dict[str, Any]] = None) -> str:
        eid = _new_id()
        with self._conn() as conn:
            conn.execute(
                "INSERT INTO api_environments (id,name,variables,is_default,updated_at)"
                " VALUES (?,?,?,?,?)",
                (eid, name or "新建环境",
                 json.dumps(variables or {}, ensure_ascii=False), 0, time.time()))
        return eid

    def update_environment(self, eid: str, name: str = None,
                           variables: Dict[str, Any] = None,
                           is_default: bool = None) -> None:
        fields: Dict[str, Any] = {"updated_at": time.time()}
        if name is not None:
            fields["name"] = name
        if variables is not None:
            fields["variables"] = json.dumps(variables, ensure_ascii=False)
        sets = ", ".join(f"{k}=?" for k in fields)
        with self._conn() as conn:
            conn.execute(f"UPDATE api_environments SET {sets} WHERE id=?",
                         (*fields.values(), eid))
            if is_default:
                conn.execute("UPDATE api_environments SET is_default=0 WHERE id<>?", (eid,))
                conn.execute("UPDATE api_environments SET is_default=1 WHERE id=?", (eid,))

    def delete_environment(self, eid: str) -> None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT is_default FROM api_environments WHERE id=?", (eid,)).fetchone()
            conn.execute("DELETE FROM api_environments WHERE id=?", (eid,))
            if row and row["is_default"]:
                nxt = conn.execute("SELECT id FROM api_environments LIMIT 1").fetchone()
                if nxt:
                    conn.execute("UPDATE api_environments SET is_default=1 WHERE id=?",
                                 (nxt["id"],))

    def default_environment(self) -> Dict[str, Any]:
        envs = self.list_environments()
        for env in envs:
            if env["is_default"]:
                return env
        return envs[0] if envs else {"id": "", "name": "默认环境", "variables": {}}

    # ---------- 历史 ----------

    def add_history(self, record: Dict[str, Any]) -> None:
        with self._conn() as conn:
            conn.execute("""
                INSERT INTO api_history
                    (request_id,name,ts,status,ms,size,ok,env,error,summary,assertions)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)
            """, (
                record.get("request_id", ""), record.get("name", ""),
                record.get("ts") or time.time(), int(record.get("status") or 0),
                float(record.get("ms") or 0.0), int(record.get("size") or 0),
                1 if record.get("ok") else 0, record.get("env", ""),
                str(record.get("error") or "")[:500],
                str(record.get("summary") or "")[:500],
                json.dumps(record.get("assertions") or [], ensure_ascii=False)[:20000],
            ))
            # 逐请求保留最近 200 条（全局 LIMIT 会把老请求的历史整体删光）
            rid = record.get("request_id", "")
            if rid:
                conn.execute(
                    "DELETE FROM api_history WHERE request_id=? AND id NOT IN"
                    " (SELECT id FROM api_history WHERE request_id=?"
                    "  ORDER BY ts DESC LIMIT 200)", (rid, rid))
            # 总量兜底，避免长期堆积
            conn.execute("DELETE FROM api_history WHERE id NOT IN"
                         " (SELECT id FROM api_history ORDER BY ts DESC LIMIT 5000)")

    def list_history(self, request_id: Optional[str] = None,
                     limit: int = 100) -> List[Dict[str, Any]]:
        sql = "SELECT * FROM api_history"
        args: tuple = ()
        if request_id:
            sql += " WHERE request_id=?"
            args = (request_id,)
        sql += " ORDER BY ts DESC LIMIT ?"
        args += (int(limit),)
        with self._conn() as conn:
            rows = conn.execute(sql, args).fetchall()
        out = []
        for r in rows:
            item = dict(r)
            item["assertions"] = _loads(item.get("assertions"), [])
            item["ok"] = bool(item.get("ok"))
            out.append(item)
        return out

    def clear_history(self, request_id: Optional[str] = None) -> None:
        with self._conn() as conn:
            if request_id:
                conn.execute("DELETE FROM api_history WHERE request_id=?", (request_id,))
            else:
                conn.execute("DELETE FROM api_history")

    # ---------- 导入导出 ----------

    def export_json(self) -> Dict[str, Any]:
        return {
            "format": "vehicle-api-lab",
            "version": 1,
            "exported_at": time.time(),
            "collections": self.list_collections(),
            "requests": self.list_requests(),
            "environments": self.list_environments(),
        }

    def import_json(self, data: Dict[str, Any]) -> Dict[str, int]:
        """导入自有格式（按 id 去重覆盖），返回统计"""
        counts = {"collections": 0, "requests": 0, "environments": 0}
        for col in data.get("collections") or []:
            with self._conn() as conn:
                conn.execute("""
                    INSERT INTO api_collections (id,name,parent_id,sort,created_at,updated_at)
                    VALUES (?,?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                        parent_id=excluded.parent_id, sort=excluded.sort
                """, (col.get("id") or _new_id(), col.get("name", "导入集合"),
                      col.get("parent_id", ""), int(col.get("sort") or 0),
                      col.get("created_at") or time.time(), time.time()))
            counts["collections"] += 1
        for req in data.get("requests") or []:
            req = dict(req)
            req.pop("created_at", None)
            existing = self.get_request(req.get("id") or "")
            if existing:
                self.update_request(req["id"], req)
            else:
                self.create_request(req)
            counts["requests"] += 1
        for env in data.get("environments") or []:
            with self._conn() as conn:
                conn.execute("""
                    INSERT INTO api_environments (id,name,variables,is_default,updated_at)
                    VALUES (?,?,?,?,?)
                    ON CONFLICT(id) DO UPDATE SET name=excluded.name,
                        variables=excluded.variables
                """, (env.get("id") or _new_id(), env.get("name", "导入环境"),
                      json.dumps(env.get("variables") or {}, ensure_ascii=False),
                      1 if env.get("is_default") else 0, time.time()))
            counts["environments"] += 1
        return counts

    def import_postman(self, collection: Dict[str, Any]) -> Dict[str, int]:
        """
        导入 Postman Collection v2.x。递归展开 folder，把 item 映射为请求。
        保留 method/url/headers/body；断言（pm.test 脚本）无法静态解析，导入后需补。
        """
        root_name = str(collection.get("info", {}).get("name") or "Postman 导入")
        root_id = self.create_collection(root_name)
        stats = {"collections": 1, "requests": 0}

        def walk(items, parent_id):
            for entry in items or []:
                if not isinstance(entry, dict):
                    continue
                if entry.get("item"):
                    cid = self.create_collection(str(entry.get("name") or "folder"), parent_id)
                    stats["collections"] += 1
                    walk(entry["item"], cid)
                    continue
                req = entry.get("request")
                if req is None:
                    continue
                if isinstance(req, str):
                    req = {"method": "GET", "url": req}
                url = req.get("url")
                if isinstance(url, dict):
                    url = url.get("raw", "")
                headers = {}
                for h in req.get("header") or []:
                    if isinstance(h, dict) and h.get("key"):
                        headers[str(h["key"])] = str(h.get("value", ""))
                body, body_type = "", "none"
                raw_body = req.get("body") or {}
                if isinstance(raw_body, dict):
                    mode = raw_body.get("mode")
                    if mode == "raw":
                        body = raw_body.get("raw", "")
                        body_type = "json" if "json" in str(
                            headers.get("Content-Type", "")).lower() or str(body).lstrip().startswith("{") \
                            else "raw"
                    elif mode in ("urlencoded", "formdata"):
                        pairs = raw_body.get(mode) or []
                        body = {str(p.get("key")): str(p.get("value", ""))
                                for p in pairs if isinstance(p, dict) and p.get("key")}
                        body_type = "form"
                self.create_request({
                    "collection_id": parent_id,
                    "name": str(entry.get("name") or url or "请求"),
                    "method": str(req.get("method") or "GET").upper(),
                    "url": str(url or ""),
                    "headers": headers,
                    "body": body,
                    "body_type": body_type,
                    "timeout": 10.0,
                })
                stats["requests"] += 1

        walk(collection.get("item"), root_id)
        return stats