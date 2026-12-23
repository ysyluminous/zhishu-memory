"""规则 / 经验权重层（PG 唯一真源；2026-12-23 t-20261223-060435）。

历史：2026-11-19 用户定：AI 在检索、编码、回写过程中要能自己把「铁律」提权、沉淀、触发。
规则不能埋在和普通文档同一个 pending 堆里；旧实现是 append-only JSONL
（data/audit/rules.jsonl），读时按 path 折叠。

2026-12-23 起：
- 默认后端 = PG：`mem.rule`（每 path 一行，当前状态）为唯一真源，多副本/重启不丢；
  DDL 见 migrations/2026-12-23-mem-rule.sql。
- 回退开关：`MEM_RULES_BACKEND=jsonl` 仍走旧 JSONL 文件路径（规则原样保留作回滚备份）。
- 连接惰性：import 本模块不连库；首次调用才建立连接（优先复用 service 的连接池）。
- 返回记录字段与旧 JSONL 记录兼容，并新增 scope/applies_to/review_on/version/supersedes。
"""
from __future__ import annotations

import contextlib
import json
import os
import pathlib
import re
import sys
import threading
import time
from datetime import date, datetime, timezone
from typing import Any

from .config import DATA_DIR

_ROOT = pathlib.Path(__file__).resolve().parents[1]
_PATH = pathlib.Path(os.getenv("MEM_RULES_PATH") or (DATA_DIR / "audit" / "rules.jsonl"))
_LOCK = threading.Lock()
# 2026-12-09（P0-C L1）：读文件时不再硬截断 200——按优先级排序后 limit（默认 1000），
# 由渲染层控量（gate_fast 的字符预算 + _gate_rule_items 的名额）。
MAX_RULES = 1000

_SCOPES = ("global", "project", "post", "tool", "agent")
_APPLY_KEYS = ("tools", "posts", "agents", "projects")

# mem.rule 的固定列顺序（读取/returning 共用，避免 SELECT * 顺序漂移）
_COLS = (
    "path", "user_id", "kind", "title", "summary", "priority", "pinned",
    "mandatory", "project", "topics", "approved", "source", "anchor", "by",
    "agent_id", "deleted", "superseded_by", "created_at", "updated_at",
    "scope", "applies_to", "review_on", "version", "supersedes",
)
_COL_SQL = ", ".join(_COLS)
_SELECT_SQL = f"select {_COL_SQL} from mem.rule"


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _backend() -> str:
    """当前后端：pg（默认）| jsonl（MEM_RULES_BACKEND=jsonl 回退旧文件路径）。"""
    raw = (os.environ.get("MEM_RULES_BACKEND") or "pg").strip().lower()
    return "jsonl" if raw in ("jsonl", "file", "fs") else "pg"


# ---------------------------------------------------------------------------
# 归一化纯函数（两个后端共用）
# ---------------------------------------------------------------------------

def _norm_priority(value: Any) -> int:
    try:
        return max(1, min(100, int(value)))
    except (TypeError, ValueError):
        return 50


def _norm_topics(value: Any) -> list[str]:
    if isinstance(value, list):
        raw = value
    else:
        raw = str(value or "").replace("，", ",").split(",")
    return [str(t).strip() for t in raw if str(t).strip()][:12]


def _norm_scope(value: Any, default: str = "global") -> str:
    scope = (str(value).strip().lower() if value is not None else "") or default
    if scope not in _SCOPES:
        raise ValueError(f"scope 只能是 {'/'.join(_SCOPES)}（收到 {value!r}）")
    return scope


def _norm_applies_to(value: Any) -> dict[str, list[str]]:
    """applies_to 归一：dict 或 JSON 字符串 → {tools/posts/agents/projects: [..]}；空={} 全局。"""
    if value is None:
        return {}
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return {}
        try:
            value = json.loads(text)
        except ValueError as exc:
            raise ValueError(f"applies_to 必须是 JSON 对象：{exc}") from None
    if not isinstance(value, dict):
        raise ValueError("applies_to 必须是 dict 或 JSON 对象")
    out: dict[str, list[str]] = {}
    for key in _APPLY_KEYS:
        raw = value.get(key)
        if raw is None:
            continue
        items = raw if isinstance(raw, (list, tuple, set)) else [raw]
        cleaned = [str(x).strip() for x in items if str(x).strip()]
        if cleaned:
            out[key] = cleaned[:20]
    return out


