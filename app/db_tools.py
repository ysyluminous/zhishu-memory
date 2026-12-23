# -*- coding: utf-8 -*-
"""结构化数据操作层（B1 / t-20261217-8b7d5f，父卡 t-20261217-eab943）。

为什么要有这一层：常规 agent 用 MCP 连数据库，增删改查都得在宿主临时写
psycopg 脚本（logs/db-debug.log、logs/_diag*.txt 就是这类产物）。这里把
「查库」做成 MCP 工具，让 agent 一条调用内拿到结果，同时把写操作管住。

设计口径（用户拍板的方向）：
- 只读放行：SELECT / WITH(只读) / EXPLAIN / SHOW / VALUES，强制行数上限。
- 写操作三步：dry-run（事务内执行后 rollback，拿到受影响行镜像）→
  确认 preview_token → apply（事务提交 + 备份入库）。
- 危险动作清单硬拦：DDL/DCL、DROP/TRUNCATE/ALTER、多语句、SELECT INTO、
  COPY/文件函数/扩展、UPDATE/DELETE 无 WHERE 或恒真 WHERE。
- 库白名单：db_key 只能取自 MEM_DB_DSNS + 内置 mem/zhishu；
  客户端永远不传连接串（防跳库注入）。
- 一切调用留痕：mem.task_event（action=db_query/db_apply/db_rollback），
  变更前后行落 mem.db_change_backup，可按 backup_id 精确还原。

已知限制（v1，不假装能做）：
- 只支持单语句；DDL/DCL 一律拒绝。
- db_rollback 只对 INSERT/DELETE 做精确还原；UPDATE 只有执行后镜像，
  缺 before，故明确拒绝并提示人工处理。
"""
from __future__ import annotations

import hashlib
import json
import os
import re
from typing import Any

import psycopg

from .config import MEM_DSN, ZHISHU_DSN

TABLE = "mem.db_change_backup"
DEFAULT_LIMIT = 200          # 只读查询缺省行数上限
PREVIEW_ROWS = 50            # 预览返回的最大行数
TIMEOUT_MS = 5000            # statement_timeout
MAX_STMT_CHARS = 20000

READ_HEAD = ("select", "with", "explain", "show", "values")
DML_HEAD = ("insert", "update", "delete", "merge", "replace")

# 危险词（词边界，大小写不敏感）：出现即拒。注意不含 set/into——它们分别是
# UPDATE 与 INSERT 的合法组成，改为按语句类型单独判定。
FORBIDDEN_WORDS = (
    "drop", "alter", "truncate", "create", "grant", "revoke", "copy",
    "vacuum", "cluster", "reindex", "notify", "listen", "discard",
    "pg_sleep", "pg_read_", "pg_write_", "lo_import", "lo_export",
    "dblink", "program", "shell", "attach", "import", "export",
    "extension", "procedure", "security", "refresh",
)


# --------------------------------------------------------------------------
# 配置与连接
# --------------------------------------------------------------------------
def _dsns() -> dict[str, str]:
    """可用库白名单：环境 MEM_DB_DSNS（JSON object）覆盖/补充内置 mem、zhishu。"""
    out: dict[str, str] = {}
    if MEM_DSN:
        out["mem"] = MEM_DSN
    if ZHISHU_DSN:
        out["zhishu"] = ZHISHU_DSN
    raw = os.getenv("MEM_DB_DSNS", "").strip()
    if raw:
        try:
            extra = json.loads(raw)
            if isinstance(extra, dict):
                for k, v in extra.items():
                    if isinstance(k, str) and isinstance(v, str) and v.startswith("postgresql"):
                        out[k.strip()] = v
        except Exception:
            pass
    return out


def dbs() -> list[str]:
    """对外只暴露 key 列表（不含连接串）。"""
    return sorted(_dsns())


def _conn(db_key: str):
    dsns = _dsns()
    dsn = dsns.get(db_key)
    if not dsn:
        raise ValueError(
            f"未知库 key：{db_key}；可用：{','.join(sorted(dsns)) or '(未配置)'}"
            "（连接串只从服务端配置读取，不接受入参）")
    return psycopg.connect(dsn)


