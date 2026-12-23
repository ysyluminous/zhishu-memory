"""Windows 本地一体化同步：三工具（opencode / workbuddy / catpaw）上行 + 规则自动下行 + 审计日志。

为什么要有这个脚本（2026-12-23 卡 D1/U1/U2/U3/L1）：
- 生产 k3s 容器访问不到 Windows 本机 home（opencode.db / .workbuddy / .meituan-catpaw），
  所以「上行采集 + 下行写本地文件」只能由 Windows 本地跑；服务端只提供只读接口
  GET /console/api/sync_log 展示日志。
- 可被 Windows 计划任务每 10 分钟跑一次；幂等可续跑：
  * 上行：opencode 按 mem.sync_state(name='opencode') 毫秒游标增量；workbuddy 按本地
    state JSON 里的字节 offset 增量；catpaw 复用 tools/sync_sessions 的
    scan_catpaw + sync_state(name='catpaw')；记忆 MD 按内容 sha256 比对 mem.doc.hash。
  * 下行：从 mem.rule 取 active 规则（按 applies_to 匹配工具）生成摘要块，
    只替换 `<!-- zhishu-memory:begin vN --> ... <!-- zhishu-memory:end -->` 块，
    块外字节不变；写前备份到 data/compat/backups；内容没变不写。

用法：
    python tools/local_sync.py --only up --dry-run
    python tools/local_sync.py --only all
    python tools/local_sync.py --only down --dry-run
    python tools/local_sync.py --only up --limit 20        # 调试：每个来源最多 N 条
    python tools/local_sync.py --dsn "postgresql://..."     # 或 env MEM_DSN / 默认读 .secrets

日志：每次 up/down/dry-run 都写 mem.sync_log；写日志失败只 stderr 提醒，不中断主流程。
安全：DSN 不打印、不进日志；error 字段做脱敏截断（≤300 字）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

import psycopg

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))

from app.session_sources import CATPAW_BAND, catpaw_db, message_id, scan_catpaw  # noqa: E402
from tools.sync_sessions import (  # noqa: E402
    INSERT_MESSAGE, UPSERT_CONV, get_cursor, save_cursor,
)

# ── omni_id 号段（与 app/session_sources.py 既有号段不冲突）──────────────────
OPENCODE_BAND = 84_000_000_000_000_000
WORKBUDDY_BAND = 85_000_000_000_000_000

WB_MAX_TEXT = 8000          # 同 dsh-plugin/lib/collect/util.js MAX_TEXT_CHARS
WB_MAX_FILE_BYTES = 64 * 1024 * 1024
DOC_MAX_CHARS = 200_000     # 同 markdown.js MAX_DOC_CHARS
OPENCODE_TEXT_MAX = 200_000

DIGEST_MAX_CHARS = 1500
DIGEST_LIMIT = 30
DIGEST_SUMMARY_CHARS = 80
DIGEST_TITLE_CHARS = 80

# 与 app/compat.py DEFAULT_PROMPT 保持一致（服务端 data/compat/prompt.json 存在时优先读它）
DEFAULT_PROMPT = """## 记忆服务使用顺序（强制，先依据后动作）

你有 zhishu-memory MCP。**每个任务的第一步**先调 `gate(query=用户原话)`，再动手：

1. **规则/红线**：先读返回的 rules；与任务冲突时以 rule/redline 和最新 decision 为准。
2. **事项**：看 `context` 里的「事项导航 / 事项路径」，确认这活属于哪一支、做到哪。
3. **文档**：读该事项下的口径/方案；文档不全就先深挖或补文档，不许凭记忆直接开工。
4. **做完写回**：`remember(kind=decision|rule, 正文带出处) + 更新事项状态 + 复盘`。