def _norm_review_on(value: Any) -> str:
    """review_on 归一：YYYY-MM-DD 或空串（清空）。非法值抛 ValueError。"""
    if value is None:
        return ""
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return ""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        raise ValueError(f"review_on 必须是 YYYY-MM-DD（收到 {value!r}）")
    try:
        datetime.strptime(text, "%Y-%m-%d")
    except ValueError:
        raise ValueError(f"review_on 不是合法日期：{value!r}") from None
    return text


def _iso(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    return str(value)


def _merge_rule(existing: dict[str, Any] | None, *, path: str, uid: str,
                kind: str = "rule", title: str = "", summary: str = "",
                priority: Any = 50, pinned: Any = False, project: str = "",
                topics: Any = None, approved: bool = False, source: str = "",
                anchor: str = "", by: str = "ai", mandatory: Any = None,
                scope: Any = None, applies_to: Any = None,
                review_on: Any = None, supersedes: Any = None,
                agent_id: Any = None) -> dict[str, Any]:
    """把 set_rule 入参和已存在记录合并成新记录（不落库，纯函数）。"""
    ex = existing or {}
    return {
        "path": path,
        "uid": uid,
        "kind": kind or "rule",
        "title": title or ex.get("title") or "",
        "summary": summary or ex.get("summary") or "",
        "priority": _norm_priority(priority),
        "pinned": bool(pinned),
        "mandatory": (bool(mandatory) if mandatory is not None
                      else bool(ex.get("mandatory"))),
        "project": (project or "").strip(),
        "topics": _norm_topics(topics if topics is not None else ex.get("topics")),
        "approved": bool(approved),
        "source": source or ex.get("source") or "",
        "anchor": anchor or ex.get("anchor") or "",
        "by": by,
        "agent_id": (str(agent_id).strip() if agent_id is not None
                     else str(ex.get("agent_id") or "")),
        "deleted": False,
        "scope": (_norm_scope(scope) if scope is not None
                  else str(ex.get("scope") or "global")),
        "applies_to": (_norm_applies_to(applies_to) if applies_to is not None
                       else _norm_applies_to(ex.get("applies_to") or {})),
        "review_on": (_norm_review_on(review_on) if review_on is not None
                      else _norm_review_on(ex.get("review_on") or "")),
        "supersedes": (str(supersedes).strip() if supersedes is not None
                       else str(ex.get("supersedes") or "")),
        "version": (int(ex.get("version") or 0) + 1) if ex else 1,
    }


def rule_matches(rec: dict[str, Any], *, tool: Any = "", post: Any = "",
                 project: Any = "", agent: Any = "") -> bool:
    """纯函数：规则记录的 applies_to 是否匹配当前上下文。

    口径（2026-12-23 字段完善卡 t-20261223-8e870a）：
    - applies_to 为空/未配置 → 全局规则，匹配任何上下文；
    - applies_to 里每个非空列表字段（tools/posts/agents/projects）都必须命中；
      上下文字段为空（调用方不知道自己在哪）→ 该限制视为未命中；
    - 上下文与 applies_to 都支持单值或列表（tool/post/project/agent 可传 list）。
    """
    applies = rec.get("applies_to") if isinstance(rec, dict) else None
    if isinstance(applies, str):
        try:
            applies = json.loads(applies) if applies.strip() else {}
        except ValueError:
            applies = {}
    if not isinstance(applies, dict) or not applies:
        return True

    def _vals(v: Any) -> list[str]:
        if v is None:
            return []
        items = v if isinstance(v, (list, tuple, set)) else [v]
        return [str(x).strip() for x in items if str(x).strip()]

    ctx = {"tools": _vals(tool), "posts": _vals(post),
           "projects": _vals(project), "agents": _vals(agent)}
    for key in _APPLY_KEYS:
        need = _vals(applies.get(key))
        if not need:
            continue
        want = {x.lower() for x in need}
        have = {x.lower() for x in ctx[key]}
        if not (want & have):
            return False
    return True


def _rule_diff(before: dict[str, Any] | None, after: dict[str, Any]) -> dict[str, Any]:
    """规则变更 diff（进 mem.rule_history）；只留关键字段，摘要截断防膨胀。"""
    keys = ("kind", "title", "summary", "priority", "pinned", "mandatory",
            "project", "topics", "approved", "source", "anchor", "scope",
            "applies_to", "review_on", "supersedes")

    def _clip(v: Any) -> Any:
        if isinstance(v, str):
            return v[:300]
        return v

    if not before:
        return {"created": True,
                "after": {k: _clip(after.get(k)) for k in
                          ("kind", "title", "priority", "scope", "applies_to")}}
    changed = [k for k in keys if before.get(k) != after.get(k)]
    return {"changed": changed,
            "before": {k: _clip(before.get(k)) for k in changed},
            "after": {k: _clip(after.get(k)) for k in changed}}


# ---------------------------------------------------------------------------
# PG 后端（mem.rule 唯一真源）
# ---------------------------------------------------------------------------

_PG_CACHE: dict[str, Any] = {"at": 0.0, "rows": None, "voided": None}
_PG_LOCK = threading.RLock()


def _ttl_seconds() -> float:
    raw = os.environ.get("MEM_RULES_TTL")
    if raw in (None, ""):
        return 0.0          # 默认不缓存：写后其它副本立即可见（表很小）
    try:
        return max(0.0, float(raw))
    except ValueError:
        return 0.0


def _row_to_rec(row: Any) -> dict[str, Any]:
    topics = row[9]
    if isinstance(topics, str):
        try:
            topics = json.loads(topics)
        except ValueError:
            topics = []
    applies = row[20]
    if isinstance(applies, str):
        try:
            applies = json.loads(applies) if applies.strip() else {}
        except ValueError:
            applies = {}
    if not isinstance(applies, dict):
        applies = {}
    created = _iso(row[17])
    updated = _iso(row[18])
    return {
        "path": row[0] or "",
        "uid": row[1] or "",
        "kind": row[2] or "rule",
        "title": row[3] or "",
        "summary": row[4] or "",
        "priority": int(row[5] or 50),
        "pinned": bool(row[6]),
        "mandatory": bool(row[7]),
        "project": row[8] or "",
        "topics": topics if isinstance(topics, list) else [],
        "approved": bool(row[10]),
        "source": row[11] or "",
        "anchor": row[12] or "",
        "by": row[13] or "",
        "agent_id": row[14] or "",
        "deleted": bool(row[15]),
        "superseded_by": row[16] or "",
        "created_at": created,
        "updated_at": updated,
        "ts": updated or created,
        "scope": row[19] or "global",
        "applies_to": applies,
        "review_on": _iso(row[21]),
        "version": int(row[22] or 1),
        "supersedes": row[23] or "",
    }


@contextlib.contextmanager
def _pg_conn():
    """惰性连 PG：优先复用 service 的连接池（避免 gate 高频建连），否则短连接。"""
    from .config import MEM_DSN

    svc = sys.modules.get("app.service") or sys.modules.get("service")
    conn_ctx = getattr(svc, "_conn", None) if svc is not None else None
    if conn_ctx is not None:
        with conn_ctx(MEM_DSN) as c:
            yield c
        return
    import psycopg

    with psycopg.connect(MEM_DSN, connect_timeout=3) as c:
        yield c


def _invalidate() -> None:
    with _PG_LOCK:
        _PG_CACHE.update(at=0.0, rows=None, voided=None)


def _pg_load() -> tuple[list[dict[str, Any]], set[str]]:
    """一次连接拉全表（191 行）+ 当前软作废集合（mem.supersede）。"""
    with _pg_conn() as c:
        with c.cursor() as cur:
            cur.execute(_SELECT_SQL)
            rows = [_row_to_rec(r) for r in cur.fetchall()]
            voided: set[str] = set()
            try:
                cur.execute("select superseded_id from mem.supersede")
                voided = {str(r[0]) for r in cur.fetchall() if r and r[0]}
            except Exception:
                try:
                    c.rollback()
                except Exception:
                    pass
    return rows, voided


def _pg_snapshot(force: bool = False) -> tuple[list[dict[str, Any]], set[str]]:
    ttl = _ttl_seconds()
    if not force and ttl > 0:
        with _PG_LOCK:
            if (_PG_CACHE["rows"] is not None
                    and (time.monotonic() - float(_PG_CACHE["at"])) < ttl):
                return [dict(r) for r in _PG_CACHE["rows"]], set(_PG_CACHE["voided"] or set())
    rows, voided = _pg_load()
    with _PG_LOCK:
        _PG_CACHE.update(at=time.monotonic(), rows=rows, voided=voided)
    return [dict(r) for r in rows], set(voided)


def _pg_get(path: str) -> dict[str, Any] | None:
    with _pg_conn() as c:
        with c.cursor() as cur:
            cur.execute(f"{_SELECT_SQL} where path=%s and not deleted", (path,))
            row = cur.fetchone()
    return _row_to_rec(row) if row else None


_PG_UPSERT_SQL = f"""
insert into mem.rule as r
  (path, user_id, kind, title, summary, priority, pinned, mandatory, project,
   topics, approved, source, anchor, "by", agent_id, deleted, superseded_by,
   scope, applies_to, review_on, version, supersedes, updated_at)
values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s,%s,false,'',
        %s,%s::jsonb,%s::date,1,%s,now())
on conflict (path) do update set
  user_id=excluded.user_id, kind=excluded.kind, title=excluded.title,
  summary=excluded.summary, priority=excluded.priority, pinned=excluded.pinned,
  mandatory=excluded.mandatory, project=excluded.project, topics=excluded.topics,
  approved=excluded.approved, source=excluded.source, anchor=excluded.anchor,
  "by"=excluded."by", agent_id=excluded.agent_id, deleted=false, superseded_by='',
  scope=excluded.scope, applies_to=excluded.applies_to, review_on=excluded.review_on,
  version=r.version+1, supersedes=excluded.supersedes, updated_at=now()
returning {_COL_SQL}
"""


def _pg_upsert_rec(rec: dict[str, Any]) -> dict[str, Any]:
    params = (
        rec["path"], rec["uid"], rec["kind"], rec["title"], rec["summary"],
        rec["priority"], bool(rec["pinned"]), bool(rec["mandatory"]),
        rec["project"], json.dumps(rec.get("topics") or [], ensure_ascii=False),
        bool(rec["approved"]), rec["source"], rec["anchor"], rec["by"],
        rec.get("agent_id") or "", rec.get("scope") or "global",
        json.dumps(rec.get("applies_to") or {}, ensure_ascii=False),
        rec.get("review_on") or None, rec.get("supersedes") or "",
    )
    with _pg_conn() as c:
        with c.cursor() as cur:
            cur.execute(_PG_UPSERT_SQL, params)
            row = cur.fetchone()
        c.commit()
    return _row_to_rec(row)


def _pg_soft_delete(path: str, by: str = "review") -> bool:
    with _pg_conn() as c:
        with c.cursor() as cur:
            cur.execute(
                'update mem.rule set deleted=true, version=version+1, '
                '"by"=%s, updated_at=now() where path=%s and not deleted '
                "returning path", (by, path))
            row = cur.fetchone()
        c.commit()
    _invalidate()
    return bool(row)


def _pg_history_write(path: str, actor: str, action: str,
                      diff: dict[str, Any]) -> None:
    """写 mem.rule_history；表缺失/写失败绝不影响主写。"""
    try:
        with _pg_conn() as c:
            with c.cursor() as cur:
                cur.execute(
                    'insert into mem.rule_history (path, "by", action, diff) '
                    "values (%s,%s,%s,%s::jsonb)",
                    (path, actor or "", action or "update",
                     json.dumps(diff or {}, ensure_ascii=False, default=str)),
                )
            c.commit()
    except Exception:
        pass


def _pg_set_rule(path: str, **kw: Any) -> dict[str, Any]:
    existing = _pg_get(path)
    rec = _merge_rule(existing, path=path, **kw)
    stored = _pg_upsert_rec(rec)
    _invalidate()
    _pg_history_write(path, rec.get("by") or "ai",
                      "update" if existing else "set",
                      _rule_diff(existing, stored))
    return stored


def _pg_approve(old_path: str, new_path: str) -> dict[str, Any] | None:
    rec = _pg_get(old_path)
    if not rec:
        return None
    moved = set_rule(
        new_path, uid=rec.get("uid") or "", kind=rec.get("kind") or "rule",
        title=rec.get("title") or "", summary=rec.get("summary") or "",
        priority=rec.get("priority") or 100, pinned=rec.get("pinned", True),
        mandatory=rec.get("mandatory"),
        project=rec.get("project") or "", topics=rec.get("topics") or [],
        approved=True, source=rec.get("source") or "", anchor=rec.get("anchor") or "",
        scope=rec.get("scope") or "global", applies_to=rec.get("applies_to") or {},
        review_on=rec.get("review_on") or "", supersedes=rec.get("supersedes") or "",
        agent_id=rec.get("agent_id") or "", by="review",
    )
    _pg_soft_delete(old_path, by="review")
    _pg_history_write(old_path, "review", "approve", {"moved_to": new_path})
    return moved


def _pg_remove(path: str) -> None:
    existed = _pg_soft_delete(path, by="review")
    if existed:
        _pg_history_write(path, "review", "remove", {"deleted": True})


def _pg_active(uid: str = "", include_voided: bool = False,
               limit: int = MAX_RULES, agent_id: str = "",
               chain: Any = None, *, tool: Any = "", post: Any = "",
               project: Any = "", filter_context: bool = False) -> list[dict[str, Any]]:
    rows, voided = _pg_snapshot()
    if include_voided:
        voided = set()
    use_filter = bool(filter_context or tool or post or project or agent_id)
    aid = (agent_id or "").strip()
    chain_ids: list[str] = []
    if aid:
        chain_ids = [aid] + [str(c).strip() for c in (chain or []) if str(c).strip() and str(c).strip() != aid]
    out: list[dict[str, Any]] = []
    for rec in rows:
        if rec.get("deleted") or not rec.get("approved"):
            continue
        if uid and rec.get("uid") != uid:
            continue
        if rec.get("path") in voided:
            continue
        ra = str(rec.get("agent_id") or "")
        if aid:
            if ra and ra not in chain_ids:
                continue
        elif ra:
            continue
        if use_filter and not rule_matches(rec, tool=tool, post=post,
                                           project=project, agent=agent_id):
            continue
        out.append(rec)
    out.sort(key=lambda r: (bool(r.get("mandatory")), bool(r.get("pinned")),
                            int(r.get("priority") or 0),
                            str(r.get("ts") or "")), reverse=True)
    return out[: max(0, int(limit))]


def _pg_fold(include_deleted: bool = False) -> dict[str, dict[str, Any]]:
    rows, _ = _pg_snapshot()
    return {r["path"]: r for r in rows
            if (include_deleted or not r.get("deleted")) and r.get("path")}


# ---------------------------------------------------------------------------
# JSONL 回退后端（MEM_RULES_BACKEND=jsonl；旧实现保留作回滚）
# ---------------------------------------------------------------------------

def _jsonl_append(rec: dict[str, Any]) -> None:
    from . import jsonl as _jsonl
    try:
        _PATH.parent.mkdir(parents=True, exist_ok=True)
        with _LOCK:
            with _PATH.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")
            _jsonl.invalidate_jsonl_cache(_PATH)   # P0-C L3：写端主动失效
            _REQ.pop("fold", None)                 # 写端同时丢掉请求内折叠缓存
    except Exception:
        pass  # 权重层写失败不能拖垮 remember/gate


# 2026-12-07（老大定 B）：同一请求内只读一次 rules.jsonl。
_REQ: dict[str, Any] = {}


def _jsonl_fold(include_deleted: bool = False) -> dict[str, dict[str, Any]]:
    if not include_deleted:
        cached = _REQ.get("fold")
        if cached is not None:
            return cached
    if not _PATH.exists():
        return {}
    from . import jsonl as _jsonl
    state: dict[str, dict[str, Any]] = {}
    try:
        records = _jsonl.cached_records(_PATH)
    except Exception:
        return {}
    for rec in records:
        path = str(rec.get("path") or "")
        if not path:
            continue
        if rec.get("deleted"):
            if include_deleted:
                state[path] = rec
            else:
                state.pop(path, None)
            continue
        state[path] = rec
    if not include_deleted:
        _REQ["fold"] = state
    return state


def _jsonl_set_rule(path: str, **kw: Any) -> dict[str, Any]:
    existing = _jsonl_fold().get(path) or {}
    rec = _merge_rule(existing, path=path, **kw)
    rec["ts"] = _now()
    _jsonl_append(rec)
    return rec


def _jsonl_approve(old_path: str, new_path: str) -> dict[str, Any] | None:
    rec = _jsonl_fold().get(old_path)
    if not rec:
        return None
    moved = set_rule(
        new_path, uid=rec.get("uid") or "", kind=rec.get("kind") or "rule",
        title=rec.get("title") or "", summary=rec.get("summary") or "",
        priority=rec.get("priority") or 100, pinned=rec.get("pinned", True),
        mandatory=rec.get("mandatory"),
        project=rec.get("project") or "", topics=rec.get("topics") or [],
        approved=True, source=rec.get("source") or "", anchor=rec.get("anchor") or "",
        scope=rec.get("scope") or "global", applies_to=rec.get("applies_to") or {},
        review_on=rec.get("review_on") or "", supersedes=rec.get("supersedes") or "",
        agent_id=rec.get("agent_id") or "", by="review",
    )
    _jsonl_append({"ts": _now(), "path": old_path, "deleted": True, "by": "review"})
    return moved


def _jsonl_remove(path: str) -> None:
    _jsonl_append({"ts": _now(), "path": path, "deleted": True, "by": "review"})


def _jsonl_voided_ids() -> set[str]:
    try:
        from . import supersede as _supersede
        return set(_supersede.superseded_ids())
    except Exception:
        return set()


def _jsonl_active(uid: str = "", include_voided: bool = False,
                  limit: int = MAX_RULES, agent_id: str = "",
                  chain: Any = None, *, tool: Any = "", post: Any = "",
                  project: Any = "", filter_context: bool = False) -> list[dict[str, Any]]:
    voided = set() if include_voided else _jsonl_voided_ids()
    use_filter = bool(filter_context or tool or post or project or agent_id)
    aid = (agent_id or "").strip()
    chain_ids: list[str] = []
    if aid:
        chain_ids = [aid] + [str(c).strip() for c in (chain or []) if str(c).strip() and str(c).strip() != aid]
    rows = []
    for rec in _jsonl_fold().values():
        if not rec.get("approved"):
            continue
        if uid and rec.get("uid") != uid:
            continue
        if rec.get("path") in voided:
            continue
        ra = str(rec.get("agent_id") or "")
        if aid:
            if ra and ra not in chain_ids:
                continue
        elif ra:
            continue
        if use_filter and not rule_matches(rec, tool=tool, post=post,
                                           project=project, agent=agent_id):
            continue
        rows.append(rec)
    rows.sort(key=lambda r: (bool(r.get("mandatory")), bool(r.get("pinned")),
                             int(r.get("priority") or 0),
                             str(r.get("ts") or "")), reverse=True)
    return rows[: max(0, int(limit))]


# ---------------------------------------------------------------------------
# 公开 API（与旧 JSONL 版本兼容）
# ---------------------------------------------------------------------------

def begin_request() -> None:
    """gate 入口调用：丢掉上一请求的折叠结果（JSONL 请求内缓存）。"""
    _REQ.clear()


def invalidate_cache() -> None:
    """显式清 PG 快照缓存（写端在别的进程时，调用方可用）。"""
    _invalidate()


def set_rule(path: str, *, uid: str, kind: str = "rule", title: str = "",
             summary: str = "", priority: Any = 50, pinned: Any = False,
             project: str = "", topics: Any = None, approved: bool = False,
             source: str = "", anchor: str = "", by: str = "ai",
             mandatory: Any = None, scope: Any = None, applies_to: Any = None,
             review_on: Any = None, supersedes: Any = None,
             agent_id: Any = None) -> dict[str, Any]:
    """写入/覆盖一条规则或提权记录（PG：upsert mem.rule，同 path version+1）。

    mandatory（2026-11-26）：强制规则独立占席，不占 _GATE_RULE_MAX 名额。
    scope/applies_to/review_on/supersedes（2026-12-23）：见 docs/superclean/07-rule-fields.md。
    """
    kw = dict(uid=uid, kind=kind, title=title, summary=summary, priority=priority,
              pinned=pinned, project=project, topics=topics, approved=approved,
              source=source, anchor=anchor, by=by, mandatory=mandatory,
              scope=scope, applies_to=applies_to, review_on=review_on,
              supersedes=supersedes, agent_id=agent_id)
    if _backend() == "jsonl":
        return _jsonl_set_rule(path, **kw)
    return _pg_set_rule(path, **kw)


def get(path: str) -> dict[str, Any] | None:
    if _backend() == "jsonl":
        return _jsonl_fold().get(path)
    return _pg_get(path)


def approve(old_path: str, new_path: str) -> dict[str, Any] | None:
    """review pass：pending 路径换成正式路径，规则层跟着搬家。"""
    if _backend() == "jsonl":
        return _jsonl_approve(old_path, new_path)
    return _pg_approve(old_path, new_path)


def remove(path: str) -> None:
    if _backend() == "jsonl":
        _jsonl_remove(path)
        return
    _pg_remove(path)


def update(path: str, **fields: Any) -> dict[str, Any] | None:
    rec = get(path)
    if not rec:
        return None
    allowed_keys = {"priority", "pinned", "project", "topics", "approved",
                    "title", "summary", "source", "anchor", "mandatory",
                    "scope", "applies_to", "review_on", "supersedes", "kind"}
    allowed = {k: v for k, v in fields.items() if k in allowed_keys}
    return set_rule(
        path, uid=rec.get("uid") or "",
        kind=allowed.get("kind", rec.get("kind") or "rule"),
        title=allowed.get("title", rec.get("title") or ""),
        summary=allowed.get("summary", rec.get("summary") or ""),
        priority=allowed.get("priority", rec.get("priority")),
        pinned=allowed.get("pinned", rec.get("pinned")),
        mandatory=allowed.get("mandatory", rec.get("mandatory")),
        project=allowed.get("project", rec.get("project") or ""),
        topics=allowed.get("topics", rec.get("topics") or []),
        approved=allowed.get("approved", rec.get("approved")),
        source=allowed.get("source", rec.get("source") or ""),
        anchor=allowed.get("anchor", rec.get("anchor") or ""),
        scope=allowed.get("scope", rec.get("scope") or "global"),
        applies_to=allowed.get("applies_to", rec.get("applies_to") or {}),
        review_on=allowed.get("review_on", rec.get("review_on") or ""),
        supersedes=allowed.get("supersedes", rec.get("supersedes") or ""),
        agent_id=rec.get("agent_id") or "",
        by="ai")


def voided_ids() -> set[str]:
    """当前被软作废（supersede 登记且未被 recover）的 doc path 集合。"""
    if _backend() == "jsonl":
        return _jsonl_voided_ids()
    try:
        _, voided = _pg_snapshot()
        return set(voided)
    except Exception:
        return set()


def active(uid: str = "", include_voided: bool = False,
           limit: int = MAX_RULES, agent_id: str = "",
           chain: Any = None, *, tool: Any = "", post: Any = "",
           project: Any = "", filter_context: bool = False) -> list[dict[str, Any]]:
    """已批准、未删除、未被软作废的规则/提权记录；按 mandatory > pinned > priority > 更新时间。

    filter_context=True 或传入 tool/post/project/agent_id 时按 applies_to 过滤
    （未传上下文时只命中 applies_to 为空的全局规则）。
    include_voided=True 只在 search(include_history=true) 里用。
    """
    if _backend() == "jsonl":
        return _jsonl_active(uid, include_voided, limit, agent_id,
                             chain, tool=tool, post=post, project=project,
                             filter_context=filter_context)
    return _pg_active(uid, include_voided, limit, agent_id,
                      chain, tool=tool, post=post, project=project,
                      filter_context=filter_context)


def _fold(include_deleted: bool = False) -> dict[str, dict[str, Any]]:
    """当前规则状态字典（path -> record）；默认不含已删除（与旧 _fold 语义一致）。"""
    if _backend() == "jsonl":
        return _jsonl_fold(include_deleted=include_deleted)
    return _pg_fold(include_deleted=include_deleted)


def stats(uid: str = "") -> dict[str, Any]:
    rows = active(uid)
    return {
        "total": len(rows),
        "pinned": sum(1 for r in rows if r.get("pinned")),
        "rules": sum(1 for r in rows if r.get("kind") == "rule"),
        "path": ("mem.rule" if _backend() != "jsonl" else str(_PATH)),
        "backend": _backend(),
    }