# --------------------------------------------------------------------------
# 语句解析与门禁
# --------------------------------------------------------------------------
def _strip_comments(sql: str) -> str:
    s = re.sub(r"/\*[\s\S]*?\*/", " ", sql or "")
    s = re.sub(r"--[^\n]*", " ", s)
    return s


def split_statements(sql: str) -> list[str]:
    """剥注释后按分号切分；空段丢弃。多语句会在 validate 阶段被拒。"""
    body = _strip_comments(sql).strip()
    parts = [p.strip() for p in body.split(";")]
    return [p for p in parts if p]


def _head_kw(stmt: str) -> str:
    m = re.match(r"\s*([a-z_]+)", stmt or "", re.I)
    return (m.group(1).lower() if m else "")


def classify(stmt: str) -> str:
    kw = _head_kw(stmt)
    if kw in READ_HEAD:
        return "read"
    if kw in DML_HEAD:
        return "dml"
    return "forbidden"


def validate(sql: str) -> tuple[str, list[str]]:
    """返回 (kind, errors)。kind ∈ read|dml|forbidden。errors 非空即拒绝。"""
    errs: list[str] = []
    if len(sql or "") > MAX_STMT_CHARS:
        errs.append(f"语句超长（>{MAX_STMT_CHARS} 字符）")
    stmts = split_statements(sql)
    if not stmts:
        return "forbidden", ["空语句"]
    if len(stmts) > 1:
        errs.append(f"多语句不被允许（检测到 {len(stmts)} 条）")
    stmt = stmts[0]
    kind = classify(stmt)

    low = " " + re.sub(r"\s+", " ", stmt.lower()) + " "
    for w in FORBIDDEN_WORDS:
        if re.search(r"(?<![a-z0-9_])" + re.escape(w) + r"(?![a-z0-9_])", low):
            errs.append(f"命中危险词『{w}』，本工具不支持该类语句")

    if kind == "read":
        if re.search(r"(?<![a-z0-9_])into(?![a-z0-9_])", low):
            errs.append("SELECT INTO / COPY TO 类外带语句不被允许")
        m = re.match(r"\s*with\b(.*)", stmt, re.I | re.S)
        if m and re.search(r"\b(insert|update|delete|merge)\b", m.group(1), re.I):
            errs.append("WITH 子句中含写操作，本工具只允许只读 WITH")
    elif kind == "dml":
        kw = _head_kw(stmt)
        if kw in ("update", "delete"):
            if not re.search(r"\bwhere\b", stmt, re.I):
                errs.append(f"{kw.upper()} 必须带 WHERE（不允许全表改写）")
            elif re.search(r"(?i)\bwhere\s+(true|1\s*=\s*1)\s*$", stmt.strip()):
                errs.append("WHERE 为恒真条件，视为全表改写，拒绝")
    else:
        errs.append(f"不支持的语句类型（开头：{_head_kw(stmt) or '?'}）")
    return kind, errs


def _ensure_returning(stmt: str) -> str:
    if re.search(r"\breturning\b", stmt, re.I):
        return stmt.rstrip().rstrip(";")
    return stmt.rstrip().rstrip(";") + " returning *"


def _wrap_limit(stmt: str, limit: int) -> str:
    """无 LIMIT 的 SELECT/WITH/VALUES 包一层，避免大表全量回传。"""
    if re.search(r"\blimit\b", stmt, re.I):
        return stmt
    return f"select * from (\n{stmt}\n) __b1_wrap limit {int(limit)}"


def _table_of(stmt: str) -> str:
    """从 DML 语句提取目标表（含 schema）。提取失败返回 ''。"""
    m = (re.search(r"(?i)\bupdate\s+([a-z0-9_\.]+)", stmt)
         or re.search(r"(?i)\b(?:insert\s+into|merge\s+into|delete\s+from)\s+([a-z0-9_\.]+)", stmt))
    return (m.group(1) if m else "").strip('"')


def _pks(conn, table: str) -> list[str]:
    """查主键列（无主键返回 []）。"""
    if not table:
        return []
    schema, _, name = table.partition(".")
    if not name:
        name, schema = schema, "public"
    with conn.cursor() as cur:
        cur.execute(
            """select kcu.column_name from information_schema.table_constraints tc
               join information_schema.key_column_usage kcu
                 on kcu.constraint_name = tc.constraint_name
                and kcu.table_schema = tc.table_schema and kcu.table_name = tc.table_name
               where tc.constraint_type='PRIMARY KEY' and tc.table_schema=%s and tc.table_name=%s
               order by kcu.ordinal_position""",
            (schema, name),
        )
        return [r[0] for r in cur.fetchall()]