未调 gate 不许动手；会话原文只在显式 `conv_search` 时读，不再自动注入。"""

BEGIN = "<!-- zhishu-memory:begin v{version} -->"
END = "<!-- zhishu-memory:end -->"
_BLOCK_RE = re.compile(
    r"<!--\s*zhishu-memory:begin\s+v(\d+)\s*-->[\s\S]*?<!--\s*zhishu-memory:end\s*-->")

_DSN_RE = re.compile(r"postgres(?:ql)?://\S+", re.I)
_APPLY_KEYS = ("tools", "posts", "agents", "projects")


# ── 基础小工具 ───────────────────────────────────────────────────────────────
def _home() -> Path:
    return Path(os.path.expanduser("~"))


def _now_iso() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")


def _sha(text: str) -> str:
    return hashlib.sha256((text or "").encode("utf-8", "ignore")).hexdigest()


def _dt_from_ms(ms: Any) -> datetime | None:
    try:
        value = int(ms or 0)
    except (TypeError, ValueError):
        return None
    if value <= 0:
        return None
    return datetime.fromtimestamp(value / 1000, tz=timezone.utc)


def _clip_chars(text: str, limit: int) -> str:
    """同 JS clip()：trim 后按码点截断。"""
    text = (text or "").strip()
    return text[:limit] if limit and len(text) > limit else text


def _short_err(exc: BaseException) -> str:
    msg = _DSN_RE.sub("postgresql://***", str(exc))
    return f"{type(exc).__name__}: {msg}"[:300]


def load_dsn(arg: str = "") -> str:
    if arg and arg.strip():
        return arg.strip()
    env = (os.getenv("MEM_DSN") or "").strip()
    if env:
        return env
    cands: list[Path] = []
    if os.getenv("MEM_DSN_FILE"):
        cands.append(Path(os.getenv("MEM_DSN_FILE") or ""))
    cands += [
        Path("D:/code/dsh-zhishu-memory/.secrets/mem-pg-k3s.dsn"),
        REPO.parent / ".secrets" / "mem-pg-k3s.dsn",
        REPO / ".secrets" / "mem-pg-k3s.dsn",
        _home() / ".dsh" / "zhishu-memory" / "mem-pg-k3s.dsn",
    ]
    for p in cands:
        try:
            if p.is_file():
                raw = p.read_text(encoding="utf-8-sig").strip()
                if raw:
                    return raw
        except OSError:
            continue
    raise SystemExit("找不到 mem PG DSN：用 --dsn / MEM_DSN / MEM_DSN_FILE，或放 .secrets/mem-pg-k3s.dsn")


def _data_dir() -> Path:
    raw = os.getenv("LOCAL_SYNC_DATA_DIR")
    if raw:
        return Path(raw)
    main = Path("D:/code/dsh-zhishu-memory/data")
    return main if main.is_dir() else (REPO / "data")


def _state_path() -> Path:
    raw = os.getenv("LOCAL_SYNC_STATE")
    return Path(raw) if raw else (_data_dir() / "local-sync-state.json")


def _backup_dir() -> Path:
    return _data_dir() / "compat" / "backups"


def _load_state() -> dict[str, Any]:
    path = _state_path()
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _save_state(state: dict[str, Any]) -> None:
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# ── 日志（mem.sync_log）──────────────────────────────────────────────────────
class Logger:
    def __init__(self, conn, run_id: str, dry_run: bool) -> None:
        self.conn = conn
        self.run_id = run_id
        self.dry_run = dry_run
        self.records: list[dict[str, Any]] = []

    def log(self, direction: str, tool: str, action: str, *, target: str = "",
            count: int = 0, bytes_: int = 0, ok: bool = True, hash_: str = "",
            error: str = "", meta: dict[str, Any] | None = None) -> None:
        m = dict(meta or {})
        m["dry_run"] = bool(self.dry_run)
        rec = {"direction": direction, "tool": tool, "action": action,
               "target": target, "count": int(count), "bytes": int(bytes_),
               "ok": bool(ok), "hash": hash_ or "", "error": (error or "")[:300],
               "meta": m}
        self.records.append(rec)
        try:
            with self.conn.cursor() as cur:
                cur.execute(
                    """insert into mem.sync_log
                         (direction, tool, action, target, count, bytes, ok, hash, run_id, error, meta)
                       values (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb)""",
                    (direction, tool, action, target, int(count), int(bytes_),
                     bool(ok), hash_ or "", self.run_id, (error or "")[:300],
                     json.dumps(m, ensure_ascii=False, default=str)),
                )
            self.conn.commit()
        except Exception as exc:  # 日志失败不中断主流程
            try:
                self.conn.rollback()
            except Exception:
                pass
            print(f"[sync_log] 写日志失败（不中断主流程）：{type(exc).__name__}", file=sys.stderr)


# ── 会话写库（复用 tools/sync_sessions 的 UPSERT_CONV / INSERT_MESSAGE）──────
_INSERT_MSG_RET = INSERT_MESSAGE.rstrip() + " returning omni_id"
_SELECT_HASHES = ("select omni_id, content_hash, kind from mem.conv_message "
                  "where conversation_id=%s")


def write_convs(conn, convs: list[dict[str, Any]], band: int, user_id: str, *,
                dry_run: bool = False, skip_same_hash: bool = False) -> dict[str, int]:
    """写 mem.conv + mem.conv_message，返回真实入库计数。

    - omni_id 由 message_id(band, source, conv_id, seq, role) 确定性生成，
      on conflict (omni_id) do nothing → 同一条消息永远只入库一次。
    - skip_same_hash=True：同会话已存在相同 content_hash（历史残留/旧导入）则跳过，
      避免同一段文本换 seq 重复入库（opencode/workbuddy 用）。
    - dry_run=True：只读查询估算将入库数，不写任何表。
    """
    conv_n = msg_attempted = msg_inserted = skipped = text_bytes = 0
    new_convs = 0
    if not convs:
        return {"convs": 0, "new_convs": 0, "messages_attempted": 0,
                "messages_inserted": 0, "skipped": 0, "text_bytes": 0}
    with conn.cursor() as cur:
        ids = [c["id"] for c in convs]
        cur.execute("select id from mem.conv where id = any(%s)", (ids,))
        existing_convs = {r[0] for r in cur.fetchall()}
        new_convs = sum(1 for i in ids if i not in existing_convs)
        for conv in convs:
            rows = conv.get("messages") or []
            msg_attempted += len(rows)
            if not dry_run:
                cur.execute(UPSERT_CONV, (
                    conv["id"], conv["source"], conv["external_id"], conv["title"],
                    conv.get("project") or "", conv.get("cwd") or "", conv.get("model") or "",
                    conv.get("created_at"), conv.get("updated_at"),
                    int(conv.get("message_count") or 0), conv.get("snippet") or "",
                    conv.get("hash") or "", user_id,
                    json.dumps(conv.get("meta") or {}, ensure_ascii=False, default=str),
                ))
                conv_n += 1
            existing_ids: set[int] = set()
            legacy_hashes: set[str] = set()
            if rows:
                cur.execute(_SELECT_HASHES, (conv["id"],))
                for oid, h, kind in cur.fetchall():
                    existing_ids.add(int(oid))
                    # 只对「历史残留/旧导入」行（kind 非 text，如 event/空）做同文本去重，
                    # 不误伤本采集器（kind=text）里用户/助手确实重复说过的相同短句。
                    if skip_same_hash and (kind or "") != "text":
                        legacy_hashes.add((h or "")[:32])
            payloads: list[tuple] = []
            batch_bytes = 0
            for row in rows:
                omni = message_id(band, conv["source"], conv["id"],
                                  int(row["seq"]), row["role"])
                if omni in existing_ids:
                    skipped += 1
                    continue
                ch = (row.get("content_hash") or "")[:32]
                if skip_same_hash and ch and ch in legacy_hashes:
                    skipped += 1
                    continue
                payloads.append((
                    omni, conv["id"], int(row["seq"]), row["role"],
                    row.get("kind") or "text", row.get("created_at"),
                    row.get("text") or "", ch,
                    json.dumps(row.get("meta") or {}, ensure_ascii=False, default=str),
                ))
                batch_bytes += len((row.get("text") or "").encode("utf-8"))
                existing_ids.add(omni)
            if payloads:
                msg_inserted += len(payloads)
                text_bytes += batch_bytes
                if not dry_run:
                    # executemany 一次往返发整会话消息（逐条 execute 在远程 PG 上 17ms/条会拖到十几分钟）；
                    # 每个会话提交一次，事务短、断了也不会把已写会话回滚。
                    cur.executemany(INSERT_MESSAGE, payloads)
                    conn.commit()
            if not dry_run and conv_n % 100 == 0:
                print(f"[write] convs={conv_n}/{len(convs)} msgs={msg_inserted}", flush=True)
    if not dry_run:
        conn.commit()
    return {"convs": conv_n, "new_convs": new_convs,
            "messages_attempted": msg_attempted, "messages_inserted": msg_inserted,
            "skipped": skipped, "text_bytes": text_bytes}


# ── UP 1：opencode（~/.local/share/opencode/opencode.db，只读 sqlite）────────
def _opencode_db() -> Path:
    raw = os.getenv("OPENCODE_DB")
    return Path(raw) if raw else (_home() / ".local" / "share" / "opencode" / "opencode.db")


def _opencode_model(raw: Any) -> str:
    if not raw:
        return ""
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
        if isinstance(data, dict):
            return str(data.get("id") or data.get("modelID") or "")
    except Exception:
        pass
    return str(raw)[:80]


def _opencode_v2_text(src: sqlite3.Connection, mid: str, role: str, data_raw: Any) -> str:
    """opencode v2：user 取 data.text；assistant 先取 session_part.type='text'，
    没有则回退 data.content 里的 text 块（两阶段版本实测互斥）。"""
    try:
        data = json.loads(data_raw or "{}")
    except Exception:
        data = {}
    if not isinstance(data, dict):
        return ""
    if role == "user":
        return _clip_chars(str(data.get("text") or ""), OPENCODE_TEXT_MAX)
    parts: list[str] = []
    for (ptext,) in src.execute(
            """select json_extract(data, '$.text') from session_part
                where message_id = ? and type = 'text'
                order by ordinal, time_created""", (mid,)):
        if isinstance(ptext, str) and ptext.strip():
            parts.append(ptext)
    if parts:
        return _clip_chars("\n".join(parts), OPENCODE_TEXT_MAX)
    content = data.get("content")
    if isinstance(content, list):
        for block in content:
            if (isinstance(block, dict) and block.get("type") == "text"
                    and isinstance(block.get("text"), str) and block["text"].strip()):
                parts.append(block["text"])
    return _clip_chars("\n".join(parts), OPENCODE_TEXT_MAX)


def _opencode_conv(sid: str, stitle: Any, directory: Any, agent: Any, model_raw: Any,
                   t_created: Any, t_updated: Any, parent_id: Any,
                   messages: list[dict[str, Any]], schema: str) -> dict[str, Any]:
    first_user = next((m["text"] for m in messages if m["role"] == "user"), "")
    raw_title = (stitle or "").strip()
    if not raw_title or raw_title.startswith("New session - "):
        title = _clip_chars(first_user or raw_title, 60)
    else:
        title = _clip_chars(raw_title, 60)
    return {
        "source": "opencode",
        "id": sid,
        "external_id": sid,
        "title": title,
        "project": Path(directory).name if directory else "",
        "cwd": directory or "",
        "model": _opencode_model(model_raw),
        "created_at": _dt_from_ms(t_created),
        "updated_at": _dt_from_ms(t_updated),
        "message_count": len(messages),
        "snippet": _clip_chars(first_user or (messages[0]["text"] if messages else ""), 300),
        "hash": _sha("\u241f".join(m["content_hash"] for m in messages)),
        "meta": {"provider": "opencode", "agent": agent or "",
                 "directory": directory or "", "parent_id": parent_id or "",
                 "source_db": "opencode.db", "schema": schema},
        "messages": messages,
    }


def up_opencode(conn, logger: Logger, *, dry_run: bool, limit: int, user: str) -> dict[str, Any]:
    """opencode 两套表都采：旧 session/message/part + 新 session_v2/session_message/session_part。

    实测（2026-12-23）：旧 session 1150 行停在 11-15；新 session_v2 454 行持续到当前，
    与旧表有 103 个 id 重叠。口径：v2 优先（重叠 id 不再走旧表），单游标
    mem.sync_state(name='opencode') = 两者已处理的最大 time_updated（毫秒）。
    """
    db = _opencode_db()
    if not db.is_file():
        logger.log("up", "opencode", "sessions", target=str(db), ok=False,
                   error="opencode.db not found")
        return {"ok": False, "error": "opencode.db not found", "path": str(db)}
    src = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=10)
    try:
        cursor = get_cursor(conn, "opencode")
        threshold = max(0, cursor - 600_000) if cursor else 0
        v2_ids = {r[0] for r in src.execute("select id from session_v2")}
        v1_rows = [r for r in src.execute(
            """select id, title, directory, agent, model, time_created, time_updated,
                      coalesce(parent_id, '')
                 from session where time_updated > ? order by time_updated""",
            (threshold,)) if r[0] not in v2_ids]
        v2_rows = src.execute(
            """select id, title, directory, agent, model, time_created, time_updated,
                      coalesce(parent_id, '')
                 from session_v2 where time_updated > ? order by time_updated""",
            (threshold,)).fetchall()
        candidates = sorted(
            [(int(r[6] or 0), "v1", r) for r in v1_rows]
            + [(int(r[6] or 0), "v2", r) for r in v2_rows],
            key=lambda x: x[0])
        if limit and limit > 0:
            candidates = candidates[:limit]
        convs: list[dict[str, Any]] = []
        new_cursor = cursor
        for t_updated, schema, row in candidates:
            (sid, stitle, directory, agent, model_raw, t_created, _t_upd, parent_id) = row
            new_cursor = max(new_cursor, int(t_updated or 0))
            messages: list[dict[str, Any]] = []
            if schema == "v1":
                rows = src.execute(
                    """select m.id, m.time_created, json_extract(m.data, '$.role'), p.data
                         from message m join part p on p.message_id = m.id
                        where m.session_id = ?
                          and json_extract(p.data, '$.type') = 'text'
                        order by m.time_created, p.time_created, p.id""",
                    (sid,)).fetchall()
                grouped: dict[str, dict[str, Any]] = {}
                order: list[str] = []
                for mid, mtime, role, pdata in rows:
                    if role not in ("user", "assistant"):
                        continue
                    try:
                        pd = json.loads(pdata or "{}")
                    except Exception:
                        continue
                    text = str(pd.get("text") or "")
                    if not text.strip():
                        continue
                    if mid not in grouped:
                        grouped[mid] = {"time": int(mtime or 0), "role": role, "parts": []}
                        order.append(mid)
                    grouped[mid]["parts"].append(text)
                for mid in order:
                    item = grouped[mid]
                    text = _clip_chars("\n".join(item["parts"]), OPENCODE_TEXT_MAX)
                    if not text:
                        continue
                    messages.append({
                        "seq": len(messages),
                        "role": item["role"],
                        "kind": "text",
                        "created_at": _dt_from_ms(item["time"]),
                        "text": text,
                        "content_hash": _sha(text)[:32],
                        "meta": {"message_id": mid, "schema": "v1"},
                    })
            else:
                rows = src.execute(
                    """select id, type, seq, time_created, data from session_message
                        where session_id = ? and type in ('user', 'assistant')
                        order by seq, time_created""",
                    (sid,)).fetchall()
                for mid, typ, native_seq, mtime, data_raw in rows:
                    text = _opencode_v2_text(src, mid, typ, data_raw)
                    if not text:
                        continue
                    messages.append({
                        "seq": len(messages),
                        "role": typ,
                        "kind": "text",
                        "created_at": _dt_from_ms(mtime),
                        "text": text,
                        "content_hash": _sha(text)[:32],
                        "meta": {"message_id": mid, "schema": "v2",
                                 "native_seq": int(native_seq or 0)},
                    })
            convs.append(_opencode_conv(sid, stitle, directory, agent, model_raw,
                                        t_created, t_updated, parent_id, messages, schema))
    finally:
        src.close()

    res = write_convs(conn, convs, OPENCODE_BAND, user, dry_run=dry_run, skip_same_hash=True)
    if not dry_run:
        save_cursor(conn, "opencode", new_cursor)
        conn.commit()
    meta = {"cursor_before": cursor, "cursor_after": new_cursor,
            "sessions_scanned": len(convs),
            "v1_sessions": sum(1 for _, s, _ in candidates if s == "v1"),
            "v2_sessions": sum(1 for _, s, _ in candidates if s == "v2"), **res}
    logger.log("up", "opencode", "sessions", target=str(db),
               count=res["messages_inserted"], bytes_=res["text_bytes"],
               meta=meta)
    print(f"[up][opencode] sessions={len(convs)} (v1={meta['v1_sessions']} "
          f"v2={meta['v2_sessions']}) new_convs={res['new_convs']} "
          f"msgs_inserted={res['messages_inserted']} skipped={res['skipped']} "
          f"cursor={cursor}->{new_cursor} dry_run={dry_run}")
    return {"ok": True, "sessions": len(convs), "cursor_before": cursor,
            "cursor_after": new_cursor, "v1_sessions": meta["v1_sessions"],
            "v2_sessions": meta["v2_sessions"], **res}


# ── UP 2：workbuddy 会话（~/.workbuddy/projects/**/*.jsonl，按字节 offset 增量）
def _workbuddy_root() -> Path:
    raw = os.getenv("WORKBUDDY_HOME")
    return Path(raw) if raw else (_home() / ".workbuddy")


def _wb_ts(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, (int, float)):
        return _dt_from_ms(int(value))
    s = str(value).strip()
    if not s:
        return None
    if s.isdigit():
        return _dt_from_ms(int(s))
    try:
        return datetime.fromisoformat(s.replace("Z", "+00:00"))
    except ValueError:
        return None


def _wb_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    parts: list[str] = []
    for block in content:
        if not isinstance(block, dict):
            continue
        if str(block.get("type") or "") not in ("text", "input_text", "output_text"):
            continue
        text = block.get("text")
        if isinstance(text, str) and text:
            parts.append(text)
    return "\n".join(parts)


def scan_workbuddy_sessions(state: dict[str, Any], *, limit: int = 0
                            ) -> tuple[list[dict[str, Any]], dict[str, Any], dict[str, int]]:
    """只读新追加的完整行，返回 (convs, next_files, stats)；不写库不落盘。"""
    root = _workbuddy_root() / "projects"
    prev_files = dict(((state.get("workbuddy") or {}).get("files") or {}))
    next_files = dict(prev_files)
    stats = {"files": 0, "files_changed": 0, "files_too_large": 0, "messages_read": 0}
    if not root.is_dir():
        return [], next_files, stats
    files = sorted(p for p in root.rglob("*.jsonl") if p.is_file())
    stats["files"] = len(files)
    convs: list[dict[str, Any]] = []
    budget = limit if limit and limit > 0 else 0
    processed = 0
    for path in files:
        key = str(path)
        prev = prev_files.get(key)
        try:
            st = path.stat()
        except OSError:
            continue
        cur_mtime = st.st_mtime * 1000
        if st.st_size > WB_MAX_FILE_BYTES:
            stats["files_too_large"] += 1
            next_files[key] = {**(prev or {}), "tooLarge": True,
                               "size": st.st_size, "mtimeMs": int(cur_mtime)}
            continue
        prev_off = int((prev or {}).get("offset") or 0)
        prev_size = int((prev or {}).get("size") or 0)
        prev_mtime = float((prev or {}).get("mtimeMs") or 0)
        reset = prev is not None and (
            prev_size > st.st_size or prev_off > st.st_size or prev_mtime > cur_mtime)
        if reset:
            prev = None
            prev_off = 0
        if prev is not None and prev_off >= st.st_size:
            # 没有新字节；只刷新 mtime/size（若文件被截成同样大小也不重读）
            if int(prev_mtime) != int(cur_mtime) or prev_size != st.st_size:
                next_files[key] = {**prev, "size": st.st_size, "mtimeMs": int(cur_mtime)}
                stats["files_changed"] += 1
            continue
        try:
            with open(path, "rb") as fh:
                fh.seek(prev_off)
                buf = fh.read(st.st_size - prev_off)
        except OSError:
            continue
        last_nl = buf.rfind(b"\n")
        if last_nl < 0:
            continue  # 只有半行，等写完下一轮再读
        lines = buf[:last_nl + 1].decode("utf-8", errors="replace").split("\n")
        lines.pop()
        meta = ({
            "sessionId": prev.get("sessionId") or path.stem,
            "cwd": prev.get("cwd") or "",
            "title": prev.get("title") or "",
            "createdAt": prev.get("createdAt") or "",
        } if prev else {"sessionId": path.stem, "cwd": "", "title": "", "createdAt": ""})
        sent = int(prev.get("sent") or 0) if prev else 0
        msgs: list[dict[str, Any]] = []
        consumed_bytes = 0
        stop_budget = False
        for line in lines:
            if budget and processed + len(msgs) >= budget:
                stop_budget = True
                break
            line_bytes = len(line.encode("utf-8")) + 1
            consumed_bytes += line_bytes
            if not line.strip():
                continue
            try:
                ev = json.loads(line)
            except Exception:
                continue
            if not isinstance(ev, dict):
                continue
            typ = str(ev.get("type") or "")
            if typ == "session-meta":
                if isinstance(ev.get("sessionId"), str) and ev.get("sessionId"):
                    meta["sessionId"] = ev["sessionId"]
                if isinstance(ev.get("cwd"), str) and ev.get("cwd"):
                    meta["cwd"] = ev["cwd"]
            elif typ == "ai-title":
                if isinstance(ev.get("aiTitle"), str) and ev["aiTitle"].strip():
                    meta["title"] = ev["aiTitle"].strip()
            elif isinstance(ev.get("cwd"), str) and ev.get("cwd") and not meta["cwd"]:
                meta["cwd"] = ev["cwd"]
            if not meta["createdAt"]:
                ts0 = _wb_ts(ev.get("timestamp"))
                if ts0:
                    meta["createdAt"] = ts0.isoformat()
            if typ != "message":
                continue
            role = str(ev.get("role") or "")
            if role not in ("user", "assistant"):
                continue
            text = _clip_chars(_wb_text(ev.get("content")), WB_MAX_TEXT)
            if not text:
                continue
            ts = _wb_ts(ev.get("timestamp")) or _wb_ts(meta.get("createdAt"))
            msgs.append({
                "seq": sent + len(msgs),
                "role": role,
                "kind": "text",
                "created_at": ts,
                "text": text,
                "content_hash": _sha(text)[:32],
                "meta": {},
            })
        new_state = {
            "offset": prev_off + consumed_bytes,
            "size": st.st_size,
            "mtimeMs": int(cur_mtime),
            "sent": sent + len(msgs),
            "sessionId": meta["sessionId"],
            "cwd": meta["cwd"],
            "title": meta["title"],
            "createdAt": meta["createdAt"],
        }
        next_files[key] = new_state
        if new_state != prev:
            stats["files_changed"] += 1
        if msgs:
            processed += len(msgs)
            stats["messages_read"] += len(msgs)
            conv_id = f"{meta['sessionId']}-{_sha(key)[:8]}"   # workbuddy.js conversationIdOf 口径
            created = _wb_ts(meta.get("createdAt")) or msgs[0]["created_at"]
            first_user = next((m["text"] for m in msgs if m["role"] == "user"), "")
            cwd = meta["cwd"]
            convs.append({
                "source": "workbuddy",
                "id": conv_id,
                "external_id": conv_id,
                "title": _clip_chars(meta["title"] or first_user or meta["sessionId"], 60),
                "project": Path(cwd).name if cwd else "",
                "cwd": cwd,
                "model": "",
                "created_at": created,
                "updated_at": msgs[-1]["created_at"] or created,
                "message_count": sent + len(msgs),
                "snippet": _clip_chars(first_user or msgs[0]["text"], 300),
                "hash": _sha("\u241f".join(m["content_hash"] for m in msgs)),
                "meta": {"provider": "workbuddy", "file": key,
                         "session_id": meta["sessionId"]},
                "messages": msgs,
            })
        if stop_budget:
            break
    return convs, next_files, stats


def up_workbuddy_sessions(conn, logger: Logger, state: dict[str, Any], *,
                          dry_run: bool, limit: int, user: str) -> dict[str, Any]:
    convs, next_files, stats = scan_workbuddy_sessions(state, limit=limit)
    res = write_convs(conn, convs, WORKBUDDY_BAND, user, dry_run=dry_run, skip_same_hash=True)
    if not dry_run:
        ns = dict(state)
        wb = dict(ns.get("workbuddy") or {})
        wb["files"] = next_files
        ns["workbuddy"] = wb
        _save_state(ns)
    meta = {**stats, **res}
    logger.log("up", "workbuddy", "sessions",
               target=str(_workbuddy_root() / "projects"),
               count=res["messages_inserted"], bytes_=res["text_bytes"], meta=meta)
    print(f"[up][workbuddy] files={stats['files']} changed={stats['files_changed']} "
          f"new_convs={res['new_convs']} msgs_inserted={res['messages_inserted']} "
          f"skipped={res['skipped']} dry_run={dry_run}")
    return {"ok": True, **stats, **res}


# ── UP 2/3：记忆 MD 文档（workbuddy / catpaw）→ mem.doc（按 sha256 变化才写）──
UPSERT_DOC = """
insert into mem.doc
  (path, kind, title, body, hash, updated_at, user_id, visibility, doc_key,
   version, prev_id, source_path, source_hash)