# --------------------------------------------------------------------------
# 执行
# --------------------------------------------------------------------------
def _plain(v: Any) -> Any:
    if isinstance(v, (dict, list, tuple)):
        return json.loads(json.dumps(v, ensure_ascii=False, default=str))
    if hasattr(v, "isoformat"):
        return v.isoformat()
    return v


def _rows_of(cur, cap: int) -> tuple[list[str], list[dict[str, Any]], int]:
    cols = [d.name for d in cur.description] if cur.description else []
    out: list[dict[str, Any]] = []
    n = 0
    for row in cur.fetchall():
        n += 1
        if len(out) < cap:
            out.append({c: _plain(row[i]) for i, c in enumerate(cols)})
    return cols, out, n


def query(db_key: str, sql: str, limit: int = DEFAULT_LIMIT) -> dict[str, Any]:
    """只读执行。返回列/行/行数；任何异常转为 ok=False + 中文错误。"""
    kind, errs = validate(sql)
    if errs:
        return {"ok": False, "error": "；".join(errs)}
    if kind != "read":
        return {"ok": False, "error": "db_query 只接受只读语句（写请用 db_apply）"}
    stmt = split_statements(sql)[0]
    head = _head_kw(stmt)
    if head in ("select", "with", "values"):
        stmt = _wrap_limit(stmt, max(1, min(int(limit or DEFAULT_LIMIT), 1000)))
    try:
        conn = _conn(db_key)
        try:
            conn.execute(f"set statement_timeout = {TIMEOUT_MS}")
            cur = conn.execute(stmt)
            cols, rows, n = _rows_of(cur, PREVIEW_ROWS)
            return {"ok": True, "db": db_key, "kind": "read", "sql": stmt,
                    "columns": cols, "rows": rows, "row_count": n}
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "db": db_key, "error": f"查询失败：{e}"}


def _run_txn(db_key: str, stmt: str, commit: bool) -> tuple[list[dict[str, Any]], int, Any]:
    """执行带 RETURNING 的语句；commit=False 时回滚（dry-run）。"""
    conn = _conn(db_key)
    try:
        conn.execute(f"set statement_timeout = {TIMEOUT_MS}")
        cur = conn.execute(_ensure_returning(stmt))
        _cols, rows, n = _rows_of(cur, PREVIEW_ROWS)
        if commit:
            conn.commit()
        else:
            conn.rollback()
        return rows, n, None
    except Exception as e:  # noqa: BLE001
        try:
            conn.rollback()
        except Exception:
            pass
        return [], 0, e
    finally:
        conn.close()


def _preview_token(db_key: str, stmt: str, affected: int) -> str:
    base = f"{db_key}|{stmt}|{affected}"
    return hashlib.sha256(base.encode("utf-8")).hexdigest()[:16]


def _mirror(stmt: str, ret: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(before_rows, after_rows)。DELETE 的 RETURNING 是旧行（=before）；
    INSERT 无 before；UPDATE 只能拿到 after（v1 不支持精确回滚）。"""
    kw = _head_kw(stmt)
    if kw == "delete":
        return ret, []
    return [], ret


def _save_backup(db_key: str, stmt: str, table: str, pk_cols: list[str],
                 before: list[dict], after: list[dict], affected: int,
                 by_user: str, by_ai: str, card_id: str) -> int:
    with psycopg.connect(MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute(
                f"insert into {TABLE} (db_key, stmt, table_name, pk_cols, stmt_hash, "
                f"before_rows, after_rows, affected, by_ai, by_user, card_id) "
                f"values (%s,%s,%s,%s::jsonb,%s,%s::jsonb,%s::jsonb,%s,%s,%s,%s) returning id",
                (db_key, stmt, table, json.dumps(pk_cols),
                 hashlib.sha256(stmt.encode()).hexdigest()[:16],
                 json.dumps(before, ensure_ascii=False, default=str),
                 json.dumps(after, ensure_ascii=False, default=str),
                 int(affected), by_ai or "", by_user or "owner", card_id or ""),
            )
            rid = cur.fetchone()[0]
        c.commit()
    return int(rid)


def apply(db_key: str, sql: str, confirm: bool = False,
          token: str = "", by_user: str = "", by_ai: str = "",
          card_id: str = "") -> dict[str, Any]:
    """DML 两步走：先 dry-run 拿预览（confirm=False），确认后落库。"""
    kind, errs = validate(sql)
    if errs:
        return {"ok": False, "error": "；".join(errs)}
    if kind != "dml":
        return {"ok": False, "error": "db_apply 只接受 DML（INSERT/UPDATE/DELETE…）"}
    stmt = split_statements(sql)[0]

    d_rows, d_n, err = _run_txn(db_key, stmt, commit=False)
    if err is not None:
        return {"ok": False, "db": db_key, "dry_run": True,
                "error": f"dry-run 失败（语句未执行）：{err}"}
    tok = _preview_token(db_key, stmt, d_n)
    if not confirm:
        return {"ok": True, "db": db_key, "kind": "dml", "dry_run": True,
                "affected": d_n, "rows": d_rows,
                "preview_token": tok,
                "hint": "确认无误后用 confirm=true 且 preview_token 相同再次调用以落库"}
    if token != tok:
        return {"ok": False, "db": db_key, "error": "preview_token 不匹配，请重新 dry-run"}

    table = _table_of(stmt)
    # 备份需要的 pk 要在**目标库**上查（dry-run 的连接已关）
    pk_cols: list[str] = []
    try:
        c = _conn(db_key)
        try:
            pk_cols = _pks(c, table)
        finally:
            c.close()
    except Exception:
        pk_cols = []

    got, n, err = _run_txn(db_key, stmt, commit=True)
    if err is not None:
        return {"ok": False, "db": db_key, "dry_run": False, "error": f"执行失败：{err}"}

    before, after = _mirror(stmt, got)
    bid = _save_backup(db_key, stmt, table, pk_cols, before, after, n, by_user, by_ai, card_id)
    _audit(by_user, by_ai, "db_apply", db_key, stmt, {"backup_id": bid, "affected": n})
    return {"ok": True, "db": db_key, "kind": "dml", "dry_run": False,
            "affected": n, "backup_id": bid,
            "before_rows": before[:PREVIEW_ROWS], "after_rows": after[:PREVIEW_ROWS],
            "rollback_hint": "db_rollback 仅精确支持 INSERT/DELETE；UPDATE 需人工按备份行核对"}


def rollback(backup_id: int, by_user: str = "", by_ai: str = "") -> dict[str, Any]:
    """按备份还原：INSERT→删新行；DELETE→插回旧行；UPDATE→拒绝（无 before 镜像）。"""
    with psycopg.connect(MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute(f"select * from {TABLE} where id=%s", (int(backup_id),))
            row = cur.fetchone()
            if not row:
                return {"ok": False, "error": f"备份不存在：{backup_id}"}
            cols = [d.name for d in cur.description]
            b = dict(zip(cols, row))
        c.commit()

    if b.get("rolled_back"):
        return {"ok": False, "error": "该备份已被回滚过（防重复还原）"}
    before = b.get("before_rows") or []
    after = b.get("after_rows") or []
    table = b.get("table_name") or ""
    pk_cols = list(b.get("pk_cols") or [])
    db_key = b["db_key"]

    kw = _head_kw(b.get("stmt") or "")
    if kw == "update" or (not before and not after):
        return {"ok": False, "db": db_key,
                "error": "该备份无法精确还原：UPDATE 只有执行后镜像（无 before），或备份无行数据；请人工按备份表核对处理"}
    if not table or not pk_cols:
        return {"ok": False, "db": db_key, "error": "备份缺 table_name/pk_cols，无法自动还原"}

    try:
        conn = _conn(db_key)
        try:
            conn.execute(f"set statement_timeout = {TIMEOUT_MS}")
            with conn.cursor() as cur:
                if kw == "insert":
                    _delete_by_pk(cur, table, pk_cols, after)
                else:  # delete
                    _insert_rows(cur, table, before)
            conn.commit()
        finally:
            conn.close()
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "db": db_key, "error": f"回滚失败：{e}"}

    with psycopg.connect(MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute(f"update {TABLE} set rolled_back=true where id=%s", (int(backup_id),))
        c.commit()
    _audit(by_user, by_ai, "db_rollback", db_key, f"backup={backup_id}",
           {"backup_id": int(backup_id), "rows": len(after) if kw == "insert" else len(before)})
    return {"ok": True, "db": db_key, "backup_id": int(backup_id),
            "restored": len(after) if kw == "insert" else len(before)}


def _delete_by_pk(cur, table: str, pk_cols: list[str], rows: list[dict]) -> None:
    for r in rows:
        cond = " and ".join(f"{c} = %s" for c in pk_cols)
        cur.execute(f"delete from {table} where {cond}", [r.get(c) for c in pk_cols])


def _insert_rows(cur, table: str, rows: list[dict]) -> None:
    for r in rows:
        cols = list(r.keys())
        ph = ",".join(["%s"] * len(cols))
        cur.execute(f"insert into {table} ({','.join(cols)}) values ({ph})",
                    [r.get(c) for c in cols])


def _audit(user_id: str, ai_id: str, action: str, db_key: str, stmt: str, payload: dict) -> None:
    try:
        from . import task_board as _tb
        _tb.audit(user_id=user_id or "owner", card_key="", action=action,
                  actor=(ai_id or user_id or "owner"),
                  note=f"{action} · {db_key} · {stmt[:120]}",
                  payload={"db": db_key,
                           "stmt_sha": hashlib.sha256(stmt.encode()).hexdigest()[:16],
                           **payload})
    except Exception:
        pass


# --------------------------------------------------------------------------
# MCP 注册（与 skills_mcp 同风格：模块自持注册函数）
# --------------------------------------------------------------------------
def register_db_tools(mcp, need_user) -> None:  # noqa: ANN001
    @mcp.tool
    def db_dbs() -> dict[str, Any]:
        """列出可用库的 key（只出 key，不出连接串）。"""
        return {"ok": True, "dbs": dbs()}

    @mcp.tool
    def db_query(db_key: str, sql: str, limit: int = 200) -> dict[str, Any]:
        """在受控库上执行只读 SQL（SELECT/WITH/EXPLAIN/SHOW），返回列与行。

        用途：查库不用写 python 脚本。db_key 只能是服务端白名单（mem/zhishu/
        creator_dev…），连接串不可传。强制行数上限（默认 200）与 5s 超时。
        危险语句（DDL/DROP/COPY/多语句/SELECT INTO）会被拒绝并给出原因。
        """
        try:
            user = need_user()
            out = query(db_key, sql, limit=limit)
            stmts = split_statements(sql)
            _audit(user["id"], "", "db_query", db_key, stmts[0] if stmts else sql,
                   {"ok": bool(out.get("ok"))})
            return out
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    @mcp.tool
    def db_apply(db_key: str, sql: str, confirm: bool = False,
                 preview_token: str = "", ai_id: str = "", card_id: str = "") -> dict[str, Any]:
        """执行 DML（INSERT/UPDATE/DELETE/MERGE），两步受控。

        第一次调用（confirm=false）只做 dry-run：事务内执行后回滚，返回受影响
        行的镜像与 preview_token。确认后带 confirm=true 且 preview_token 相同
        再调一次才真正落库；落库前自动备份受影响行（mem.db_change_backup）。
        UPDATE/DELETE 必须带 WHERE。db_rollback 只精确支持 INSERT/DELETE。
        """
        try:
            user = need_user()
            return apply(db_key, sql, confirm=confirm, token=preview_token,
                         by_user=user["id"], by_ai=ai_id, card_id=card_id)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}

    @mcp.tool
    def db_rollback(backup_id: int, ai_id: str = "") -> dict[str, Any]:
        """按备份 id 还原一次 DML（仅精确支持 INSERT/DELETE；UPDATE 会明确拒绝）。"""
        try:
            user = need_user()
            return rollback(backup_id, by_user=user["id"], by_ai=ai_id)
        except Exception as e:  # noqa: BLE001
            return {"ok": False, "error": str(e)}