values (%s,%s,%s,%s,%s,now(),%s,'personal','',1,'',%s,%s)
on conflict (path) do update set
  kind = excluded.kind,
  title = excluded.title,
  body = excluded.body,
  hash = excluded.hash,
  updated_at = now(),
  source_path = excluded.source_path,
  source_hash = excluded.source_hash,
  version = mem.doc.version + 1
"""


def _doc_title(text: str, default: str) -> str:
    for line in text.splitlines():
        s = line.strip()
        if not s:
            continue
        if s.startswith("# "):
            t = s[2:].strip()
            if t:
                return t[:80]
        break
    return default


def _iter_workbuddy_docs() -> Iterable[tuple[Path, str]]:
    root = _workbuddy_root()
    for name in ("MEMORY.md", "SOUL.md", "USER.md"):
        p = root / name
        if p.is_file():
            yield p, f"tool/workbuddy/{name}"
    memdir = root / "memory"
    if memdir.is_dir():
        for p in sorted(memdir.glob("*_memory.md")):
            if not p.is_file() or ".bak" in p.name:
                continue
            yield p, f"tool/workbuddy/memory/{p.name}"


def _catpaw_home() -> Path:
    base = _home() / ".meituan-catpaw"
    if not base.is_dir():
        return base
    dirs = [d for d in sorted(base.iterdir()) if d.is_dir()]
    if not dirs:
        return base
    with_mem = [d for d in dirs if (d / "memory" / "MEMORY.md").is_file()]
    if with_mem:
        dirs = with_mem
    # 多个时取 memory/MEMORY.md 最新的那个（通常只有一个 uid 目录）
    dirs.sort(key=lambda d: (d / "memory" / "MEMORY.md").stat().st_mtime
              if (d / "memory" / "MEMORY.md").is_file() else 0, reverse=True)
    return dirs[0]


def _iter_catpaw_docs() -> Iterable[tuple[Path, str]]:
    base = _catpaw_home()
    if not base.is_dir():
        return
    p = base / "memory" / "MEMORY.md"
    if p.is_file():
        yield p, "tool/catpaw/memory/MEMORY.md"
    dailydir = base / "memory" / "daily"
    if dailydir.is_dir():
        for p in sorted(dailydir.glob("*.md")):
            if p.is_file() and ".bak" not in p.name:
                yield p, f"tool/catpaw/memory/daily/{p.name}"
    autodir = base / "desk" / "automations"
    if autodir.is_dir():
        for p in sorted(autodir.glob("*/memory.md")):
            if p.is_file():
                yield p, f"tool/catpaw/desk/automations/{p.parent.name}/memory.md"


def upsert_docs(conn, files: Iterable[tuple[Path, str]], *, dry_run: bool,
                user: str) -> dict[str, Any]:
    changed: list[str] = []
    unchanged = 0
    skipped = 0
    written = 0
    total_bytes = 0
    total_files = 0
    with conn.cursor() as cur:
        for p, doc_path in files:
            total_files += 1
            try:
                raw = p.read_bytes()
                text = raw.decode("utf-8-sig", errors="replace")
            except OSError:
                skipped += 1
                continue
            text = text[:DOC_MAX_CHARS]
            if not text.strip():
                skipped += 1
                continue
            digest = _sha(text)
            cur.execute("select hash from mem.doc where path=%s", (doc_path,))
            row = cur.fetchone()
            if row and (row[0] or "") == digest:
                unchanged += 1
                continue
            changed.append(doc_path)
            total_bytes += len(text.encode("utf-8"))
            if not dry_run:
                cur.execute(UPSERT_DOC, (
                    doc_path, "doc", _doc_title(text, p.stem), text, digest, user,
                    str(p), digest,
                ))
                written += 1
    if not dry_run:
        conn.commit()
    return {"files": total_files, "changed": len(changed), "unchanged": unchanged,
            "skipped": skipped, "written": written, "bytes": total_bytes,
            "changed_paths": changed[:50]}


def up_docs(conn, logger: Logger, *, tool: str, dry_run: bool, user: str) -> dict[str, Any]:
    if tool == "workbuddy":
        files = list(_iter_workbuddy_docs())
        target = str(_workbuddy_root())
    else:
        files = list(_iter_catpaw_docs())
        target = str(_catpaw_home())
    res = upsert_docs(conn, files, dry_run=dry_run, user=user)
    logger.log("up", tool, "docs", target=target, count=res["changed"],
               bytes_=res["bytes"], meta=res)
    print(f"[up][{tool}][docs] files={res['files']} changed={res['changed']} "
          f"unchanged={res['unchanged']} written={res['written']} dry_run={dry_run}")
    return {"ok": True, **res}


# ── UP 3：catpaw 会话（AppData/Roaming/catpaw-moon/catpaw-memory-*.db）───────
def _catpaw_db_root() -> Path:
    env = (os.getenv("CATPAW_MEMORY_DIR") or "").strip()
    if env:
        return Path(env)
    cand = _home() / "AppData" / "Roaming" / "catpaw-moon"
    if cand.is_dir():
        return cand
    return _home() / ".catpaw-memory"


def up_catpaw_sessions(conn, logger: Logger, *, dry_run: bool, limit: int,
                       user: str) -> dict[str, Any]:
    root = _catpaw_db_root()
    db = catpaw_db(root)
    if not db:
        logger.log("up", "catpaw", "sessions", target=str(root), ok=False,
                   error="catpaw-memory-*.db not found")
        return {"ok": False, "error": "catpaw db not found", "root": str(root)}
    cursor = get_cursor(conn, "catpaw")
    convs = scan_catpaw(db, cursor_ms=cursor, limit=limit if limit and limit > 0 else 0)
    new_cursor = cursor
    for c in convs:
        new_cursor = max(new_cursor, int(c.get("cursor_ms") or 0))
    res = write_convs(conn, convs, CATPAW_BAND, user, dry_run=dry_run, skip_same_hash=False)
    if not dry_run:
        save_cursor(conn, "catpaw", new_cursor)
        conn.commit()
    meta = {"cursor_before": cursor, "cursor_after": new_cursor,
            "sessions_scanned": len(convs), **res}
    logger.log("up", "catpaw", "sessions", target=str(db),
               count=res["messages_inserted"], bytes_=res["text_bytes"], meta=meta)
    print(f"[up][catpaw] sessions={len(convs)} new_convs={res['new_convs']} "
          f"msgs_inserted={res['messages_inserted']} skipped={res['skipped']} "
          f"cursor={cursor}->{new_cursor} db={db.name} dry_run={dry_run}")
    return {"ok": True, "sessions": len(convs), "cursor_before": cursor,
            "cursor_after": new_cursor, "db": str(db), **res}


# ── DOWN：mem.rule active 规则 → 三工具指令文件标记块 ────────────────────────
def _read_prompt() -> dict[str, Any]:
    """提示词单一真源：服务端 data/compat/prompt.json（有就读），否则内置默认。"""
    for p in (_data_dir() / "compat" / "prompt.json",
              Path("D:/code/dsh-zhishu-memory/data/compat/prompt.json")):
        try:
            if p.is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                if isinstance(data, dict) and data.get("text"):
                    return {"version": int(data.get("version") or 1),
                            "text": str(data["text"]), "path": str(p)}
        except Exception:
            continue
    return {"version": 1, "text": DEFAULT_PROMPT, "path": "builtin"}


def _rule_matches(rec: dict[str, Any], *, tool: str) -> bool:
    """纯函数：applies_to 匹配（同 app/rules.py rule_matches 口径，只按工具过滤）。"""
    applies = rec.get("applies_to")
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

    ctx = {"tools": _vals(tool), "posts": [], "projects": [], "agents": []}
    for key in _APPLY_KEYS:
        need = _vals(applies.get(key))
        if not need:
            continue
        if not ({x.lower() for x in need} & {x.lower() for x in ctx[key]}):
            return False
    return True


def select_rules(rows: list[dict[str, Any]], tool: str) -> list[dict[str, Any]]:
    picked = []
    for rec in rows or []:
        if not isinstance(rec, dict):
            continue
        if rec.get("deleted") or rec.get("approved") is False:
            continue
        if (rec.get("kind") or "rule") not in ("rule", "redline"):
            continue
        if not _rule_matches(rec, tool=tool):
            continue
        picked.append(rec)
    picked.sort(key=lambda r: (bool(r.get("mandatory")), bool(r.get("pinned")),
                               int(r.get("priority") or 0), str(r.get("ts") or "")),
                reverse=True)
    return picked


def format_rule_digest(picked: list[dict[str, Any]] | None, *,
                       max_chars: int = DIGEST_MAX_CHARS,
                       limit: int = DIGEST_LIMIT) -> tuple[str, int]:
    """纯函数：规则记录 → 摘要文本（预算 ≤ max_chars、条数 ≤ limit）；返回 (文本, 条数)。"""
    header = "## 当前规则摘要（mem.rule · 按工具过滤；完整正文用 gate/doc_get）"
    max_chars = max(0, int(max_chars))
    limit = max(0, int(limit))
    if max_chars <= len(header):
        return "", 0
    lines: list[str] = []
    used = len(header)
    for rec in picked or []:
        if len(lines) >= limit:
            break
        title = str(rec.get("title") or "").strip().replace("\n", " ")
        if not title:
            continue
        if len(title) > DIGEST_TITLE_CHARS:
            title = title[:DIGEST_TITLE_CHARS] + "…"
        summary = str(rec.get("summary") or "").strip().replace("\n", " ")
        if summary:
            if len(summary) > DIGEST_SUMMARY_CHARS:
                summary = summary[:DIGEST_SUMMARY_CHARS] + "…"
            summary = "：" + summary
        tag = " 强制" if rec.get("mandatory") else (" pin" if rec.get("pinned") else "")
        line = (f"- [{rec.get('kind') or 'rule'}/{int(rec.get('priority') or 0)}{tag}] "
                f"{title}{summary}")
        if used + 1 + len(line) > max_chars:
            break
        lines.append(line)
        used += 1 + len(line)
    if not lines:
        return "", 0
    return header + "\n" + "\n".join(lines), len(lines)


def rules_hash(tool: str, picked: list[dict[str, Any]], prompt_text: str) -> str:
    """规则 hash = sha256(工具 + 提示词 + active规则(path,title,priority,pinned,mandatory))[:12]。"""
    material = [tool, (prompt_text or "").strip()]
    for r in picked:
        material.append("|".join([
            str(r.get("path") or ""), str(r.get("title") or ""),
            str(int(r.get("priority") or 0)), str(int(bool(r.get("pinned")))),
            str(int(bool(r.get("mandatory")))),
        ]))
    return _sha("\n".join(material))[:12]


def render_block(version: int, prompt_text: str, digest: str, hash12: str) -> str:
    body = (prompt_text or "").strip()
    if digest:
        body = body + "\n\n" + digest
    body = body + f"\n\n规则hash={hash12}"
    return f"{BEGIN.format(version=version)}\n{body}\n{END}"


def _down_targets() -> list[tuple[str, Path]]:
    return [
        ("opencode", _home() / ".config" / "opencode" / "AGENTS.md"),
        ("workbuddy", _workbuddy_root() / "MEMORY.md"),
        ("catpaw", _catpaw_home() / "memory" / "MEMORY.md"),
    ]


def fetch_rule_rows(conn) -> list[dict[str, Any]]:
    with conn.cursor() as cur:
        cur.execute(
            """select path, kind, title, summary, priority, pinned, mandatory,
                      approved, deleted, applies_to, scope, updated_at
                 from mem.rule
                where approved = true and deleted = false"""
        )
        rows = []
        for (path, kind, title, summary, priority, pinned, mandatory, approved,
             deleted, applies_to, scope, updated_at) in cur.fetchall():
            if isinstance(applies_to, str):
                try:
                    applies_to = json.loads(applies_to)
                except ValueError:
                    applies_to = {}
            rows.append({
                "path": path, "kind": kind or "rule", "title": title or "",
                "summary": summary or "", "priority": priority or 0,
                "pinned": bool(pinned), "mandatory": bool(mandatory),
                "approved": bool(approved), "deleted": bool(deleted),
                "applies_to": applies_to if isinstance(applies_to, dict) else {},
                "scope": scope or "", "ts": updated_at.isoformat() if updated_at else "",
            })
        return rows


def apply_block(raw: str, block: str) -> tuple[str, str]:
    """把标记块套到原文上（纯函数）：有块→只替换块内；无块→追加到末尾。

    严格块外字节不变：追加时原文件以换行结尾就直接续块，不加空行/尾换行；
    只有原文件不以换行结尾才补一个分隔换行。返回 (after, mode)。
    """
    hit = _BLOCK_RE.search(raw)
    if hit:
        return raw[:hit.start()] + block + raw[hit.end():], "replace"
    sep = "" if (not raw or raw.endswith("\n")) else "\n"
    return raw + sep + block, "append"


def down_rules(conn, logger: Logger, *, dry_run: bool, tools_sel: list[str]) -> list[dict[str, Any]]:
    prompt = _read_prompt()
    rows = fetch_rule_rows(conn)
    results: list[dict[str, Any]] = []
    targets = [(t, p) for t, p in _down_targets() if t in tools_sel]
    for tool, path in targets:
        try:
            picked = select_rules(rows, tool)
            digest, in_digest = format_rule_digest(picked)
            h12 = rules_hash(tool, picked, prompt["text"])
            block = render_block(prompt["version"], prompt["text"], digest, h12)
            if not path.parent.exists():
                raise FileNotFoundError(f"父目录不存在：{path.parent}")
            raw = ""
            raw_orig = ""
            raw_bytes = b""
            if path.is_file():
                raw_bytes = path.read_bytes()
                raw = raw_bytes.decode("utf-8", errors="replace")
                raw_orig = raw
            after, mode = apply_block(raw, block)
            changed = after != raw
            written = False
            backup = ""
            if changed and not dry_run:
                if path.is_file():
                    bdir = _backup_dir()
                    bdir.mkdir(parents=True, exist_ok=True)
                    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")[:-3]
                    bak = bdir / f"{tool}-{stamp}.bak"
                    bak.write_bytes(raw_bytes)
                    backup = str(bak)
                path.parent.mkdir(parents=True, exist_ok=True)
                tmp = path.with_name(path.name + ".zhishu.tmp")
                tmp.write_bytes(after.encode("utf-8"))
                os.replace(tmp, path)
                written = True
            # 块外字节校验：去掉标记块后原文必须一致
            outside_after = _BLOCK_RE.sub("", after)
            outside_before = _BLOCK_RE.sub("", raw_orig)
            block_bytes = len(block.encode("utf-8"))
            meta = {"rules_total": len(picked), "rules_in_digest": in_digest,
                    "mode": mode, "written": written, "would_write": changed,
                    "block_bytes": block_bytes, "prompt_version": prompt["version"],
                    "prompt_source": prompt["path"], "backup": backup,
                    "outside_same": outside_after == outside_before}
            logger.log("down", tool, "block", target=str(path),
                       count=in_digest, bytes_=block_bytes, ok=True,
                       hash_=h12, meta=meta)
            print(f"[down][{tool}] rules={in_digest}/{len(picked)} hash={h12} "
                  f"mode={mode} written={written} path={path} dry_run={dry_run}")
            results.append({"ok": True, "tool": tool, "path": str(path), "hash": h12,
                            "rules": in_digest, "rules_total": len(picked),
                            "written": written, "mode": mode,
                            "would_write": changed, "bytes": block_bytes})
        except Exception as exc:
            err = _short_err(exc)
            try:
                logger.log("down", tool, "block", target=str(path), ok=False, error=err)
            except Exception:
                pass
            print(f"[down][{tool}] ERROR {err}", file=sys.stderr)
            results.append({"ok": False, "tool": tool, "path": str(path), "error": err})
    return results


# ── 入口 ─────────────────────────────────────────────────────────────────────
def run(*, only: str, dry_run: bool, dsn: str, limit: int, user: str,
        tools_sel: list[str]) -> dict[str, Any]:
    conn = psycopg.connect(load_dsn(dsn), connect_timeout=10, keepalives=1,
                           keepalives_idle=30, keepalives_interval=10,
                           keepalives_count=5)
    run_id = uuid.uuid4().hex[:16]
    logger = Logger(conn, run_id, dry_run)
    started = time.time()
    summary: dict[str, Any] = {"ok": True, "run_id": run_id, "dry_run": dry_run,
                               "only": only, "up": {}, "down": []}
    state: dict[str, Any] | None = None
    try:
        if only in ("up", "all"):
            if "opencode" in tools_sel:
                try:
                    summary["up"]["opencode"] = up_opencode(
                        conn, logger, dry_run=dry_run, limit=limit, user=user)
                except Exception as exc:
                    err = _short_err(exc)
                    logger.log("up", "opencode", "sessions", target=str(_opencode_db()),
                               ok=False, error=err)
                    print(f"[up][opencode] ERROR {err}", file=sys.stderr)
                    summary["up"]["opencode"] = {"ok": False, "error": err}
            if "workbuddy" in tools_sel:
                try:
                    if state is None:
                        state = _load_state()
                    summary["up"]["workbuddy"] = up_workbuddy_sessions(
                        conn, logger, state, dry_run=dry_run, limit=limit, user=user)
                    summary["up"]["workbuddy_docs"] = up_docs(
                        conn, logger, tool="workbuddy", dry_run=dry_run, user=user)
                except Exception as exc:
                    err = _short_err(exc)
                    logger.log("up", "workbuddy", "sessions",
                               target=str(_workbuddy_root()), ok=False, error=err)
                    print(f"[up][workbuddy] ERROR {err}", file=sys.stderr)
                    summary["up"]["workbuddy"] = {"ok": False, "error": err}
            if "catpaw" in tools_sel:
                try:
                    summary["up"]["catpaw"] = up_catpaw_sessions(
                        conn, logger, dry_run=dry_run, limit=limit, user=user)
                    summary["up"]["catpaw_docs"] = up_docs(
                        conn, logger, tool="catpaw", dry_run=dry_run, user=user)
                except Exception as exc:
                    err = _short_err(exc)
                    logger.log("up", "catpaw", "sessions", target=str(_catpaw_db_root()),
                               ok=False, error=err)
                    print(f"[up][catpaw] ERROR {err}", file=sys.stderr)
                    summary["up"]["catpaw"] = {"ok": False, "error": err}
        if only in ("down", "all"):
            try:
                summary["down"] = down_rules(conn, logger, dry_run=dry_run,
                                             tools_sel=tools_sel)
            except Exception as exc:
                err = _short_err(exc)
                logger.log("down", "", "rules", ok=False, error=err)
                print(f"[down] ERROR {err}", file=sys.stderr)
                summary["ok"] = False
                summary["down"] = [{"ok": False, "error": err}]
    finally:
        try:
            conn.commit()
        except Exception:
            pass
        conn.close()
    summary["elapsed_s"] = round(time.time() - started, 2)
    summary["logs"] = len(logger.records)
    return summary


def main(argv: list[str] | None = None) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    ap = argparse.ArgumentParser(description="Windows 本地三工具上行 + 规则下行 + 审计日志")
    ap.add_argument("--only", choices=["up", "down", "all"], default="all")
    ap.add_argument("--dry-run", action="store_true", help="只读演练：不写 conv/doc/state/文件（日志仍落 mem.sync_log）")
    ap.add_argument("--dsn", default="", help="PG DSN（默认 MEM_DSN 或 .secrets/mem-pg-k3s.dsn）")
    ap.add_argument("--limit", type=int, default=0, help="调试：每个来源最多处理多少条会话/消息/文档")
    ap.add_argument("--tools", default="", help="逗号分隔：opencode,workbuddy,catpaw（默认全部）")
    ap.add_argument("--user", default=os.getenv("MEM_DEFAULT_USER", "owner"))
    ap.add_argument("--json", action="store_true", help="只输出 JSON 摘要")
    args = ap.parse_args(argv)
    tools_sel = [t.strip().lower() for t in args.tools.split(",") if t.strip()] or \
        ["opencode", "workbuddy", "catpaw"]
    summary = run(only=args.only, dry_run=args.dry_run, dsn=args.dsn,
                  limit=args.limit, user=args.user, tools_sel=tools_sel)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, default=str))
    else:
        print("SUMMARY " + json.dumps(summary, ensure_ascii=False, default=str))
    return 0 if summary.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
