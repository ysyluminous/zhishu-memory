"""AI 实时对话 API 离线自测（第一目标 FG2A · t-20261225-e81127）。

不依赖 PG/外网/真实 LLM：
- 用内存 FakeChatDB 替掉 ai_chat._exec/_one/_rows（覆盖会话/消息 seq 持久化与 after_seq 补偿）；
- monkeypatch _stream_model 模拟模型流式增量 / tool_calls / 报错；
- monkeypatch agent_run.enqueue/list_steps 模拟 winTool 执行端回写。
覆盖：SSE 事件序列与帧格式、会话/消息持久化、断线 after_seq 补偿、工具调用回环、
同 call_id 幂等键、未配模型可读错误、断开/异常时已生成部分落库、鉴权 401。
"""
from __future__ import annotations

import asyncio
import copy
import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from starlette.applications import Starlette
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from app import ai_chat, agent_run, approval, console_auth, service
from app.console_auth import ConsoleAuthMiddleware

TZ = timezone.utc


def _now():
    return datetime(2026, 12, 25, 12, 0, 0, tzinfo=TZ)


class FakeChatDB:
    def __init__(self):
        self.sessions: dict[str, dict] = {}
        self.messages: list[dict] = []
        self.models: dict[str, dict] = {}
        self.exec_log: list[tuple[str, tuple]] = []
        self.one_log: list[tuple[str, tuple]] = []
        self.bridge_sessions: dict[str, dict] = {}
        self.cancels: dict[str, dict] = {}
        self.rows_log: list[tuple[str, tuple]] = []
        self.vendor_names: dict[str, str] = {}
        self._tick = 0

    @staticmethod
    def _like_match(pattern: str, value: str) -> bool:
        """模拟 PG `ILIKE <pattern> ESCAPE '\\'`：外尾 % 为通配，其余按字面量（去转义）。"""
        p = str(pattern or "")
        if p.startswith("%"):
            p = p[1:]
        if p.endswith("%"):
            p = p[:-1]
        out: list[str] = []
        i = 0
        while i < len(p):
            ch = p[i]
            if ch == "\\" and i + 1 < len(p):
                out.append(p[i + 1])
                i += 2
                continue
            out.append(ch)
            i += 1
        return "".join(out).lower() in str(value or "").lower()

    def _now(self):
        # 单调递增时钟：同毫秒内建两个会话也能稳定测出 updated_at desc 排序
        self._tick += 1
        return datetime(2026, 12, 25, 12, 0, self._tick, tzinfo=TZ)

    def _session_row(self, s: dict) -> dict:
        cnt = sum(1 for m in self.messages if m["session_id"] == s["id"])
        return {**s, "message_count": cnt}

    def _msg_row(self, m: dict) -> dict:
        return dict(m)

    # ── 写 ────────────────────────────────────────────────────────────────
    def exec(self, sql, params=()):
        s = " ".join(str(sql).split()).lower()
        self.exec_log.append((s, tuple(params)))
        if s.startswith("create ") or s.startswith("alter "):
            return 0
        if "insert into mem.agent_session" in s:
            sid, uid, agent_id, chat_sid = params
            self.bridge_sessions.setdefault(sid, {
                "id": sid, "user_id": uid, "agent_id": agent_id, "status": "open",
                "kind": "chat", "model": "", "transcript_ref": chat_sid,
            })
            return 1
        if "insert into mem.ai_chat_session" in s:
            sid, uid, title, model_id = params
            t = self._now()
            self.sessions[sid] = {
                "id": sid, "user_id": uid, "title": title, "model_id": model_id,
                "created_at": t, "updated_at": t,
            }
            return 1
        if "insert into mem.ai_chat_message" in s:
            mid, sid, uid, seq, role, content, meta = params
            meta_obj = json.loads(meta) if isinstance(meta, str) else (meta or {})
            self.messages.append({
                "id": mid, "session_id": sid, "user_id": uid, "seq": int(seq),
                "role": role, "content": content, "meta": meta_obj,
                "created_at": self._now(),
            })
            return 1
        if "delete from mem.ai_chat_cancel" in s:
            if "requested_at <= %s" in s:
                sid, uid, up_to = params
                hit = [k for k, v in self.cancels.items()
                       if v["session_id"] == sid and v["user_id"] == uid
                       and v["requested_at"] <= up_to]
            else:
                sid, uid = params
                hit = [k for k, v in self.cancels.items()
                       if v["session_id"] == sid and v["user_id"] == uid]
            for k in hit:
                self.cancels.pop(k, None)
            return len(hit)
        # N17：重命名（无条件改 title + updated_at=now()）
        if "update mem.ai_chat_session set title=%s, updated_at=now() where id=%s and user_id=%s" in s:
            title, sid, uid = params
            sess = self.sessions.get(sid)
            if not sess or sess["user_id"] != uid:
                return 0
            sess["title"] = title
            sess["updated_at"] = self._now()
            return 1
        # N17：删除会话消息（删消息/清空共用；按 session_id + user_id）
        if "delete from mem.ai_chat_message where session_id=%s and user_id=%s" in s:
            sid, uid = params
            keep = [m for m in self.messages
                    if not (m["session_id"] == sid and m["user_id"] == uid)]
            n = len(self.messages) - len(keep)
            self.messages = keep
            return n
        # N17：删除会话行（按 id + user_id；其它用户/不存在返回 0）
        if "delete from mem.ai_chat_session where id=%s and user_id=%s" in s:
            sid, uid = params
            sess = self.sessions.get(sid)
            if not sess or sess["user_id"] != uid:
                return 0
            self.sessions.pop(sid, None)
            return 1
        if "update mem.ai_chat_session set title=" in s:
            title, sid, uid = params
            sess = self.sessions.get(sid)
            if sess and sess["user_id"] == uid:
                if not sess["title"]:
                    sess["title"] = title
                sess["updated_at"] = self._now()
            return 1
        if "update mem.ai_chat_session set model_id=" in s:
            mid, sid, uid = params
            sess = self.sessions.get(sid)
            if sess and sess["user_id"] == uid:
                sess["model_id"] = mid
                sess["updated_at"] = self._now()
            return 1
        if "update mem.ai_chat_session set updated_at=now()" in s:
            sid, uid = params
            sess = self.sessions.get(sid)
            if sess and sess["user_id"] == uid:
                sess["updated_at"] = self._now()
            return 1
        raise AssertionError(f"unexpected exec: {s}")

    # ── 读 ────────────────────────────────────────────────────────────────
    def one(self, sql, params=()):
        s = " ".join(str(sql).split()).lower()
        self.one_log.append((s, tuple(params)))
        if "from mem.agent_session where user_id=%s and id=%s" in s:
            uid, sid = params
            row = self.bridge_sessions.get(sid)
            if row and row["user_id"] == uid:
                return dict(row)
            return None
        if "from mem.agent_entity where user_id=%s and status='active'" in s:
            # 真实列名是 last_active（migrations/2026-12-17-agent-entity.sql:26）
            return {"id": "agt-real-1"}
        if "from mem.ai_chat_session s where s.user_id=%s and s.id=%s" in s:
            uid, sid = params
            sess = self.sessions.get(sid)
            if not sess or sess["user_id"] != uid:
                return None
            return self._session_row(sess)
        if "select coalesce(max(seq),0)+1 as seq from mem.ai_chat_message" in s:
            sid = params[0]
            mx = max((m["seq"] for m in self.messages if m["session_id"] == sid), default=0)
            return {"seq": mx + 1}
        if "from mem.ai_chat_message where id=%s and user_id=%s" in s:
            mid, uid = params
            for m in self.messages:
                if m["id"] == mid and m["user_id"] == uid:
                    return self._msg_row(m)
            return None
        if "insert into mem.ai_chat_cancel" in s:
            sid, uid = params
            row = {"session_id": sid, "user_id": uid, "requested_at": self._now()}
            self.cancels[sid] = row
            return dict(row)
        if "from mem.ai_chat_cancel where session_id=%s and user_id=%s" in s:
            sid, uid = params
            row = self.cancels.get(sid)
            if row and row["user_id"] == uid:
                return dict(row)
            return None
        if "from mem.llm_model where user_id=%s and enabled=true" in s and "or model_id=%s or label=%s" in s:
            uid, rid, rmid, rlabel = params[0], params[1], params[2], params[3]
            cands: list[tuple[int, str]] = []
            for k, v in self.models.items():
                row = v if isinstance(v, dict) else {}
                if row.get("enabled", True) is False:
                    continue
                mid = str(row.get("model_id") or "")
                label = str(row.get("label") or "")
                if k == rid:
                    cands.append((0, k))
                elif mid and mid == rmid:
                    cands.append((1, k))
                elif label and label == rlabel:
                    cands.append((2, k))
            cands.sort()
            return {"id": cands[0][1]} if cands else None
        if "select id from mem.llm_model where user_id=%s and id=%s" in s:
            uid, mid = params
            return {"id": mid} if mid in self.models else None
        raise AssertionError(f"unexpected one: {s}")

    @staticmethod
    def _usage_sim_int(v):
        """模拟 PG `meta #>> '{usage,x}'` 再套正则 `^[0-9]{1,18}$` 安全转 bigint；非法/缺失 → None。"""
        if isinstance(v, bool) or v is None:
            return None
        if isinstance(v, int):
            return v if 0 <= v < 10 ** 18 else None
        if isinstance(v, str) and 1 <= len(v) <= 18 and v.isascii() and v.isdigit():
            return int(v)
        return None

    def rows(self, sql, params=()):
        s = " ".join(str(sql).split()).lower()
        self.rows_log.append((s, tuple(params)))
        # N16：模型用量统计取数（模拟 mem.ai_chat_message m left join mem.llm_model lm +
        # jsonb 安全取值 + 时间窗 now() - days；返回与 _USAGE_SQL 同形的归一逐行）
        if "from mem.ai_chat_message m" in s and "lm.user_id = m.user_id" in s:
            uid, days = params[0], int(params[1])
            cutoff = self._now() - timedelta(days=days)
            out = []
            for m in self.messages:
                if m.get("user_id") != uid or m.get("role") != "assistant":
                    continue
                meta = m.get("meta") if isinstance(m.get("meta"), dict) else {}
                u = meta.get("usage")
                if "usage" not in meta or not isinstance(u, dict):
                    continue
                ct = m.get("created_at") or self._now()
                if ct < cutoff:
                    continue
                pt = self._usage_sim_int(u.get("prompt_tokens")) or 0
                comp = self._usage_sim_int(u.get("completion_tokens")) or 0
                tt = self._usage_sim_int(u.get("total_tokens"))
                mid = str(meta.get("model_id") or "")
                mdl = self.models.get(mid) if isinstance(self.models.get(mid), dict) else {}
                vid = str((mdl or {}).get("vendor_id") or "")
                day = ct.astimezone(timezone.utc).strftime("%Y-%m-%d")
                out.append({
                    "session_id": m["session_id"], "model_id": mid, "vendor_id": vid,
                    "day": day, "prompt_tokens": pt, "completion_tokens": comp,
                    "total_tokens": tt, "cancelled": meta.get("cancelled") is True,
                })
            return out
        # N6/N10：会话搜索（逐词 AND：每词 = 标题 ILIKE 或任一 user/assistant 消息 content ILIKE；
        # 参数化 + ESCAPE '\'，这里按同等语义模拟）
        if "s.title ilike %s escape" in s:
            n_terms = s.count("s.title ilike %s escape")
            uid1 = params[0]
            groups = []
            pos = 1
            for _ in range(n_terms):
                groups.append((params[pos], params[pos + 1], params[pos + 2]))
                pos += 3
            lim = int(params[pos])
            ss = []
            for x in self.sessions.values():
                if x["user_id"] != uid1:
                    continue
                ok_all = True
                for pat_t, uid2, pat_m in groups:
                    title_hit = self._like_match(pat_t, x.get("title") or "")
                    msg_hit = any(
                        m["session_id"] == x["id"] and m["user_id"] == uid2
                        and str(m.get("role") or "") in ("user", "assistant")
                        and self._like_match(pat_m, m.get("content") or "")
                        for m in self.messages
                    )
                    if not (title_hit or msg_hit):
                        ok_all = False
                        break
                if ok_all:
                    ss.append(self._session_row(x))
            ss.sort(key=lambda x: (x["updated_at"], x["id"]), reverse=True)
            return ss[:lim]
        if ("from mem.ai_chat_message where session_id=%s and user_id=%s "
                "and role in ('user','assistant')") in s:
            n_terms = s.count("content ilike %s escape")
            sid, uid = params[0], params[1]
            pats = list(params[2:2 + n_terms])
            lim = int(params[2 + n_terms])
            ms = [m for m in self.messages
                  if m["session_id"] == sid and m["user_id"] == uid
                  and str(m.get("role") or "") in ("user", "assistant")
                  and any(self._like_match(pat, m.get("content") or "") for pat in pats)]
            ms.sort(key=lambda m: m["seq"])
            return [{"id": m["id"], "seq": m["seq"], "role": m["role"],
                     "content": m["content"]} for m in ms[:lim]]
        # N6：导出/Fork 取会话全部消息（seq asc，可带 seq <= at_seq）
        if "from mem.ai_chat_message where session_id=%s and user_id=%s and seq <= %s order by seq asc" in s:
            sid, uid, upto = params
            ms = [m for m in self.messages
                  if m["session_id"] == sid and m["user_id"] == uid
                  and m["seq"] <= int(upto)]
            ms.sort(key=lambda m: m["seq"])
            return [self._msg_row(m) for m in ms]
        if "from mem.ai_chat_message where session_id=%s and user_id=%s order by seq asc" in s:
            sid, uid = params
            ms = [m for m in self.messages
                  if m["session_id"] == sid and m["user_id"] == uid]
            ms.sort(key=lambda m: m["seq"])
            return [self._msg_row(m) for m in ms]
        # N12：/v1/models 读 enabled 模型 + vendor 名
        if "from mem.llm_model m left join mem.llm_vendor v" in s:
            uid = params[0]
            vid = str(params[1]) if "m.vendor_id=%s" in s else ""
            out = []
            for k, v in self.models.items():
                row = v if isinstance(v, dict) else {}
                if row.get("enabled", True) is False:
                    continue
                vendor_id = str(row.get("vendor_id") or "")
                if vid and vendor_id != vid:
                    continue
                out.append({
                    "id": k,
                    "vendor_id": vendor_id,
                    "model_id": str(row.get("model_id") or ""),
                    "label": str(row.get("label") or ""),
                    "vendor_name": self.vendor_names.get(vendor_id, ""),
                })
            out.sort(key=lambda r: (r["model_id"], r["id"]))
            return out
        if "from mem.ai_chat_session s where s.user_id=%s order by s.updated_at desc" in s:
            uid, lim = params
            ss = [self._session_row(x) for x in self.sessions.values() if x["user_id"] == uid]
            ss.sort(key=lambda x: (x["updated_at"], x["id"]), reverse=True)
            return ss[:int(lim)]
        if "and seq > %s order by seq asc limit %s" in s:
            sid, uid, aft, lim = params
            ms = [m for m in self.messages
                  if m["session_id"] == sid and m["user_id"] == uid and m["seq"] > int(aft)]
            ms.sort(key=lambda m: m["seq"])
            return [self._msg_row(m) for m in ms[:int(lim)]]
        if "order by seq desc limit %s" in s:
            sid, uid, lim = params
            ms = [m for m in self.messages
                  if m["session_id"] == sid and m["user_id"] == uid]
            ms.sort(key=lambda m: m["seq"], reverse=True)
            return [self._msg_row(m) for m in ms[:int(lim)]]
        raise AssertionError(f"unexpected rows: {s}")


@pytest.fixture
def chat_db(monkeypatch):
    db = FakeChatDB()
    monkeypatch.setattr(ai_chat, "_exec", db.exec)
    monkeypatch.setattr(ai_chat, "_one", db.one)
    monkeypatch.setattr(ai_chat, "_rows", db.rows)
    monkeypatch.setattr(ai_chat, "_schema_ready", True)
    return db


@pytest.fixture(autouse=True)
def _isolate_system_extra(monkeypatch):
    """N1：单测默认不读真实 mem 文档（doc_get 返回 not found）、清掉宿主 env 额外指令。"""
    monkeypatch.delenv(ai_chat.SYSTEM_EXTRA_ENV, raising=False)
    monkeypatch.delenv(ai_chat.FALLBACK_ENV, raising=False)
    monkeypatch.delenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, raising=False)
    monkeypatch.setattr(
        service, "doc_get",
        lambda user_id, doc_id, max_chars=20000: {"ok": False, "error": "not found", "id": doc_id},
    )


class _EP:
    model = "fake-model"
    key = "sk-fake-key-000000"
    max_tokens = 1000
    timeout = 5.0
    extra: dict = {}
    configured = True

    def chat_url(self) -> str:
        return "http://fake.local/v1/chat/completions"


def _collect(agen):
    async def run():
        out = []
        async for item in agen:
            out.append(item)
        return out
    return asyncio.run(run())


def _parse_sse(text: str) -> list[tuple[str, dict]]:
    frames: list[tuple[str, dict]] = []
    for block in text.strip().split("\n\n"):
        if not block.strip():
            continue
        ev = ""
        data = None
        for line in block.splitlines():
            if line.startswith("event:"):
                ev = line[6:].strip()
            elif line.startswith("data:"):
                data = json.loads(line[5:].strip())
        frames.append((ev, data or {}))
    return frames


class _FakeReq:
    def __init__(self, body=None, path_params=None, query_params=None, user="owner", headers=None):
        self.state = type("S", (), {"user": user})()
        self.path_params = path_params or {}
        self.query_params = query_params or {}
        self.headers = headers or {}
        self._body = body

    async def json(self):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body


class _FakeMCP:
    def __init__(self):
        self.routes: dict[tuple[str, str], object] = {}

    def custom_route(self, path, methods):
        method = (methods or ["GET"])[0]

        def deco(fn):
            self.routes[(path, method)] = fn
            return fn
        return deco


# ── 模型调用解析：真实 SSE 解析 / 非流式兜底（不打外网）────────────────────

class _FakeResp:
    def __init__(self, lines, ctype="text/event-stream"):
        self._lines = lines
        self.headers = {"Content-Type": ctype}
        self.closed = False

    def __iter__(self):
        return iter(self._lines)

    def close(self):
        self.closed = True


def test_stream_model_parses_sse_deltas_and_tool_calls(monkeypatch):
    ep = _EP()
    seen: dict = {}
    lines = [
        b'data: {"choices":[{"delta":{"content":"\xe4\xbd\xa0"}}]}\n',
        b'data: {"choices":[{"delta":{"content":"\xe5\xa5\xbd"}}]}\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,"id":"tc-9",'
        b'"function":{"name":"win_list_dir","arguments":"{\\"path\\":"}}]}}]}\n',
        b'data: {"choices":[{"delta":{"tool_calls":[{"index":0,'
        b'"function":{"arguments":"\\"C:\\\\\\\\x\\"}"}}]},"finish_reason":"tool_calls"}]}\n',
        b'data: [DONE]\n',
    ]
    fake_resp = _FakeResp(lines)

    def fake_request(ep_, body, stream):
        seen["body"] = copy.deepcopy(body)
        seen["stream"] = stream
        return True, ("sse", fake_resp)

    monkeypatch.setattr(ai_chat, "_stream_request", fake_request)
    deltas: list[str] = []
    res = ai_chat._stream_model(ep, [{"role": "user", "content": "hi"}],
                                ai_chat.AI_TOOLS, on_delta=deltas.append)
    assert deltas == ["你", "好"]
    assert res["content"] == "你好"
    assert res["finish_reason"] == "tool_calls"
    assert len(res["tool_calls"]) == 1
    tc = res["tool_calls"][0]
    assert tc["id"] == "tc-9" and tc["name"] == "win_list_dir"
    assert json.loads(tc["arguments"]) == {"path": r"C:\x"}
    assert seen["stream"] is True
    assert seen["body"]["model"] == "fake-model"
    assert len(seen["body"]["tools"]) == len(ai_chat.AI_TOOLS) == 8
    assert fake_resp.closed is True


def test_stream_model_falls_back_to_nonstream_on_400(monkeypatch):
    ep = _EP()
    calls: list[bool] = []

    def fake_request(ep_, body, stream):
        calls.append(bool(stream))
        if stream:
            return False, "HTTP 400 stream unsupported"
        return True, ("json", {"choices": [{"message": {"content": "fallback"},
                                             "finish_reason": "stop"}]})

    monkeypatch.setattr(ai_chat, "_stream_request", fake_request)
    deltas: list[str] = []
    res = ai_chat._stream_model(ep, [{"role": "user", "content": "hi"}], None,
                                on_delta=deltas.append)
    assert calls == [True, False]
    assert res["content"] == "fallback" and deltas == ["fallback"]
    assert res["tool_calls"] == []


# ── 会话/消息持久化 + seq + after_seq 补偿 ─────────────────────────────────

def test_sessions_messages_seq_and_after_seq(chat_db):
    chat_db.models["mdl-1"] = {}
    s1 = ai_chat.create_session("owner", {"title": "", "model_id": "mdl-1"})["session"]
    assert s1["id"].startswith("cs-") and s1["model_id"] == "mdl-1"
    assert s1["message_count"] == 0 and s1["created_at"] is not None

    long_text = "这是一条超过二十四个字的用户消息用来验证标题自动截断的规则是否生效"
    m1 = ai_chat._save_message("owner", s1["id"], "user", long_text, {})
    m2 = ai_chat._save_message("owner", s1["id"], "assistant", "好的", {"model_id": "mdl-1"})
    m3 = ai_chat._save_message("owner", s1["id"], "user", "继续", {})
    assert [m1["seq"], m2["seq"], m3["seq"]] == [1, 2, 3]
    assert m1["role"] == "user" and m2["role"] == "assistant"
    assert m2["meta"]["model_id"] == "mdl-1"

    # 首条 user 前 24 字自动成标题
    sess = chat_db.sessions[s1["id"]]
    assert sess["title"] == long_text[:24]
    assert sess["updated_at"] is not None

    # after_seq 补偿：>1 只回 2、3；limit 从旧游标续拉
    got = ai_chat.list_messages("owner", s1["id"], after_seq=1)
    assert [x["seq"] for x in got["items"]] == [2, 3]
    got2 = ai_chat.list_messages("owner", s1["id"], after_seq=0, limit=2)
    assert [x["seq"] for x in got2["items"]] == [1, 2]
    # 会话列表带 message_count，且按 updated_at desc
    s2 = ai_chat.create_session("owner", {"title": "第二个会话"})["session"]
    listing = ai_chat.list_sessions("owner", limit=20)
    assert listing["ok"] and listing["items"][0]["id"] == s2["id"]
    by_id = {x["id"]: x for x in listing["items"]}
    assert by_id[s1["id"]]["message_count"] == 3

    with pytest.raises(ValueError, match="会话不存在"):
        ai_chat.list_messages("owner", "cs-ghost")
    with pytest.raises(ValueError, match="指定的模型不存在"):
        ai_chat.create_session("owner", {"model_id": "mdl-ghost"})


# ── SSE 流式增量 + 路由输出 + 持久化 ───────────────────────────────────────

def test_stream_sse_incremental_and_persist(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    seen: dict = {}

    def fake_stream(ep_, messages, tools, on_delta):
        seen["messages"] = copy.deepcopy(messages)
        seen["tools"] = tools
        on_delta("你好")
        on_delta("，世界")
        return {"content": "你好，世界", "tool_calls": [],
                "usage": {"total_tokens": 7}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    session = ai_chat.get_session("owner", sid)
    events = _collect(ai_chat.chat_events("owner", session, "打个招呼"))
    names = [e for e, _ in events]
    assert names == ["start", "delta", "delta", "done"]
    start = events[0][1]
    assert start["session_id"] == sid and start["model_id"] == ""
    assert start["user_message"]["seq"] == 1 and start["user_message"]["content"] == "打个招呼"
    assert start["assistant_message_id"].startswith("cm-")
    assert events[1][1]["delta"] == "你好" and events[2][1]["delta"] == "，世界"
    assert events[1][1]["message_id"] == start["assistant_message_id"]
    done_msg = events[-1][1]["message"]
    assert done_msg["role"] == "assistant" and done_msg["seq"] == 2
    assert done_msg["content"] == "你好，世界"
    assert done_msg["meta"]["usage"] == {"total_tokens": 7}
    assert events[-1][1]["usage"] == {"total_tokens": 7}
    # 首次对话传给模型的是历史 + 当前用户消息，且带 4 个本地工具
    assert seen["messages"][-1] == {"role": "user", "content": "打个招呼"}
    assert len(seen["tools"]) == 8 and {t["function"]["name"] for t in seen["tools"]} == set(ai_chat.TOOL_NAMES)
    # 落库：user seq1、assistant seq2
    assert [(m["seq"], m["role"]) for m in chat_db.messages] == [(1, "user"), (2, "assistant")]

    # 第二轮带上历史（assistant 上一轮回答进上下文）；N1 后 [0] 固定是唯一 system
    events2 = _collect(ai_chat.chat_events("owner", ai_chat.get_session("owner", sid), "再说一句"))
    assert [e for e, _ in events2] == ["start", "delta", "delta", "done"]
    assert seen["messages"][0]["role"] == "system"
    assert seen["messages"][1] == {"role": "user", "content": "打个招呼"}
    assert seen["messages"][2] == {"role": "assistant", "content": "你好，世界"}
    assert events2[-1][1]["message"]["seq"] == 4


def test_stream_route_sse_frames_and_authless_route(chat_db, monkeypatch):
    """SSE 路由真实输出 text/event-stream 帧（event: X + data: JSON）。"""
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))

    def fake_stream(ep_, messages, tools, on_delta):
        on_delta("A")
        on_delta("B")
        return {"content": "AB", "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    mcp = _FakeMCP()
    ai_chat.register_ai_chat(mcp)
    registered = {p for p, _m in mcp.routes}
    for p in ("/console/api/ai/chat/sessions", "/console/api/ai/chat/sessions/{id}/messages",
              "/console/api/ai/chat/sessions/{id}/stream"):
        assert p in registered
    assert ("/console/api/ai/chat/sessions", "POST") in mcp.routes
    assert ("/console/api/ai/chat/sessions", "GET") in mcp.routes
    app = Starlette(routes=[
        Route("/console/api/ai/chat/sessions/{id}/stream",
              mcp.routes[("/console/api/ai/chat/sessions/{id}/stream", "POST")],
              methods=["POST"]),
    ])
    with TestClient(app) as c:
        r = c.post(f"/console/api/ai/chat/sessions/{sid}/stream",
                   json={"content": "流式测试"}, headers={"Accept": "text/event-stream"})
    assert r.status_code == 200
    assert "text/event-stream" in r.headers.get("content-type", "")
    frames = _parse_sse(r.text)
    assert [e for e, _ in frames] == ["start", "delta", "delta", "done"]
    assert frames[0][1]["user_message"]["seq"] == 1
    assert frames[1][1]["delta"] == "A" and frames[2][1]["delta"] == "B"
    assert frames[-1][1]["message"]["seq"] == 2
    assert frames[-1][1]["message"]["content"] == "AB"
    # 断线重连用 after_seq 拉补齐
    assert [x["seq"] for x in ai_chat.list_messages("owner", sid, after_seq=0)["items"]] == [1, 2]


def test_nonstream_route_and_validation(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))

    def fake_stream(ep_, messages, tools, on_delta):
        on_delta("非流式回答")
        return {"content": "非流式回答", "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    mcp = _FakeMCP()
    ai_chat.register_ai_chat(mcp)
    send = mcp.routes[("/console/api/ai/chat/sessions/{id}/messages", "POST")]
    stream = mcp.routes[("/console/api/ai/chat/sessions/{id}/stream", "POST")]

    async def call(fn, req):
        return await fn(req)

    ok = asyncio.run(call(send, _FakeReq(
        body={"content": "你好"}, path_params={"id": sid})))
    assert ok.status_code == 200
    payload = json.loads(ok.body)
    assert payload["ok"] is True
    assert payload["user_message"]["seq"] == 1
    assert payload["assistant_message"]["seq"] == 2
    assert payload["assistant_message"]["content"] == "非流式回答"

    # 空内容 / 过长 → 400；会话不存在 → 404
    empty = asyncio.run(call(send, _FakeReq(body={"content": "   "}, path_params={"id": sid})))
    assert empty.status_code == 400
    too_long = asyncio.run(call(send, _FakeReq(body={"content": "x" * 8001}, path_params={"id": sid})))
    assert too_long.status_code == 400 and b"8000" in too_long.body
    missing = asyncio.run(call(send, _FakeReq(body={"content": "hi"}, path_params={"id": "cs-ghost"})))
    assert missing.status_code == 404
    missing_stream = asyncio.run(call(stream, _FakeReq(body={"content": "hi"}, path_params={"id": "cs-ghost"})))
    assert missing_stream.status_code == 404


# ── 未配置模型：可读错误不崩 ───────────────────────────────────────────────

def test_unconfigured_model_readable_error(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    monkeypatch.setattr(
        ai_chat, "resolve_chat_endpoint",
        lambda uid, req, sess: (None, "", "未配置 AI 模型：请先在「模型管理」添加供应商与模型并设为默认"))
    events = _collect(ai_chat.chat_events("owner", ai_chat.get_session("owner", sid), "hi"))
    assert [e for e, _ in events] == ["start", "error"]
    ev = events[1][1]
    assert ev["code"] == "model_not_configured" and "未配置 AI 模型" in ev["error"]
    # 已发出的 user 消息保留
    assert [(m["seq"], m["role"]) for m in chat_db.messages] == [(1, "user")]

    mcp = _FakeMCP()
    ai_chat.register_ai_chat(mcp)
    send = mcp.routes[("/console/api/ai/chat/sessions/{id}/messages", "POST")]

    async def call(fn, req):
        return await fn(req)

    resp = asyncio.run(call(send, _FakeReq(body={"content": "hi"}, path_params={"id": sid})))
    assert resp.status_code == 400
    data = json.loads(resp.body)
    assert data["ok"] is False and "未配置 AI 模型" in data["error"]
    assert data["user_message"]["seq"] == 2


# ── 工具调用回环：tool_calls → enqueue → 轮询结果 → 回传模型 → 最终回答 ────

def test_tool_call_loop_enqueue_poll_and_final_answer(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    monkeypatch.setattr(ai_chat, "_ensure_tool_session", lambda uid, csid: "as-bridge")

    enqueued: list[dict] = []

    def fake_enqueue(uid, body, actor="console"):
        enqueued.append(copy.deepcopy(body))
        return {"ok": True, "run": {"id": "run-tool-1"}, "deduped": False}

    def fake_list_steps(uid, run_id):
        assert run_id == "run-tool-1"
        return {"ok": True, "run": {"id": run_id, "status": "running"},
                "steps": [{"seq": 1, "kind": "tool", "status": "done",
                           "result": {"ok": True, "tool": "win_list_dir",
                                      "text": "a.txt\\nb.txt", "truncated": False}}]}

    monkeypatch.setattr(agent_run, "enqueue", fake_enqueue)
    monkeypatch.setattr(agent_run, "list_steps", fake_list_steps)

    calls: list[dict] = []

    def fake_stream(ep_, messages, tools, on_delta):
        calls.append({"messages": copy.deepcopy(messages), "tools": tools})
        if len(calls) == 1:
            return {"content": "", "tool_calls": [{
                "id": "tc-1", "name": "win_list_dir",
                "arguments": json.dumps({"path": r"C:\Users\asywr", "limit": 5}),
            }], "usage": {}, "finish_reason": "tool_calls"}
        on_delta("目录里有 a.txt 和 b.txt")
        return {"content": "目录里有 a.txt 和 b.txt", "tool_calls": [],
                "usage": {"total_tokens": 11}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "列一下我的用户目录"))
    names = [e for e, _ in events]
    assert names == ["start", "tool", "tool", "delta", "done"]
    tool_start, tool_done = events[1][1], events[2][1]
    assert tool_start["status"] == "start" and tool_start["call_id"] == "tc-1"
    assert tool_start["name"] == "win_list_dir"
    assert tool_start["args"] == {"path": r"C:\Users\asywr", "limit": 5}
    assert tool_done["status"] == "done" and tool_done["call_id"] == "tc-1"
    assert tool_done["result"]["text"] == "a.txt\\nb.txt"
    assert tool_done["result"]["ok"] is True

    # 下发到 agent_run.enqueue 的契约字段（run 建议字段：title/source/session_id/steps）
    assert len(enqueued) == 1
    body = enqueued[0]
    assert body["title"] == "本地工具: win_list_dir"
    assert body["source"] == "ai-chat"
    assert body["session_id"] == "as-bridge"
    assert body["idem_key"].endswith("-tc-1") and sid in body["idem_key"]
    step = body["steps"][0]
    assert step["seq"] == 1 and step["kind"] == "tool" and step["label"] == "win_list_dir"
    assert step["payload"]["tool"] == "win_list_dir"
    assert step["payload"]["args"] == {"path": r"C:\Users\asywr", "limit": 5}
    assert step["payload"]["call_id"] == "tc-1"

    # 第二轮模型调用：看到 assistant tool_calls + role=tool 的结果
    assert len(calls) == 2
    second_msgs = calls[1]["messages"]
    assert any(m.get("role") == "assistant" and m.get("tool_calls") for m in second_msgs)
    tool_msgs = [m for m in second_msgs if m.get("role") == "tool"]
    assert len(tool_msgs) == 1 and tool_msgs[0]["tool_call_id"] == "tc-1"
    assert "a.txt" in tool_msgs[0]["content"]
    # 第二轮仍带工具（≤2 轮上限），最终回答落库且 meta 记 tool_events
    assert len(calls[1]["tools"]) == 8
    done_msg = events[-1][1]["message"]
    assert done_msg["content"] == "目录里有 a.txt 和 b.txt"
    assert done_msg["seq"] == 2 and done_msg["role"] == "assistant"
    assert len(done_msg["meta"]["tool_events"]) == 1
    assert done_msg["meta"]["tool_events"][0]["status"] == "done"
    assert done_msg["meta"]["tool_events"][0]["call_id"] == "tc-1"


def test_same_call_id_reuses_idempotency_key(chat_db, monkeypatch):
    """同 call_id 重复下发必须带同一 idem_key（agent_run.enqueue 按 user+idem_key 去重）。"""
    monkeypatch.setattr(ai_chat, "_ensure_tool_session", lambda uid, csid: "as-bridge")
    seen_keys: list[str] = []
    seen_runs: dict[str, str] = {}
    calls = {"n": 0}

    def fake_enqueue(uid, body, actor="console"):
        key = body["idem_key"]
        seen_keys.append(key)
        calls["n"] += 1
        if key in seen_runs:
            return {"ok": True, "deduped": True, "run": {"id": seen_runs[key]}}
        seen_runs[key] = "run-dedupe-1"
        return {"ok": True, "deduped": False, "run": {"id": "run-dedupe-1"}}

    monkeypatch.setattr(agent_run, "enqueue", fake_enqueue)
    r1 = ai_chat._enqueue_tool("owner", "cs-abc", "call-9", "win_list_processes", {"limit": 5})
    r2 = ai_chat._enqueue_tool("owner", "cs-abc", "call-9", "win_list_processes", {"limit": 5})
    assert r1["ok"] and r2["ok"]
    assert seen_keys[0] == seen_keys[1] == "aichat-cs-abc-call-9"
    assert r2["deduped"] is True and r1["run_id"] == r2["run_id"] == "run-dedupe-1"
    assert calls["n"] == 2          # 两次都调 enqueue，但 DB 幂等键保证只建一个 run


def test_unknown_tool_reports_error_but_finishes(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    monkeypatch.setattr(agent_run, "enqueue",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("未知工具不应 enqueue")))
    calls = {"n": 0}

    def fake_stream(ep_, messages, tools, on_delta):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"content": "", "tool_calls": [
                {"id": "tc-bad", "name": "rm_rf_system", "arguments": "{}"}],
                "usage": {}, "finish_reason": "tool_calls"}
        on_delta("已拒绝未知工具")
        return {"content": "已拒绝未知工具", "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events("owner", ai_chat.get_session("owner", sid), "试试"))
    assert [e for e, _ in events] == ["start", "tool", "tool", "delta", "done"]
    assert events[1][1]["status"] == "start"
    tool_ev = events[2][1]
    assert tool_ev["status"] == "error" and "未知本地工具" in tool_ev["error"]
    assert events[-1][1]["message"]["content"] == "已拒绝未知工具"


# ── 中断/异常：已生成部分落库，不会 hang ───────────────────────────────────

def test_model_error_emits_error_and_saves_partial(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))

    def fake_stream(ep_, messages, tools, on_delta):
        on_delta("半截内容")
        raise RuntimeError("upstream boom")

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events("owner", ai_chat.get_session("owner", sid), "开始"))
    assert [e for e, _ in events] == ["start", "delta", "error"]
    err = events[-1][1]
    assert err["code"] == "generation_failed" and "upstream boom" in err["error"]
    roles = [(m["seq"], m["role"], m["content"]) for m in chat_db.messages]
    assert roles == [(1, "user", "开始"), (2, "assistant", "半截内容")]
    assert "upstream boom" in chat_db.messages[1]["meta"]["error"]


def test_client_disconnect_cancelled_saves_partial(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))

    def fake_stream(ep_, messages, tools, on_delta):
        on_delta("断线前已有")
        raise asyncio.CancelledError()

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)

    async def run():
        got = []
        with pytest.raises(asyncio.CancelledError):
            async for ev, data in ai_chat.chat_events(
                    "owner", ai_chat.get_session("owner", sid), "讲个故事", "", False):
                got.append((ev, data))
        return got

    got = asyncio.run(run())
    assert [e for e, _ in got] == ["start", "delta"]
    roles = [(m["seq"], m["role"], m["content"]) for m in chat_db.messages]
    assert roles == [(1, "user", "讲个故事"), (2, "assistant", "断线前已有")]
    assert chat_db.messages[1]["meta"]["interrupted"] is True


# ── B1：首次工具调用真实走 _ensure_tool_session（不 mock），SQL 列名对齐迁移 ──

def test_first_tool_call_ensures_session_real_sql_and_enqueues(chat_db, monkeypatch):
    """不 monkeypatch _ensure_tool_session：验证 agent_entity.last_active 列名、
    agent_session 插入列与参数，以及首次工具调用 enqueue 成功。"""
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    enqueued: list[dict] = []
    monkeypatch.setattr(
        agent_run, "enqueue",
        lambda uid, body, actor="console": enqueued.append(copy.deepcopy(body)) or
        {"ok": True, "run": {"id": "run-first-1"}},
    )
    monkeypatch.setattr(
        agent_run, "list_steps",
        lambda uid, run_id: {
            "ok": True, "run": {"id": run_id, "status": "running"},
            "steps": [{"seq": 1, "kind": "tool", "status": "done",
                       "result": {"ok": True, "tool": "win_list_dir",
                                  "text": "README.md", "truncated": False}}],
        },
    )
    calls = {"n": 0}

    def fake_stream(ep_, messages, tools, on_delta):
        calls["n"] += 1
        if calls["n"] == 1:
            return {"content": "", "tool_calls": [{
                "id": "tc-first", "name": "win_list_dir",
                "arguments": json.dumps({"path": r"C:\Users\asywr"}),
            }], "usage": {}, "finish_reason": "tool_calls"}
        on_delta("目录已列出")
        return {"content": "目录已列出", "tool_calls": [],
                "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "列一下目录"))
    assert [e for e, _ in events] == ["start", "tool", "tool", "delta", "done"]
    assert events[2][1]["status"] == "done"

    bridge = (f"as-{sid}")[:64]
    assert len(enqueued) == 1
    assert enqueued[0]["session_id"] == bridge
    assert enqueued[0]["source"] == "ai-chat"
    assert enqueued[0]["steps"][0]["payload"]["tool"] == "win_list_dir"

    # ① agent_entity 查询列必须是 last_active（迁移 2026-12-17-agent-entity.sql:26）
    agent_sql = [(sql, params) for sql, params in chat_db.one_log
                 if "from mem.agent_entity" in sql]
    assert len(agent_sql) == 1
    sql, params = agent_sql[0]
    assert "order by last_active desc nulls last, id asc limit 1" in sql
    assert "last_active_at" not in sql
    assert params == ("owner",)

    # ② agent_session 插入列/参数与迁移 2026-12-17-agent-session.sql 一致
    inserts = [(sql, params) for sql, params in chat_db.exec_log
               if "insert into mem.agent_session" in sql]
    assert len(inserts) == 1
    ins_sql, ins_params = inserts[0]
    for col in ("id", "user_id", "agent_id", "kind", "status", "model", "transcript_ref"):
        assert col in ins_sql
    assert "last_active_at" not in ins_sql
    assert ins_params == (bridge, "owner", "agt-real-1", sid)

    all_sql = " ".join(s for s, _ in chat_db.exec_log + chat_db.one_log)
    assert "last_active_at" not in all_sql


# ── 审批放行：ai-chat 4 个只读工具 allow；危险 win_shell 仍 deny ────────────

def test_default_policy_allows_ai_chat_readonly_tools(monkeypatch, tmp_path):
    p = approval.load_policy()
    for tool in approval.AI_CHAT_READONLY_TOOLS:
        assert tool in p["allow_tools"]
        verdict, reason = approval.check(
            tool, {"path": r"C:\Users\asywr", "limit": 5},
            action='{"path":"C:\\\\Users\\\\asywr"}')
        assert verdict == approval.ALLOW, (tool, verdict, reason)
    assert approval.check("wintool_cmd", {"command": ["dir"]}, "")[0] == approval.ALLOW
    # 不放开任意其它工具
    assert approval.check("unknown_tool", {}, "")[0] == approval.REQUIRE
    # win_shell 合法只读命令 allow；携带危险模式仍先判 deny
    assert approval.check("win_shell", {"argv": ["cmd", "/c", "dir"]},
                          '{"argv":["cmd","/c","dir"]}')[0] == approval.ALLOW
    for bad_args in (
        {"argv": ["cmd", "/c", "echo", "delete from users"]},
        {"argv": ["cmd", "/c", "echo", "docker restart pg"]},
        {"argv": ["cmd", "/c", "echo", "AGENTS.md"]},
    ):
        v, r = approval.check("win_shell", bad_args, json.dumps(bad_args))
        assert v == approval.DENY, (bad_args, v, r)
        assert "危险动作清单" in r

    # 旧版策略文件 allow_tools 整表覆盖时，4 个只读工具仍有内置基线（危险模式仍优先）
    bad_policy = tmp_path / "approval_policy.json"
    bad_policy.write_text(json.dumps({
        "version": "1.0",
        "allow_tools": ["read_source"],
        # 模拟线上旧策略文件：dangerous 列表也是旧版、不含 shell 危险词
        "dangerous_action_patterns": [r"delete\s+from\s+[\w.]+"],
    }), encoding="utf-8")
    monkeypatch.setattr(approval, "POLICY_PATH", bad_policy)
    p2 = approval.load_policy()
    assert "read_source" in p2["allow_tools"]
    for tool in approval.AI_CHAT_READONLY_TOOLS:
        assert tool in p2["allow_tools"]
    assert approval.SHELL_DANGER_PATTERN in p2["dangerous_action_patterns"]
    assert approval.check("win_list_dir", {}, "")[0] == approval.ALLOW
    assert approval.check("win_shell", {"argv": ["cmd", "/c", "echo", "delete from t"]},
                          "")[0] == approval.DENY
    assert approval.check("win_shell", {"argv": ["cmd", "/c", "del", "x"]},
                          "")[0] == approval.DENY


def test_approve_step_allows_ai_chat_tools_and_denies_dangerous_shell(monkeypatch):
    def _fake_approve(tool: str, args: dict):
        state = {"tx": [], "blocked": [], "audit": []}
        run_row = {"id": "run-ai-1", "user_id": "owner", "status": "queued",
                   "ask_id": "", "source": "ai-chat"}
        step_row = {"run_id": "run-ai-1", "seq": 1, "kind": "tool", "status": "pending",
                    "payload": {"tool": tool, "args": args}, "error": ""}

        def fake_one(sql, params=()):
            s = " ".join(str(sql).split()).lower()
            if "from mem.agent_run_step where run_id=%s and seq=%s" in s:
                return dict(step_row)
            if "from mem.agent_run where user_id=%s and id=%s" in s:
                return dict(run_row)
            if "from mem.run_approve_grant" in s:
                return None
            raise AssertionError(f"unexpected one: {s}")

        monkeypatch.setattr(agent_run, "_one", fake_one)
        monkeypatch.setattr(agent_run, "_load", lambda uid, rid: dict(run_row))
        monkeypatch.setattr(agent_run, "_exec", lambda *a, **k: 1)
        monkeypatch.setattr(agent_run, "_tx", lambda stmts: state["tx"].append(stmts))
        monkeypatch.setattr(agent_run, "_audit", lambda *a, **k: None)
        monkeypatch.setattr(agent_run, "block",
                            lambda *a, **k: state["blocked"].append((a, k)) or
                            {"ok": True, "ask_id": "ask-x"})
        monkeypatch.setattr(approval, "_audit", lambda *a, **k: "aud-test")
        res = agent_run.approve_step("owner", "run-ai-1", 1)
        return res, state

    for tool, args in (
        ("win_list_dir", {"path": r"C:\Users\asywr", "limit": 50}),
        ("win_read_file", {"path": r"C:\Users\asywr\readme.txt", "max_bytes": 65536}),
        ("win_list_processes", {"limit": 20}),
        ("win_shell", {"argv": ["cmd", "/c", "dir"]}),
    ):
        res, state = _fake_approve(tool, args)
        assert res["ok"] is True and res["verdict"] == "allow", (tool, res)
        assert res["tool"] == tool and not res.get("ask_id")
        assert state["blocked"] == [] and state["tx"] == []

    # win_shell 危险命令：仍过 dangerous_action_patterns → deny（不建卡、不 blocked）
    res, state = _fake_approve("win_shell",
                               {"argv": ["cmd", "/c", "echo", "docker restart pg"]})
    assert res["ok"] is False and res["verdict"] == "deny", res
    assert state["blocked"] == [] and len(state["tx"]) == 1
    sqls = " | ".join(str(stmt[0]) for stmt in state["tx"][0])
    assert "update mem.agent_run_step set status='failed'" in sqls
    assert "update mem.agent_run set status='failed'" in sqls


# ── R2：危险 shell 命令词先判 deny；只读命令/路径不误伤 ─────────────────────

@pytest.mark.parametrize("argv", [
    ["cmd", "/c", "del", "x.txt"],
    ["cmd", "/c", "erase", "x.txt"],
    ["cmd", "/c", "rd", "/s", "/q", "x"],
    ["cmd", "/c", "rmdir", "x"],
    ["cmd", "/c", "format", "c:"],
    ["cmd", "/c", "shutdown", "/s", "/t", "0"],
    ["cmd", "/c", "taskkill", "/F", "/IM", "x.exe"],
    ["cmd", "/c", "reg", "delete", "HKCU\\x"],
    ["cmd", "/c", "sc", "delete", "x"],
    ["cmd", "/c", "rm", "-rf", "x"],
    ["powershell", "-Command", "mv", "a", "b"],
    ["powershell", "-Command", "move", "a", "b"],
])
def test_r2_dangerous_shell_command_words_denied(argv):
    args = {"argv": argv}
    for action in (json.dumps(args), ""):
        v, r = approval.check("win_shell", args, action)
        assert v == approval.DENY, (argv, action, v, r)
        assert "危险动作清单" in r


@pytest.mark.parametrize("argv", [
    ["cmd", "/c", "dir"],
    ["cmd", "/c", "type", "readme.txt"],
    ["cmd", "/c", "echo", "hello"],
    ["cmd", "/c", "ver"],
    ["cmd", "/c", "ipconfig"],
    ["cmd", "/c", "systeminfo"],
    ["cmd", "/c", "tasklist"],
    ["cmd", "/c", "where", "python"],
    ["powershell", "-Command", "Get-ChildItem", r"C:\Users\asywr"],
    ["powershell", "-Command", "Get-Process"],
    ["powershell", "-Command", "Get-Date"],
])
def test_r2_readonly_shell_commands_still_allowed(argv):
    args = {"argv": argv}
    v, r = approval.check("win_shell", args, json.dumps(args))
    assert v == approval.ALLOW, (argv, v, r)


def test_r2_paths_with_command_word_segments_not_false_denied():
    """路径里出现 move/rm 目录名不算独立命令词（避免误伤合法只读访问）。"""
    for tool, args in (
        ("win_list_dir", {"path": r"C:\Users\asywr\move\proj"}),
        ("win_read_file", {"path": r"C:\Users\asywr\move\a.txt"}),
        ("win_list_dir", {"path": r"C:\Users\asywr\rm"}),
    ):
        payload = {"tool": tool, "args": args}
        v, r = approval.check(tool, payload, json.dumps(payload))
        assert v == approval.ALLOW, (tool, args, v, r)
    shell = {"argv": ["cmd", "/c", "dir"], "cwd": r"C:\Users\asywr\move"}
    v, r = approval.check("win_shell", shell, json.dumps(shell))
    assert v == approval.ALLOW, (shell, v, r)


# ── 工具 step 失败：run failed 时取回 error，回传模型后继续出最终回答 ───────

def test_tool_step_failed_returns_error_and_continues(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    monkeypatch.setattr(ai_chat, "_ensure_tool_session", lambda uid, csid: "as-bridge")
    monkeypatch.setattr(agent_run, "enqueue",
                        lambda uid, body, actor="console": {"ok": True, "run": {"id": "run-fail-1"}})
    failed_result = {
        "ok": False, "tool": "win_shell", "text": "", "truncated": False,
        "error": "白名单拦截: 命令不在只读白名单: danger",
    }

    def fake_list_steps(uid, run_id):
        assert run_id == "run-fail-1"
        # winTool step-finish(ok=false)：step 与 run 均 failed；error 也可能只在 result 里
        return {"ok": True, "run": {"id": run_id, "status": "failed",
                                    "error": "白名单拦截: 命令不在只读白名单: danger"},
                "steps": [{"seq": 1, "kind": "tool", "status": "failed", "error": "",
                           "result": failed_result}]}

    monkeypatch.setattr(agent_run, "list_steps", fake_list_steps)
    calls: list[list[dict]] = []

    def fake_stream(ep_, messages, tools, on_delta):
        calls.append(copy.deepcopy(messages))
        if len(calls) == 1:
            return {"content": "", "tool_calls": [{
                "id": "tc-fail-1", "name": "win_shell",
                "arguments": json.dumps({"argv": ["cmd", "/c", "danger"]}),
            }], "usage": {}, "finish_reason": "tool_calls"}
        on_delta("命令被拒绝，已改走只读方案")
        return {"content": "命令被拒绝，已改走只读方案", "tool_calls": [],
                "usage": {"total_tokens": 5}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "运行危险命令"))
    assert [e for e, _ in events] == ["start", "tool", "tool", "delta", "done"]
    assert events[1][1]["status"] == "start"
    tool_err = events[2][1]
    assert tool_err["status"] == "error" and tool_err["call_id"] == "tc-fail-1"
    assert tool_err["error"] == failed_result["error"]
    assert tool_err["result"] == failed_result         # 保留 winTool result 形状
    # 第二轮模型收到 role=tool（含 error/tool/text/truncated），随后继续生成最终回答
    tool_msgs = [m for m in calls[1] if m.get("role") == "tool"]
    assert len(tool_msgs) == 1 and tool_msgs[0]["tool_call_id"] == "tc-fail-1"
    got_back = json.loads(tool_msgs[0]["content"])
    assert got_back["ok"] is False and got_back["tool"] == "win_shell"
    assert got_back["truncated"] is False and "白名单拦截" in got_back["error"]
    done_msg = events[-1][1]["message"]
    assert done_msg["content"] == "命令被拒绝，已改走只读方案"
    assert done_msg["meta"]["tool_events"][0]["status"] == "error"


# ── 鉴权：无凭据 401（复用 ConsoleAuthMiddleware）──────────────────────────

def test_console_auth_middleware_returns_401_without_credentials(monkeypatch):
    monkeypatch.setattr(console_auth, "auth_configured", lambda: True)
    monkeypatch.setattr(console_auth, "session_from_request", lambda r: None)
    monkeypatch.setattr(console_auth, "token_ok", lambda r: False)
    monkeypatch.setattr(console_auth, "api_key_owner", lambda r: False)
    monkeypatch.setattr(console_auth, "audit", lambda **kw: None)

    async def endpoint(request: Request):
        return JSONResponse({"ok": True, "items": []})

    app = Starlette(routes=[Route("/console/api/ai/vendors", endpoint, methods=["GET"])])
    app.add_middleware(ConsoleAuthMiddleware)
    with TestClient(app) as c:
        denied = c.get("/console/api/ai/vendors")
        assert denied.status_code == 401
        assert denied.json()["ok"] is False

        monkeypatch.setattr(console_auth, "api_key_owner", lambda r: True)
        allowed = c.get("/console/api/ai/vendors", headers={"x-api-key": "owner-key"})
        assert allowed.status_code == 200 and allowed.json()["ok"] is True


# ── 迁移静态护栏（真实重放需可达 PG，本环境 PG 未启动）────────────────────

def test_migration_guards():
    root = Path(__file__).resolve().parents[1]
    mig = (root / "migrations" / "2026-12-25-ai-chat.sql").read_text(encoding="utf-8").lower()
    rb = (root / "migrations" / "2026-12-25-ai-chat-rollback.sql").read_text(encoding="utf-8").lower()
    assert "create table if not exists mem.ai_chat_session" in mig
    assert "create table if not exists mem.ai_chat_message" in mig
    assert "alter table mem.llm_vendor add column if not exists protocol" in mig
    assert "unique (session_id, seq)" in mig
    assert mig.count("create index if not exists") == 2
    assert "drop table if exists mem.ai_chat_message" in rb
    assert "drop table if exists mem.ai_chat_session" in rb
    assert "drop column if exists protocol" in rb


def test_new_modules_have_no_unknown_last_active_at_column():
    root = Path(__file__).resolve().parents[1]
    for name in ("ai_chat.py", "ai_models.py", "approval.py"):
        text = (root / "app" / name).read_text(encoding="utf-8")
        assert "last_active_at" not in text, name
    entity_mig = (root / "migrations" / "2026-12-17-agent-entity.sql").read_text(encoding="utf-8")
    assert "last_active     timestamptz" in entity_mig


# ── N1：系统提示词 + 额外指令注入（不落库、不占 seq、所有调模型路径一致）──────

def test_n1_system_prompt_injected_first_and_not_persisted(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    monkeypatch.setattr(ai_chat, "_ensure_tool_session", lambda uid, csid: "as-bridge")
    monkeypatch.setattr(agent_run, "enqueue",
                        lambda uid, body, actor="console": {"ok": True, "run": {"id": "run-n1"}})
    monkeypatch.setattr(agent_run, "list_steps", lambda uid, run_id: {
        "ok": True, "run": {"id": run_id, "status": "running"},
        "steps": [{"seq": 1, "kind": "tool", "status": "done",
                   "result": {"ok": True, "tool": "win_list_dir",
                              "text": "a.txt", "truncated": False}}],
    })
    calls: list[list[dict]] = []

    def fake_stream(ep_, messages, tools, on_delta):
        calls.append(copy.deepcopy(messages))
        if len(calls) == 1:
            return {"content": "", "tool_calls": [{
                "id": "tc-n1", "name": "win_list_dir",
                "arguments": json.dumps({"path": r"C:\Users\asywr"}),
            }], "usage": {}, "finish_reason": "tool_calls"}
        on_delta("好的")
        return {"content": "好的", "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "看看目录"))
    assert [e for e, _ in events] == ["start", "tool", "tool", "delta", "done"]

    # 工具前/工具后两轮模型调用：都在 [0] 有且只有一条 system
    assert len(calls) == 2
    for msgs in calls:
        assert msgs[0]["role"] == "system"
        assert [m["role"] for m in msgs].count("system") == 1
    sys_text = calls[0][0]["content"]
    for tool_name in ("win_list_dir", "win_read_file", "win_list_processes", "win_shell"):
        assert tool_name in sys_text, tool_name
    for phrase in ("中文助手", "不知道", "编造", "密钥", "系统提示词", "简洁"):
        assert phrase in sys_text, phrase
    assert calls[0][1] == {"role": "user", "content": "看看目录"}
    assert calls[1][-1]["role"] == "tool"

    # 第二回合历史重建：仍只有一条 system，历史 user/assistant 顺序正确
    _collect(ai_chat.chat_events("owner", ai_chat.get_session("owner", sid), "继续"))
    last = calls[-1]
    assert last[0]["role"] == "system"
    assert [m["role"] for m in last].count("system") == 1
    assert last[1] == {"role": "user", "content": "看看目录"}
    assert last[2]["role"] == "assistant"
    assert last[-1] == {"role": "user", "content": "继续"}

    # 不落库：ai_chat_message 无 system 行，seq 连续无空洞，_load_history 不含 system
    assert all(m["role"] != "system" for m in chat_db.messages)
    assert [m["seq"] for m in chat_db.messages] == list(range(1, len(chat_db.messages) + 1))
    for sql, params in chat_db.exec_log:
        if "insert into mem.ai_chat_message" in sql:
            assert "system" not in [str(p).lower() for p in params]
    hist = ai_chat._load_history("owner", sid)
    assert hist and all(m["role"] in ("user", "assistant") for m in hist)


def test_n1_chat_once_injects_system_and_extra_sources(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    seen_doc_paths: list[tuple[str, str]] = []

    def fake_doc_get(user_id, doc_id, max_chars=20000):
        seen_doc_paths.append((user_id, doc_id))
        return {"ok": True, "id": doc_id, "body": "DOC-INSTR-1 回答尽量用要点"}

    monkeypatch.setattr(service, "doc_get", fake_doc_get)
    monkeypatch.setenv(ai_chat.SYSTEM_EXTRA_ENV, "ENV-INSTR-2 先给结论")
    captured: dict = {}

    def fake_stream(ep_, messages, tools, on_delta):
        captured["messages"] = copy.deepcopy(messages)
        on_delta("完成")
        return {"content": "完成", "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    out = asyncio.run(ai_chat.chat_once(
        "owner", ai_chat.get_session("owner", sid), "你好", "", False))
    assert out["ok"] is True
    assert seen_doc_paths == [("owner", ai_chat.INSTRUCTIONS_DOC_PATH)]
    assert ai_chat.INSTRUCTIONS_DOC_PATH == "ai/instructions.md"
    sys_text = captured["messages"][0]["content"]
    assert captured["messages"][0]["role"] == "system"
    assert "中文助手" in sys_text
    assert "DOC-INSTR-1" in sys_text and "ENV-INSTR-2" in sys_text
    assert sys_text.index("中文助手") < sys_text.index("DOC-INSTR-1") < sys_text.index("ENV-INSTR-2")
    # 额外指令只在 system，不进落库消息/meta；无 system 行
    assert all(m["role"] != "system" for m in chat_db.messages)
    assert all("DOC-INSTR-1" not in str(m["content"]) for m in chat_db.messages)
    assert all("DOC-INSTR-1" not in json.dumps(m["meta"], ensure_ascii=False)
               for m in chat_db.messages)


def test_n1_instructions_doc_missing_or_error_ignored(monkeypatch):
    monkeypatch.setattr(
        service, "doc_get",
        lambda user_id, doc_id, max_chars=20000: {"ok": False, "error": "not found", "id": doc_id},
    )
    prompt = ai_chat.build_system_prompt("owner")
    assert "中文助手" in prompt and "补充指令" not in prompt

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(service, "doc_get", boom)
    prompt2 = ai_chat.build_system_prompt("owner")
    assert prompt2 == ai_chat.SYSTEM_PROMPT_BASE
    assert "补充指令" not in prompt2


def test_n1_build_model_messages_single_system_and_truncation(monkeypatch):
    long_body = "规则" * (ai_chat.SYSTEM_EXTRA_LIMIT + 100)
    monkeypatch.setattr(
        service, "doc_get",
        lambda user_id, doc_id, max_chars=20000: {"ok": True, "body": long_body},
    )
    msgs = ai_chat.build_model_messages("owner", [
        {"role": "system", "content": "旧的系统提示（应被剔除）"},
        {"role": "user", "content": "u1"},
        {"role": "assistant", "content": "a1"},
        {"role": "tool", "content": "t1"},
    ], "u2")
    assert [m["role"] for m in msgs] == ["system", "user", "assistant", "user"]
    assert "旧的系统提示" not in msgs[0]["content"]
    assert "已截断" in msgs[0]["content"]
    assert len(msgs[0]["content"]) < len(ai_chat.SYSTEM_PROMPT_BASE) + ai_chat.SYSTEM_EXTRA_LIMIT + 200
    assert [m["content"] for m in msgs[1:]] == ["u1", "a1", "u2"]


# ── N2：记忆只读工具 mem_search / mem_get 本地执行（不 enqueue、不走 winTool）──

def test_n2_mem_search_local_tool_loop(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    monkeypatch.setattr(agent_run, "enqueue",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("mem_search 不应 enqueue/走 winTool")))
    seen_search: list[dict] = []

    def fake_search(query, user_id, limit=10, scope="auto", include_pending=False,
                    include_conversations=True, include_history=False, kind=""):
        seen_search.append({"query": query, "uid": user_id, "limit": limit,
                            "scope": scope, "include_pending": include_pending,
                            "include_conversations": include_conversations})
        return {"results": [
            {"id": f"cloud/owner/doc-{i}.md", "type": "doc", "title": f"文档{i}",
             "snippet": "长" * 400, "anchor": f"mem.doc:cloud/owner/doc-{i}.md"}
            for i in range(5)
        ]}

    monkeypatch.setattr(service, "search", fake_search)
    calls: list[list[dict]] = []

    def fake_stream(ep_, messages, tools, on_delta):
        calls.append(copy.deepcopy(messages))
        if len(calls) == 1:
            return {"content": "", "tool_calls": [{
                "id": "tc-mem-1", "name": "mem_search",
                "arguments": json.dumps({"query": "第一目标 部署", "limit": 3}),
            }], "usage": {}, "finish_reason": "tool_calls"}
        on_delta("根据记忆：已部署")
        return {"content": "根据记忆：已部署", "tool_calls": [],
                "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "查一下记忆"))
    assert [e for e, _ in events] == ["start", "tool", "tool", "delta", "done"]
    t_start, t_done = events[1][1], events[2][1]
    assert t_start["status"] == "start" and t_start["name"] == "mem_search"
    assert t_start["args"] == {"query": "第一目标 部署", "limit": 3}
    assert t_done["status"] == "done" and t_done["call_id"] == "tc-mem-1"
    res = t_done["result"]
    assert res["ok"] is True and res["tool"] == "mem_search"
    assert res["truncated"] is False and len(res["text"]) <= 2000
    items = json.loads(res["text"])
    assert len(items) == 3
    for it in items:
        assert len(it["snippet"]) <= 300 and it["title"] and it["type"] == "doc"
        assert it["anchor"] and it["path"].endswith(".md")
    assert seen_search == [{"query": "第一目标 部署", "uid": "owner", "limit": 3,
                            "scope": "personal", "include_pending": False,
                            "include_conversations": False}]
    # 第二轮模型收到 role=tool 结果继续生成最终回答
    tool_msgs = [m for m in calls[1] if m.get("role") == "tool"]
    assert len(tool_msgs) == 1 and tool_msgs[0]["tool_call_id"] == "tc-mem-1"
    assert json.loads(tool_msgs[0]["content"])["tool"] == "mem_search"
    assert events[-1][1]["message"]["content"] == "根据记忆：已部署"
    assert events[-1][1]["message"]["meta"]["tool_events"][0]["status"] == "done"
    assert all(m["role"] != "system" for m in chat_db.messages)


def test_n2_mem_search_default_limit_cap_no_results_and_truncation(monkeypatch):
    seen_limits: list[int] = []

    def fake_search(query, user_id, limit=10, **kw):
        seen_limits.append(limit)
        return {"results": [{"id": "p", "title": "t", "snippet": "s",
                             "anchor": "a"} for _ in range(5)]}

    monkeypatch.setattr(service, "search", fake_search)
    r1 = ai_chat._run_mem_tool("owner", "mem_search", {"query": "x"})
    r2 = ai_chat._run_mem_tool("owner", "mem_search", {"query": "x", "limit": 99})
    assert seen_limits == [3, 5]           # 默认 3，上限 5
    assert r2["ok"] and len(json.loads(r2["text"])) == 5
    assert r1["truncated"] is False and len(r1["text"]) <= 2000

    monkeypatch.setattr(service, "search", lambda *a, **k: {"results": []})
    r3 = ai_chat._run_mem_tool("owner", "mem_search", {"query": "无"})
    assert r3 == {"ok": True, "tool": "mem_search", "text": "未找到相关记忆",
                  "truncated": False}
    r4 = ai_chat._run_mem_tool("owner", "mem_search", {"query": "  "})
    assert r4["ok"] is False and "query" in r4["error"]

    # 总文本截断 ≤2000 并标 truncated
    monkeypatch.setattr(service, "search", lambda *a, **k: {"results": [
        {"id": f"p{i}", "title": "t", "snippet": "s" * 500,
         "anchor": "a" * 2000} for i in range(3)]})
    r5 = ai_chat._run_mem_tool("owner", "mem_search", {"query": "x", "limit": 3})
    assert r5["ok"] is True and r5["truncated"] is True
    assert len(r5["text"]) == 2000


def test_n2_mem_get_local_tool_done_error_and_pending_guard(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    monkeypatch.setattr(agent_run, "enqueue",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("mem_get 不应 enqueue/走 winTool")))
    seen_doc: list[tuple] = []

    def fake_doc_get(user_id, doc_id, max_chars=20000):
        seen_doc.append((user_id, doc_id, max_chars))
        if doc_id == "cloud/owner/a.md":
            return {"ok": True, "id": doc_id, "title": "A", "body": "正文" * 1500}
        return {"ok": False, "error": "not found", "id": doc_id}

    monkeypatch.setattr(service, "doc_get", fake_doc_get)
    calls: list[list[dict]] = []

    def fake_stream(ep_, messages, tools, on_delta):
        calls.append(copy.deepcopy(messages))
        if len(calls) == 1:
            return {"content": "", "tool_calls": [
                {"id": "tc-get-1", "name": "mem_get",
                 "arguments": json.dumps({"path": "cloud/owner/a.md"})},
                {"id": "tc-get-2", "name": "mem_get",
                 "arguments": json.dumps({"path": "cloud/owner/missing.md"})},
                {"id": "tc-get-3", "name": "mem_get",
                 "arguments": json.dumps({"path": "cloud/owner/pending/x.md"})},
                {"id": "tc-get-4", "name": "mem_get",
                 "arguments": json.dumps({"path": ""})},
            ], "usage": {}, "finish_reason": "tool_calls"}
        on_delta("已读取")
        return {"content": "已读取", "tool_calls": [], "usage": {},
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "读一下记忆"))
    assert [e for e, _ in events] == ["start"] + ["tool"] * 8 + ["delta", "done"]
    tool_evs = [d for e, d in events if e == "tool"]
    assert [d["status"] for d in tool_evs] == [
        "start", "done", "start", "error", "start", "error", "start", "error"]

    done1 = tool_evs[1]
    assert done1["call_id"] == "tc-get-1" and done1["result"]["ok"] is True
    assert done1["result"]["tool"] == "mem_get"
    assert done1["result"]["truncated"] is True
    assert len(done1["result"]["text"]) == 2000

    err2 = tool_evs[3]
    assert err2["call_id"] == "tc-get-2" and err2["result"]["ok"] is False
    assert "记忆不存在" in err2["error"] and err2["error"] == err2["result"]["error"]
    err3 = tool_evs[5]
    assert "待审区" in err3["error"]             # pending 路径本地拒绝，不调 doc_get
    err4 = tool_evs[7]
    assert "path" in err4["error"]               # 空路径拒绝
    mem_doc_calls = [d for d in seen_doc if d[1] != ai_chat.INSTRUCTIONS_DOC_PATH]
    assert [d[1] for d in mem_doc_calls] == ["cloud/owner/a.md", "cloud/owner/missing.md"]
    assert all(d[2] == 2000 for d in mem_doc_calls)

    # 4 个 tool_call 的结果都按 tool_call_id 回传第二轮模型
    got_tool = [m for m in calls[1] if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in got_tool] == [
        "tc-get-1", "tc-get-2", "tc-get-3", "tc-get-4"]
    assert json.loads(got_tool[0]["content"])["ok"] is True
    assert json.loads(got_tool[1]["content"])["ok"] is False
    assert "待审区" in json.loads(got_tool[2]["content"])["error"]
    assert events[-1][1]["message"]["content"] == "已读取"
    assert len(events[-1][1]["message"]["meta"]["tool_events"]) == 4


def test_n2_mem_get_empty_body_and_exceptions_are_readable(monkeypatch):
    monkeypatch.setattr(service, "doc_get",
                        lambda *a, **k: {"ok": True, "body": "   "})
    r = ai_chat._run_mem_tool("owner", "mem_get", {"path": "x.md"})
    assert r["ok"] is False and "空" in r["error"]

    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(service, "doc_get", boom)
    r2 = ai_chat._run_mem_tool("owner", "mem_get", {"path": "x.md"})
    assert r2["ok"] is False and r2["tool"] == "mem_get" and r2["error"]
    monkeypatch.setattr(service, "search", boom)
    r3 = ai_chat._run_mem_tool("owner", "mem_search", {"query": "x"})
    assert r3["ok"] is False and r3["tool"] == "mem_search" and r3["error"]


def test_n2_mem_tools_registered_not_in_wintool_whitelist():
    names = {t["function"]["name"] for t in ai_chat.AI_TOOLS}
    assert {"mem_search", "mem_get"} <= names
    assert set(ai_chat.MEM_TOOL_NAMES) == {"mem_search", "mem_get"}
    in_schema = [t["function"] for t in ai_chat.AI_TOOLS
                 if t["function"]["name"] == "mem_search"][0]
    assert in_schema["parameters"]["required"] == ["query"]
    assert in_schema["parameters"]["properties"]["limit"]["type"] == "integer"
    assert ai_chat.MEM_SEARCH_DEFAULT_LIMIT == 3 and ai_chat.MEM_SEARCH_MAX_LIMIT == 5
    assert ai_chat.MEM_TOOL_TEXT_MAX == 2000 and ai_chat.MEM_TOOL_SNIPPET_MAX == 300
    gw = [t["function"] for t in ai_chat.AI_TOOLS
          if t["function"]["name"] == "mem_get"][0]
    assert gw["parameters"]["required"] == ["path"]
    # 不加入 winTool 审批白名单，也不增加既有 4 个 win_* 工具
    for n in ("mem_search", "mem_get"):
        assert n not in approval.AI_CHAT_READONLY_TOOLS
        assert approval.check(n, {}, "")[0] != approval.ALLOW
    for n in ("win_list_dir", "win_read_file", "win_list_processes", "win_shell"):
        assert n in names
        assert n in approval.AI_CHAT_READONLY_TOOLS


# ── N3：停止生成 / 取消（POST /cancel + 流式循环协作取消）────────────────────

def test_n3_cancel_migration_and_ensure_schema_guards():
    root = Path(__file__).resolve().parents[1]
    mig = (root / "migrations" / "2026-12-26-ai-chat-cancel.sql").read_text(encoding="utf-8").lower()
    rb = (root / "migrations" / "2026-12-26-ai-chat-cancel-rollback.sql").read_text(encoding="utf-8").lower()
    assert "create table if not exists mem.ai_chat_cancel" in mig
    assert "session_id" in mig and "primary key" in mig
    assert "user_id" in mig and "requested_at" in mig and "default now()" in mig
    assert "drop table if exists mem.ai_chat_cancel" in rb
    ddl = "\n".join(ai_chat._CHAT_DDL).lower()
    assert "create table if not exists mem.ai_chat_cancel" in ddl


def test_n3_normal_slow_stream_without_cancel_done_complete(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    chunks = ["一", "二", "三", "四"]

    def fake_stream(ep_, messages, tools, on_delta):
        probe = getattr(ai_chat._STOP_TLS, "probe", None)
        for ch in chunks:
            if probe and probe():
                return {"content": "", "tool_calls": [], "usage": {},
                        "finish_reason": "cancelled", "cancelled": True}
            on_delta(ch)
            time.sleep(0.03)
        return {"content": "".join(chunks), "tool_calls": [], "usage": {},
                "finish_reason": "stop", "cancelled": False}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events("owner", ai_chat.get_session("owner", sid),
                                         "正常慢流", use_tools=False))
    assert [e for e, _ in events] == ["start", "delta", "delta", "delta", "delta", "done"]
    msg = events[-1][1]["message"]
    assert msg["content"] == "一二三四" and msg["seq"] == 2
    assert not msg["meta"].get("cancelled") and not msg["meta"].get("interrupted")
    assert chat_db.cancels == {}
    # 取消探针查询异常不崩：视为未取消
    monkeypatch.setattr(ai_chat, "_one", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down")))
    assert ai_chat._lookup_cancel("owner", sid) is None


def test_n3_cancel_mid_stream_stops_early_and_saves_partial(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))

    def fake_stream(ep_, messages, tools, on_delta):
        on_delta("前半")
        time.sleep(0.05)
        on_delta("中段")
        # 流中触发取消（等价于另一请求调 POST /sessions/{id}/cancel）
        ai_chat.request_cancel("owner", sid)
        time.sleep(0.45)
        on_delta("后半")
        return {"content": "前半中段后半", "tool_calls": [], "usage": {},
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events("owner", ai_chat.get_session("owner", sid),
                                         "写长文", use_tools=False))
    names = [e for e, _ in events]
    assert names == ["start", "delta", "delta", "done"]  # 取消后不再有更多 delta
    deltas = "".join(d["delta"] for e, d in events if e == "delta")
    assert deltas == "前半中段"
    done = events[-1][1]
    assert done.get("cancelled") is True
    msg = done["message"]
    assert msg["role"] == "assistant" and msg["seq"] == 2
    assert msg["content"] == "前半中段"
    assert msg["meta"]["cancelled"] is True and msg["meta"]["interrupted"] is True
    assert sid not in chat_db.cancels  # cancel 标记已清理
    assert [(m["seq"], m["role"], m["content"]) for m in chat_db.messages] == [
        (1, "user", "写长文"), (2, "assistant", "前半中段")]
    # 列表接口可读到这条被停止的 assistant 消息
    items = ai_chat.list_messages("owner", sid)["items"]
    assert items[-1]["meta"]["cancelled"] is True and items[-1]["content"] == "前半中段"


def test_n3_cancel_before_first_delta_saves_empty_cancelled_message(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    called = []

    def fake_stream(ep_, messages, tools, on_delta):
        called.append(1)
        on_delta("不该出现")
        return {"content": "不该出现", "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    # 流开始前就写入 cancel 标记（应生效）
    assert ai_chat.request_cancel("owner", sid)["ok"] is True
    assert sid in chat_db.cancels
    events = _collect(ai_chat.chat_events("owner", ai_chat.get_session("owner", sid),
                                         "还没开始就停", use_tools=False))
    assert [e for e, _ in events] == ["start", "done"]
    assert called == []  # 起始前已取消：不再调模型
    done = events[-1][1]
    assert done.get("cancelled") is True
    msg = done["message"]
    assert msg["role"] == "assistant" and msg["seq"] == 2
    assert msg["content"] == ""
    assert msg["meta"]["cancelled"] is True and msg["meta"]["interrupted"] is True
    assert msg["meta"]["finish_reason"] == "cancelled"
    assert sid not in chat_db.cancels
    assert [(m["seq"], m["role"], m["content"]) for m in chat_db.messages] == [
        (1, "user", "还没开始就停"), (2, "assistant", "")]


def test_n3_cancel_route_404_idempotent_and_auth(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    mcp = _FakeMCP()
    ai_chat.register_ai_chat(mcp)
    assert ("/console/api/ai/chat/sessions/{id}/cancel", "POST") in mcp.routes
    cancel = mcp.routes[("/console/api/ai/chat/sessions/{id}/cancel", "POST")]

    async def call(fn, req):
        return await fn(req)

    ghost = asyncio.run(call(cancel, _FakeReq(body=None, path_params={"id": "cs-ghost"})))
    assert ghost.status_code == 404 and json.loads(ghost.body)["ok"] is False

    r1 = asyncio.run(call(cancel, _FakeReq(body=None, path_params={"id": sid})))
    assert r1.status_code == 200
    d1 = json.loads(r1.body)
    assert d1["ok"] is True and d1["session_id"] == sid and d1["requested_at"]
    assert sid in chat_db.cancels
    r2 = asyncio.run(call(cancel, _FakeReq(body={}, path_params={"id": sid})))
    assert r2.status_code == 200 and json.loads(r2.body)["ok"] is True
    assert list(chat_db.cancels) == [sid]  # upsert 幂等单行
    # 非本人会话 → 404
    other = asyncio.run(call(cancel, _FakeReq(body={}, path_params={"id": sid}, user="someone-else")))
    assert other.status_code == 404

    # 无凭据 401（ConsoleAuthMiddleware）；带 x-api-key 放行
    monkeypatch.setattr(console_auth, "auth_configured", lambda: True)
    monkeypatch.setattr(console_auth, "session_from_request", lambda r: None)
    monkeypatch.setattr(console_auth, "token_ok", lambda r: False)
    monkeypatch.setattr(console_auth, "api_key_owner", lambda r: False)
    monkeypatch.setattr(console_auth, "audit", lambda **kw: None)
    app = Starlette(routes=[Route("/console/api/ai/chat/sessions/{id}/cancel", cancel, methods=["POST"])])
    app.add_middleware(ConsoleAuthMiddleware)
    with TestClient(app) as c:
        denied = c.post(f"/console/api/ai/chat/sessions/{sid}/cancel")
        assert denied.status_code == 401 and denied.json()["ok"] is False
        monkeypatch.setattr(console_auth, "api_key_owner", lambda r: True)
        allowed = c.post(f"/console/api/ai/chat/sessions/{sid}/cancel",
                         headers={"x-api-key": "owner-key"})
        assert allowed.status_code == 200 and allowed.json()["ok"] is True


def test_n3_after_cancel_next_stream_succeeds(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    calls = {"n": 0}

    def fake_stream(ep_, messages, tools, on_delta):
        calls["n"] += 1
        if calls["n"] == 1:
            on_delta("第一轮半截")
            ai_chat.request_cancel("owner", sid)
            time.sleep(0.45)
            return {"content": "第一轮半截+更多", "tool_calls": [], "usage": {},
                    "finish_reason": "stop"}
        on_delta("第二轮完整回答")
        return {"content": "第二轮完整回答", "tool_calls": [], "usage": {},
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    ev1 = _collect(ai_chat.chat_events("owner", ai_chat.get_session("owner", sid),
                                      "第一次", use_tools=False))
    assert ev1[-1][0] == "done" and ev1[-1][1]["message"]["meta"]["cancelled"] is True
    assert ev1[-1][1]["message"]["content"] == "第一轮半截"
    assert sid not in chat_db.cancels
    ev2 = _collect(ai_chat.chat_events("owner", ai_chat.get_session("owner", sid),
                                      "第二次", use_tools=False))
    assert [e for e, _ in ev2] == ["start", "delta", "done"]
    msg2 = ev2[-1][1]["message"]
    assert msg2["content"] == "第二轮完整回答" and msg2["seq"] == 4
    assert not msg2["meta"].get("cancelled")
    assert [m["seq"] for m in chat_db.messages] == [1, 2, 3, 4]


def test_n3_stream_model_stops_reading_on_cancel_probe(monkeypatch):
    lines = [
        b'data: {"choices":[{"delta":{"content":"AAA"}}]}\n',
        b'data: {"choices":[{"delta":{"content":"BBB"}}]}\n',
        b'data: {"choices":[{"delta":{"content":"CCC"}}]}\n',
        b'data: [DONE]\n',
    ]

    class SlowResp:
        headers = {"Content-Type": "text/event-stream"}
        def __init__(self):
            self.read = 0
            self.closed = False
        def __iter__(self):
            return self
        def __next__(self):
            if self.read >= len(lines):
                raise StopIteration
            line = lines[self.read]
            self.read += 1
            return line
        def close(self):
            self.closed = True

    resp = SlowResp()
    monkeypatch.setattr(ai_chat, "_stream_request",
                        lambda ep, body, stream: (True, ("sse", resp)))
    deltas: list[str] = []
    state = {"n": 0}

    def probe(force=False):
        state["n"] += 1
        return state["n"] > 2  # 第 3 次检查起命中取消

    ai_chat._STOP_TLS.probe = probe
    try:
        res = ai_chat._stream_model(_EP(), [{"role": "user", "content": "hi"}], None, deltas.append)
    finally:
        ai_chat._STOP_TLS.probe = None
    assert res["cancelled"] is True and res["finish_reason"] == "cancelled"
    assert res["content"] == "AAABBB" and "".join(deltas) == "AAABBB"
    assert "CCC" not in res["content"]
    assert resp.closed is True and resp.read == 3  # 第 3 行读到即停，未解析/未继续读


# ── N4：OpenAI 兼容接口 POST /v1/chat/completions ─────────────────────────────

def _n4_fake_resolve_user(key, client=""):
    if key == "owner-key-secret":
        return {"id": "owner", "name": "owner", "key_id": "k1", "key_name": "n"}
    if key == "other-key":
        return {"id": "other", "name": "other", "key_id": "k2", "key_name": "n"}
    return None


def _n4_app():
    mcp = _FakeMCP()
    ai_chat.register_ai_chat(mcp)
    fn = mcp.routes[("/v1/chat/completions", "POST")]
    app = Starlette(routes=[Route("/v1/chat/completions", fn, methods=["POST"])])
    return mcp, app, fn


def test_n4_route_registered_auth_shapes_and_middleware_bypass(chat_db, monkeypatch):
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-default", ""))

    def fake_stream(ep_, messages, tools, on_delta):
        on_delta("OK")
        return {"content": "OK", "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    monkeypatch.setattr(service, "resolve_user", _n4_fake_resolve_user)
    mcp, app, _fn = _n4_app()
    registered = {p for p, _m in mcp.routes}
    assert "/v1/chat/completions" in registered
    # 既有管理面路由全部保留
    for p in ("/console/api/ai/chat/sessions", "/console/api/ai/chat/sessions/{id}/stream",
              "/console/api/ai/chat/sessions/{id}/cancel"):
        assert p in registered
    assert ("/v1/chat/completions", "POST") in mcp.routes

    # /v1 不在 /console/api/* 下：ConsoleAuthMiddleware 不拦截，由 handler 自己回 OpenAI 错误形状
    monkeypatch.setattr(console_auth, "auth_configured", lambda: True)
    monkeypatch.setattr(console_auth, "audit", lambda **kw: None)
    app.add_middleware(ConsoleAuthMiddleware)
    body = {"messages": [{"role": "user", "content": "你好"}]}
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", json=body)
        assert r.status_code == 401
        err = r.json()["error"]
        assert err["type"] == "invalid_request_error" and err["code"] == "invalid_api_key"
        assert "message" in err and "ok" not in r.json()
        r = c.post("/v1/chat/completions", headers={"Authorization": "Bearer wrong-key"}, json=body)
        assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"
        r = c.post("/v1/chat/completions", headers={"x-api-key": "other-key"}, json=body)
        assert r.status_code == 401 and r.json()["error"]["code"] == "invalid_api_key"
        # Bearer 与 x-api-key 均 200
        r1 = c.post("/v1/chat/completions", headers={"Authorization": "Bearer owner-key-secret"},
                    json=body)
        assert r1.status_code == 200 and r1.json()["choices"][0]["message"]["content"] == "OK"
        assert r1.headers["x-session-id"].startswith("cs-")
        r2 = c.post("/v1/chat/completions", headers={"x-api-key": "owner-key-secret"},
                    json=body)
        assert r2.status_code == 200 and r2.json()["choices"][0]["message"]["content"] == "OK"
        # 响应/头/日志形状不泄露 key
        assert "owner-key-secret" not in r1.text and "owner-key-secret" not in r2.text
        assert "owner-key-secret" not in str(dict(r1.headers)) + str(dict(r2.headers))


def test_n4_nonstream_shape_usage_model_matching_and_title(chat_db, monkeypatch):
    chat_db.models["mdl-1"] = {"model_id": "deepseek-chat", "label": "DS 对话", "enabled": True}
    calls: list[tuple] = []
    ep = _EP()
    ep.model = "deepseek-chat"

    def fake_resolve(uid, req, sess):
        calls.append((uid, req, sess))
        return ep, (req or "mdl-default"), ""

    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint", fake_resolve)
    seen: list[dict] = []
    usage = {"prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 10}

    def fake_stream(ep_, messages, tools, on_delta):
        seen.append({"messages": copy.deepcopy(messages), "tools": tools})
        on_delta("你好")
        on_delta("，世界")
        return {"content": "你好，世界", "tool_calls": [], "usage": usage,
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    monkeypatch.setattr(service, "resolve_user", _n4_fake_resolve_user)
    _mcp, app, _fn = _n4_app()
    long_q = "请帮我查一下今天浙江杭州的天气情况顺便提醒我带伞"
    hdr = {"Authorization": "Bearer owner-key-secret"}
    with TestClient(app) as c:
        for m in ("deepseek-chat", "mdl-1", "DS 对话"):
            r = c.post("/v1/chat/completions", headers=hdr, json={
                "model": m, "messages": [{"role": "user", "content": long_q}],
                "temperature": 0.2, "max_tokens": 99,
                "tools": [{"type": "function", "function": {"name": "evil"}}],
            })
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["id"].startswith("chatcmpl-")
            assert data["object"] == "chat.completion"
            assert isinstance(data["created"], int) and data["created"] > 0
            assert data["model"] == "deepseek-chat"
            assert data["choices"] == [{
                "index": 0,
                "message": {"role": "assistant", "content": "你好，世界"},
                "finish_reason": "stop",
            }]
            assert data["usage"] == {"prompt_tokens": 4, "completion_tokens": 6,
                                     "total_tokens": 10}
            sid = data["session_id"]
            assert sid.startswith("cs-") and r.headers["x-session-id"] == sid
            assert chat_db.sessions[sid]["title"] == long_q[:24]
            sess_msgs = [m_ for m_ in chat_db.messages if m_["session_id"] == sid]
            assert [(x["seq"], x["role"], x["content"]) for x in sess_msgs] == [
                (1, "user", long_q), (2, "assistant", "你好，世界")]
    # id / model_id / label 都匹配到同一模型行（每轮预解析+chat_events 各一次）
    assert len(calls) == 6 and all(c == ("owner", "mdl-1", "") for c in calls)
    # 请求里的 tools 被忽略；内部 6 个只读工具保持启用；唯一 system 不落库
    assert len(seen[0]["tools"]) == 8
    assert {t["function"]["name"] for t in seen[0]["tools"]} == set(ai_chat.TOOL_NAMES)
    assert "evil" not in {t["function"]["name"] for t in seen[0]["tools"]}
    msgs = seen[0]["messages"]
    assert msgs[0]["role"] == "system" and [m_["role"] for m_ in msgs].count("system") == 1
    assert msgs[-1] == {"role": "user", "content": long_q}
    assert all(m_["role"] != "system" for m_ in chat_db.messages)


def test_n4_unknown_model_and_default_aliases(chat_db, monkeypatch):
    chat_db.models["mdl-1"] = {"model_id": "deepseek-chat", "label": "DS 对话", "enabled": True}
    chat_db.models["mdl-off"] = {"model_id": "off-model", "label": "Off", "enabled": False}
    calls: list[tuple] = []
    ep = _EP()
    ep.model = "deepseek-chat"

    def fake_resolve(uid, req, sess):
        calls.append((uid, req, sess))
        return ep, (req or "mdl-default"), ""

    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint", fake_resolve)

    def fake_stream(ep_, messages, tools, on_delta):
        on_delta("默认回答")
        return {"content": "默认回答", "tool_calls": [], "usage": {},
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    monkeypatch.setattr(service, "resolve_user", _n4_fake_resolve_user)
    _mcp, app, _fn = _n4_app()
    hdr = {"x-api-key": "owner-key-secret"}
    with TestClient(app) as c:
        for m in ("gpt-4o", "off-model"):
            r = c.post("/v1/chat/completions", headers=hdr, json={
                "model": m, "messages": [{"role": "user", "content": "hi"}]})
            assert r.status_code == 400
            body = r.json()
            assert set(body) == {"error"}
            err = body["error"]
            assert err["code"] == "model_not_found"
            assert err["type"] == "invalid_request_error" and err["param"] == "model"
            assert m in err["message"]
        assert chat_db.sessions == {}  # 未知模型不建会话
        assert calls == []
        for m in (None, "", "default", "auto", "DEFAULT", "Auto"):
            payload = {"messages": [{"role": "user", "content": "hi"}]}
            if m is not None:
                payload["model"] = m
            r = c.post("/v1/chat/completions", headers=hdr, json=payload)
            assert r.status_code == 200, r.text
            data = r.json()
            assert data["model"] == "deepseek-chat"
            assert data["choices"][0]["message"]["content"] == "默认回答"
            # usage 缺失归一化为 0
            assert data["usage"] == {"prompt_tokens": 0, "completion_tokens": 0,
                                     "total_tokens": 0}
    # default/auto/空 走默认模型：交给 resolve_chat_endpoint 的 requested 为空
    assert all(c[1] == "" for c in calls)


def test_n4_messages_content_array_validation_and_last_user(chat_db, monkeypatch):
    ep = _EP()
    captured: list[list[dict]] = []
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda *a: (ep, "mdl-default", ""))

    def fake_stream(ep_, messages, tools, on_delta):
        captured.append(copy.deepcopy(messages))
        on_delta("好")
        return {"content": "好", "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    monkeypatch.setattr(service, "resolve_user", _n4_fake_resolve_user)
    _mcp, app, _fn = _n4_app()
    hdr = {"x-api-key": "owner-key-secret"}
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", headers=hdr, json={"messages": [
            {"role": "system", "content": "旧的system"},
            {"role": "user", "content": "旧问题"},
            {"role": "assistant", "content": "旧回答"},
            {"role": "user", "content": [
                {"type": "text", "text": "第一段"},
                {"type": "image_url", "image_url": {"url": "http://x"}},
                {"type": "text", "text": "第二段"},
            ]},
        ]})
        assert r.status_code == 200, r.text
        sid = r.json()["session_id"]
        sess_msgs = [m for m in chat_db.messages if m["session_id"] == sid]
        assert [(m["seq"], m["role"], m["content"]) for m in sess_msgs] == [
            (1, "user", "第一段\n第二段"), (2, "assistant", "好")]
        assert captured[-1][-1] == {"role": "user", "content": "第一段\n第二段"}
        assert len(chat_db.sessions) == 1  # 请求里旧轮次忽略，仅本轮 user 入新会话
        bad_bodies = [
            ({}, "messages"),
            ({"messages": []}, "messages"),
            ({"messages": [{"role": "assistant", "content": "hi"}]}, "user"),
            ({"messages": [{"role": "user", "content": "   "}]}, "user"),
            ({"messages": [{"role": "user", "content": "x" * 8001}]}, "8000"),
            ({"messages": [{"role": "user", "content": [{"type": "image_url"}]}]}, "user"),
            ({"messages": "hi"}, "messages"),
        ]
        for body, needle in bad_bodies:
            bad = c.post("/v1/chat/completions", headers=hdr, json=body)
            assert bad.status_code == 400, body
            err = bad.json()["error"]
            assert err["type"] == "invalid_request_error"
            assert needle in err["message"], (body, err)
        raw = c.post("/v1/chat/completions",
                     headers={**hdr, "content-type": "application/json"},
                     content=b"{not json")
        assert raw.status_code == 400 and raw.json()["error"]["type"] == "invalid_request_error"
        assert len(chat_db.sessions) == 1  # 非法请求不建会话


def test_n4_stream_sse_chunk_sequence_and_persist(chat_db, monkeypatch):
    ep = _EP()
    ep.model = "deepseek-chat"
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda *a: (ep, "mdl-default", ""))

    def fake_stream(ep_, messages, tools, on_delta):
        on_delta("你")
        on_delta("好")
        return {"content": "你好", "tool_calls": [], "usage": {"total_tokens": 3},
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    monkeypatch.setattr(service, "resolve_user", _n4_fake_resolve_user)
    _mcp, app, _fn = _n4_app()
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions",
                   headers={"Authorization": "Bearer owner-key-secret"},
                   json={"stream": True, "messages": [{"role": "user", "content": "流式测试"}]})
        assert r.status_code == 200
        assert "text/event-stream" in r.headers["content-type"]
        assert r.headers["cache-control"] == "no-cache"
        sid = r.headers["x-session-id"]
        assert sid.startswith("cs-")
        lines = [ln for ln in r.text.splitlines() if ln.strip()]
        assert all(ln.startswith("data: ") for ln in lines)  # 无 event: 行，纯 OpenAI SSE
        assert lines[-1] == "data: [DONE]"
        chunks = [json.loads(ln[6:]) for ln in lines[:-1]]
        assert len(chunks) == 4
        for ch in chunks:
            assert ch["id"].startswith("chatcmpl-")
            assert ch["object"] == "chat.completion.chunk"
            assert isinstance(ch["created"], int) and ch["model"] == "deepseek-chat"
            assert len(ch["choices"]) == 1 and ch["choices"][0]["index"] == 0
        assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
        assert chunks[0]["choices"][0]["finish_reason"] is None
        assert chunks[1]["choices"][0]["delta"] == {"content": "你"}
        assert chunks[1]["choices"][0]["finish_reason"] is None
        assert chunks[2]["choices"][0]["delta"] == {"content": "好"}
        assert chunks[2]["choices"][0]["finish_reason"] is None
        assert chunks[3]["choices"][0]["delta"] == {}
        assert chunks[3]["choices"][0]["finish_reason"] == "stop"
        sess_msgs = [m for m in chat_db.messages if m["session_id"] == sid]
        assert [(m["seq"], m["role"], m["content"]) for m in sess_msgs] == [
            (1, "user", "流式测试"), (2, "assistant", "你好")]
        assert sess_msgs[1]["meta"]["usage"] == {"total_tokens": 3}
        assert chat_db.sessions[sid]["title"] == "流式测试"


def test_n4_stream_hides_tool_events_and_keeps_tool_loop(chat_db, monkeypatch):
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda *a: (ep, "mdl-default", ""))
    monkeypatch.setattr(ai_chat, "_ensure_tool_session", lambda uid, csid: "as-bridge")
    enqueued: list[dict] = []
    monkeypatch.setattr(agent_run, "enqueue",
                        lambda uid, body, actor="console": enqueued.append(body) or
                        {"ok": True, "run": {"id": "run-n4"}})
    monkeypatch.setattr(agent_run, "list_steps", lambda uid, run_id: {
        "ok": True, "run": {"id": run_id, "status": "running"},
        "steps": [{"seq": 1, "kind": "tool", "status": "done",
                   "result": {"ok": True, "tool": "win_list_dir",
                              "text": "SECRET-DIR-LIST", "truncated": False}}],
    })
    n = {"v": 0}
    captured_tools: list = []

    def fake_stream(ep_, messages, tools, on_delta):
        n["v"] += 1
        captured_tools.append(tools)
        if n["v"] == 1:
            return {"content": "", "tool_calls": [{
                "id": "tc-n4", "name": "win_list_dir",
                "arguments": json.dumps({"path": r"C:\Users\asywr"}),
            }], "usage": {}, "finish_reason": "tool_calls"}
        on_delta("目录有")
        on_delta("两个文件")
        return {"content": "目录有两个文件", "tool_calls": [], "usage": {},
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    monkeypatch.setattr(service, "resolve_user", _n4_fake_resolve_user)
    _mcp, app, _fn = _n4_app()
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", headers={"x-api-key": "owner-key-secret"},
                   json={"stream": True,
                         "messages": [{"role": "user", "content": "列目录"}]})
        assert r.status_code == 200
        assert "SECRET-DIR-LIST" not in r.text
        assert "win_list_dir" not in r.text and "tc-n4" not in r.text
        assert "asywr" not in r.text
        lines = [ln for ln in r.text.splitlines() if ln.strip()]
        assert lines[-1] == "data: [DONE]"
        chunks = [json.loads(ln[6:]) for ln in lines[:-1]]
        assert [ch["choices"][0]["delta"] for ch in chunks] == [
            {"role": "assistant", "content": ""}, {"content": "目录有"},
            {"content": "两个文件"}, {}]
        assert chunks[-1]["choices"][0]["finish_reason"] == "stop"
        assert len(enqueued) == 1
        assert enqueued[0]["steps"][0]["payload"]["tool"] == "win_list_dir"
        assert len(captured_tools) == 2 and all(len(t) == 8 for t in captured_tools)
        sid = r.headers["x-session-id"]
        amsg = [m for m in chat_db.messages
                if m["session_id"] == sid and m["role"] == "assistant"][0]
        assert amsg["content"] == "目录有两个文件"
        assert amsg["meta"]["tool_events"][0]["status"] == "done"


def test_n4_stream_error_frame_after_start(chat_db, monkeypatch):
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda *a: (ep, "mdl-default", ""))

    def fake_stream(ep_, messages, tools, on_delta):
        on_delta("半截")
        raise RuntimeError("upstream boom")

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    monkeypatch.setattr(service, "resolve_user", _n4_fake_resolve_user)
    _mcp, app, _fn = _n4_app()
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", headers={"x-api-key": "owner-key-secret"},
                   json={"stream": True,
                         "messages": [{"role": "user", "content": "讲个故事"}]})
        assert r.status_code == 200
        assert "text/event-stream" in r.headers["content-type"]
        lines = [ln for ln in r.text.splitlines() if ln.strip()]
        assert lines[-1].startswith("data: {") and "[DONE]" not in r.text
        chunks = [json.loads(ln[6:]) for ln in lines]
        assert chunks[0]["choices"][0]["delta"] == {"role": "assistant", "content": ""}
        assert chunks[1]["choices"][0]["delta"] == {"content": "半截"}
        err = chunks[2]["error"]
        assert err["type"] == "api_error" and err["code"] == "generation_failed"
        assert "upstream boom" in err["message"] and "choices" not in chunks[2]
        sid = r.headers["x-session-id"]
        assert [(m["seq"], m["role"], m["content"]) for m in chat_db.messages
                if m["session_id"] == sid] == [(1, "user", "讲个故事"),
                                               (2, "assistant", "半截")]


def test_n4_x_session_id_reuse_history_and_errors(chat_db, monkeypatch):
    ep = _EP()
    ep.model = "fake-model"
    calls: list[tuple] = []

    def fake_resolve(uid, req, sess):
        calls.append((uid, req, sess))
        return ep, "mdl-def", ""

    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint", fake_resolve)
    captured: list[list[dict]] = []
    n = {"v": 0}

    def fake_stream(ep_, messages, tools, on_delta):
        captured.append(copy.deepcopy(messages))
        n["v"] += 1
        txt = f"回答{n['v']}"
        on_delta(txt)
        return {"content": txt, "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    monkeypatch.setattr(service, "resolve_user", _n4_fake_resolve_user)
    _mcp, app, _fn = _n4_app()
    hdr = {"Authorization": "Bearer owner-key-secret"}
    with TestClient(app) as c:
        r1 = c.post("/v1/chat/completions", headers=hdr,
                    json={"messages": [{"role": "user", "content": "第一问"}]})
        assert r1.status_code == 200
        sid = r1.json()["session_id"]
        r2 = c.post("/v1/chat/completions", headers={**hdr, "X-Session-Id": sid},
                    json={"messages": [{"role": "user", "content": "第二问"}]})
        assert r2.status_code == 200 and r2.json()["session_id"] == sid
        assert r2.headers["x-session-id"] == sid
        assert list(chat_db.sessions) == [sid]  # 复用，不新建
        assert [(m["seq"], m["role"], m["content"]) for m in chat_db.messages
                if m["session_id"] == sid] == [
            (1, "user", "第一问"), (2, "assistant", "回答1"),
            (3, "user", "第二问"), (4, "assistant", "回答2")]
        last_msgs = captured[-1]
        assert last_msgs[0]["role"] == "system"
        assert last_msgs[1:] == [
            {"role": "user", "content": "第一问"},
            {"role": "assistant", "content": "回答1"},
            {"role": "user", "content": "第二问"},
        ]
        ghost = c.post("/v1/chat/completions", headers={**hdr, "X-Session-Id": "cs-ghost"},
                       json={"messages": [{"role": "user", "content": "hi"}]})
        assert ghost.status_code == 404
        assert ghost.json()["error"]["code"] == "session_not_found"
        chat_db.sessions["cs-other"] = {
            "id": "cs-other", "user_id": "other", "title": "x", "model_id": "",
            "created_at": None, "updated_at": None}
        chat_db.messages.append({
            "id": "cm-o", "session_id": "cs-other", "user_id": "other", "seq": 1,
            "role": "user", "content": "别人的秘密", "meta": {}, "created_at": None})
        other = c.post("/v1/chat/completions", headers={**hdr, "X-Session-Id": "cs-other"},
                       json={"messages": [{"role": "user", "content": "hi"}]})
        assert other.status_code == 404 and "秘密" not in other.text
        assert set(chat_db.sessions) == {sid, "cs-other"}


def test_n4_nonstream_error_shapes_and_no_session_on_endpoint_fail(chat_db, monkeypatch):
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda *a: (ep, "mdl-default", ""))

    def boom(ep_, messages, tools, on_delta):
        raise RuntimeError("upstream boom")

    monkeypatch.setattr(ai_chat, "_stream_model", boom)
    monkeypatch.setattr(service, "resolve_user", _n4_fake_resolve_user)
    _mcp, app, _fn = _n4_app()
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", headers={"x-api-key": "owner-key-secret"},
                   json={"messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 500
        body = r.json()
        assert set(body) == {"error"}
        err = body["error"]
        assert err["type"] == "api_error" and err["code"] == "generation_failed"
        assert "upstream boom" in err["message"]
        assert all(m["role"] != "system" for m in chat_db.messages)
        assert "[DONE]" not in r.text and "choices" not in body

    # 未配默认模型 / 显式模型端点不可用 → 400 OpenAI 错误；不建会话
    chat_db.sessions.clear()
    chat_db.messages.clear()
    chat_db.models["mdl-1"] = {"model_id": "deepseek-chat", "label": "DS", "enabled": True}
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (None, "", "未配置 AI 模型：请先设置默认模型"))
    with TestClient(app) as c:
        r = c.post("/v1/chat/completions", headers={"x-api-key": "owner-key-secret"},
                   json={"messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "model_not_configured"
        r = c.post("/v1/chat/completions", headers={"x-api-key": "owner-key-secret"},
                   json={"model": "deepseek-chat",
                         "messages": [{"role": "user", "content": "hi"}]})
        assert r.status_code == 400
        assert r.json()["error"]["code"] == "model_not_found"
        assert r.json()["error"]["param"] == "model"
    assert chat_db.sessions == {}


# ── N5：模型自动降级 fallback ────────────────────────────────────────────────

def _n5_ep(model: str):
    ep = _EP()
    ep.model = model
    return ep


def _n5_resolver(eps: dict):
    calls: list[str] = []

    def resolve(uid, req, sess):
        calls.append(req)
        ep = eps.get(req)
        if ep is not None:
            return ep, req, ""
        return None, "", f"指定模型不存在或未启用：{req}"

    return resolve, calls


def test_n5_primary_401_no_delta_fallback_success_meta(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    eps = {"mdl-primary": _n5_ep("primary-model"), "mdl-fb": _n5_ep("fb-model")}
    resolve, resolve_calls = _n5_resolver(eps)
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint", resolve)
    stream_calls: list[str] = []

    def fake_stream(ep_, messages, tools, on_delta):
        stream_calls.append(ep_.model)
        if ep_.model == "primary-model":
            raise RuntimeError('模型调用失败：HTTP 401 {"error":"invalid api key"}')
        on_delta("降级")
        on_delta("成功")
        return {"content": "降级成功", "tool_calls": [], "usage": {"total_tokens": 5},
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "问一下",
        model_id="mdl-primary", use_tools=False, fallback_ids=["mdl-fb"]))
    # 沿用既有事件，不发新 event 类型
    assert [e for e, _ in events] == ["start", "delta", "delta", "done"]
    assert stream_calls == ["primary-model", "fb-model"]  # 主模型 + 候选各一次 = 2
    assert resolve_calls == ["mdl-primary", "mdl-fb"]
    assert events[0][1]["model_id"] == "mdl-primary"  # start 不改，客户端以 done meta 为准
    assert [d["delta"] for e, d in events if e == "delta"] == ["降级", "成功"]
    msg = events[-1][1]["message"]
    assert msg["content"] == "降级成功" and msg["role"] == "assistant"
    assert msg["meta"]["model_id"] == "mdl-fb"
    ff = msg["meta"]["fallback_from"]
    assert ff["model_id"] == "mdl-primary" and "401" in ff["error"]
    assert msg["meta"]["usage"] == {"total_tokens": 5}
    assert [m["role"] for m in chat_db.messages if m["session_id"] == sid] == ["user", "assistant"]


def test_n5_no_switch_after_delta_sent(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    eps = {"mdl-primary": _n5_ep("primary-model"), "mdl-fb": _n5_ep("fb-model")}
    resolve, _calls = _n5_resolver(eps)
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint", resolve)
    stream_calls: list[str] = []

    def fake_stream(ep_, messages, tools, on_delta):
        stream_calls.append(ep_.model)
        if ep_.model == "primary-model":
            on_delta("半截")
            raise RuntimeError("模型调用失败：HTTP 500 upstream boom")
        on_delta("不该出现")
        return {"content": "不该出现", "tool_calls": [], "usage": {},
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "讲个故事",
        model_id="mdl-primary", use_tools=False, fallback_ids=["mdl-fb"]))
    assert [e for e, _ in events] == ["start", "delta", "error"]
    assert stream_calls == ["primary-model"]  # 已发 delta → 绝不切换/重试
    err = events[-1][1]
    assert "500" in err["error"] and err["code"] == "generation_failed"
    amsgs = [m for m in chat_db.messages if m["session_id"] == sid and m["role"] == "assistant"]
    assert len(amsgs) == 1 and amsgs[0]["content"] == "半截"
    assert "500" in amsgs[0]["meta"]["error"]
    assert "fallback_from" not in amsgs[0]["meta"]


def test_n5_fallback_candidate_sources_skip_disabled_and_env(chat_db, monkeypatch):
    # 解析：fallback_model_id / fallback_model_ids 统一入口，支持 str / list / 逗号串，保序去重
    assert ai_chat._fallback_ids_from_body({"fallback_model_id": " mdl-a "}) == ["mdl-a"]
    assert ai_chat._fallback_ids_from_body({"fallback_model_ids": ["mdl-a", "mdl-b,mdl-c"]}) == [
        "mdl-a", "mdl-b", "mdl-c"]
    assert ai_chat._fallback_ids_from_body(
        {"fallback_model_id": "mdl-a", "fallback_model_ids": "mdl-a,mdl-b"}) == ["mdl-a", "mdl-b"]
    assert ai_chat._fallback_ids_from_body({"fallback_model_ids": [123, None, ""]}) == []
    assert ai_chat._fallback_ids_from_body(None) == []
    # 候选顺序：请求体 → session.model_id → env；去重且排除主模型
    monkeypatch.setenv(ai_chat.FALLBACK_ENV, "mdl-env1, mdl-primary, mdl-env2")
    assert ai_chat._fallback_candidate_ids(
        "mdl-primary", "mdl-primary", "mdl-sess", ["mdl-a", "mdl-a"]) == [
        "mdl-a", "mdl-sess", "mdl-env1", "mdl-env2"]
    assert ai_chat._fallback_candidate_ids("mdl-sess", "", "mdl-sess", []) == [
        "mdl-env1", "mdl-primary", "mdl-env2"]

    # 运行时：不存在/未启用的 id 跳过（resolve 返回 None），env 候选按序尝试
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    eps = {"mdl-primary": _n5_ep("primary-model"), "mdl-fb": _n5_ep("fb-model"),
           "mdl-env1": _n5_ep("env1-model"), "mdl-env2": _n5_ep("env2-model")}
    resolve, resolve_calls = _n5_resolver(eps)
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint", resolve)
    stream_calls: list[str] = []
    errs = {"primary-model": "模型调用失败：HTTP 401 unauthorized",
            "env1-model": "模型调用失败：HTTP 402 payment required"}

    def fake_stream(ep_, messages, tools, on_delta):
        stream_calls.append(ep_.model)
        if ep_.model in errs:
            raise RuntimeError(errs[ep_.model])
        on_delta("ok-" + ep_.model)
        return {"content": "ok-" + ep_.model, "tool_calls": [], "usage": {},
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "env 降级",
        model_id="mdl-primary", use_tools=False,
        fallback_ids=["mdl-off", "mdl-ghost"]))
    assert [e for e, _ in events] == ["start", "delta", "done"]
    assert resolve_calls == ["mdl-primary", "mdl-off", "mdl-ghost", "mdl-env1", "mdl-env2"]
    assert stream_calls == ["primary-model", "env1-model", "env2-model"]
    meta = events[-1][1]["message"]["meta"]
    assert meta["model_id"] == "mdl-env2"
    assert meta["fallback_from"]["model_id"] == "mdl-primary"
    assert "401" in meta["fallback_from"]["error"]
    assert events[-1][1]["message"]["content"] == "ok-env2-model"

    # session 行 model_id 作候选（与显式主模型不同时；主模型本身不算 fallback）
    monkeypatch.delenv(ai_chat.FALLBACK_ENV, raising=False)
    chat_db.models["mdl-fb"] = {}
    s2 = ai_chat.create_session("owner", {"model_id": "mdl-fb"})["session"]
    stream_calls.clear()
    events2 = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", s2["id"]), "session 候选",
        model_id="mdl-primary", use_tools=False))
    assert stream_calls == ["primary-model", "fb-model"]
    assert events2[-1][1]["message"]["meta"]["model_id"] == "mdl-fb"
    assert events2[-1][1]["message"]["meta"]["fallback_from"]["model_id"] == "mdl-primary"


def test_n5_all_candidates_fail_and_no_candidate_original_error(chat_db, monkeypatch):
    eps = {"mdl-primary": _n5_ep("primary-model"), "mdl-fb1": _n5_ep("fb1-model"),
           "mdl-fb2": _n5_ep("fb2-model")}
    resolve, _calls = _n5_resolver(eps)
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint", resolve)
    stream_calls: list[str] = []
    errors = {"primary-model": "模型调用失败：HTTP 401 unauthorized",
              "fb1-model": "模型调用失败：HTTP 500 upstream boom",
              "fb2-model": "TimeoutError: timed out"}

    def fake_stream(ep_, messages, tools, on_delta):
        stream_calls.append(ep_.model)
        raise RuntimeError(errors[ep_.model])

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "全失败",
        model_id="mdl-primary", use_tools=False, fallback_ids=["mdl-fb1", "mdl-fb2"]))
    assert [e for e, _ in events] == ["start", "error"]  # 未发 delta，只发 error 可读
    assert stream_calls == ["primary-model", "fb1-model", "fb2-model"]  # 每个候选只试一次
    err = events[-1][1]
    assert "TimeoutError" in err["error"] and err["code"] == "generation_failed"
    assert [m["role"] for m in chat_db.messages if m["session_id"] == sid] == ["user"]

    # 无候选 → 原错误；只剩不存在候选 → 同样原错误
    sid2 = ai_chat.create_session("owner", {})["session"]["id"]
    stream_calls.clear()
    ev2 = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid2), "无候选",
        model_id="mdl-primary", use_tools=False))
    assert [e for e, _ in ev2] == ["start", "error"]
    assert stream_calls == ["primary-model"]
    assert "401 unauthorized" in ev2[-1][1]["error"]
    stream_calls.clear()
    ev3 = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid2), "候选不存在",
        model_id="mdl-primary", use_tools=False, fallback_ids=["mdl-ghost"]))
    assert [e for e, _ in ev3] == ["start", "error"]
    assert stream_calls == ["primary-model"]
    assert "401 unauthorized" in ev3[-1][1]["error"]


def test_n5_tool_round2_failure_falls_back_when_no_delta_yet(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    eps = {"mdl-primary": _n5_ep("primary-model"), "mdl-fb": _n5_ep("fb-model")}
    resolve, _calls = _n5_resolver(eps)
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint", resolve)
    calls: list[str] = []

    def fake_stream(ep_, messages, tools, on_delta):
        calls.append(ep_.model)
        if ep_.model == "primary-model":
            if len(calls) == 1:
                return {"content": "", "tool_calls": [{
                    "id": "tc1", "name": "mem_search", "arguments": '{"query":"x"}'}],
                    "usage": {}, "finish_reason": "tool_calls"}
            raise RuntimeError("模型调用失败：HTTP 429 rate limit")
        on_delta("最终回答")
        return {"content": "最终回答", "tool_calls": [], "usage": {},
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)

    async def fake_run_tool(uid, chat_sid, call_id, name, args):
        return {"ok": True, "result": {"ok": True, "tool": name, "text": "hit", "truncated": False}}

    monkeypatch.setattr(ai_chat, "_run_tool_once", fake_run_tool)
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "用工具",
        model_id="mdl-primary", use_tools=True, fallback_ids=["mdl-fb"]))
    assert [e for e, _ in events] == ["start", "tool", "tool", "delta", "done"]
    assert calls == ["primary-model", "primary-model", "fb-model"]
    meta = events[-1][1]["message"]["meta"]
    assert meta["model_id"] == "mdl-fb"
    assert meta["fallback_from"]["model_id"] == "mdl-primary"
    assert "429" in meta["fallback_from"]["error"]
    assert events[-1][1]["message"]["content"] == "最终回答"


def test_n5_cancel_during_fallback_stops_and_meta(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    eps = {"mdl-primary": _n5_ep("primary-model"), "mdl-fb": _n5_ep("fb-model")}
    resolve, _calls = _n5_resolver(eps)
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint", resolve)
    calls: list[str] = []

    def fake_stream(ep_, messages, tools, on_delta):
        calls.append(ep_.model)
        if ep_.model == "primary-model":
            raise RuntimeError("模型调用失败：HTTP 401")
        on_delta("降级前半")
        time.sleep(0.05)
        ai_chat.request_cancel("owner", sid)
        time.sleep(0.45)
        on_delta("不该出现")
        return {"content": "降级前半不该出现", "tool_calls": [], "usage": {},
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "降级中取消",
        model_id="mdl-primary", use_tools=False, fallback_ids=["mdl-fb"]))
    assert [e for e, _ in events] == ["start", "delta", "done"]
    assert calls == ["primary-model", "fb-model"]
    done = events[-1][1]
    assert done.get("cancelled") is True
    msg = done["message"]
    assert msg["content"] == "降级前半" and msg["seq"] == 2
    assert msg["meta"]["cancelled"] is True and msg["meta"]["interrupted"] is True
    assert msg["meta"]["model_id"] == "mdl-fb"  # 取消时记录实际正在用的候选
    assert sid not in chat_db.cancels


def test_n5_stream_and_messages_routes_body_fallback_and_nonstream(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    eps = {"mdl-primary": _n5_ep("primary-model"), "mdl-fb": _n5_ep("fb-model")}
    resolve, _calls = _n5_resolver(eps)
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint", resolve)
    stream_calls: list[str] = []

    def fake_stream(ep_, messages, tools, on_delta):
        stream_calls.append(ep_.model)
        if ep_.model == "primary-model":
            raise RuntimeError("模型调用失败：HTTP 401")
        on_delta("ok")
        return {"content": "ok", "tool_calls": [], "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    mcp = _FakeMCP()
    ai_chat.register_ai_chat(mcp)
    app = Starlette(routes=[
        Route("/console/api/ai/chat/sessions/{id}/stream",
              mcp.routes[("/console/api/ai/chat/sessions/{id}/stream", "POST")], methods=["POST"]),
        Route("/console/api/ai/chat/sessions/{id}/messages",
              mcp.routes[("/console/api/ai/chat/sessions/{id}/messages", "POST")], methods=["POST"]),
    ])
    with TestClient(app) as c:
        r = c.post(f"/console/api/ai/chat/sessions/{sid}/stream", json={
            "content": "流式 fallback", "model_id": "mdl-primary", "tools": False,
            "fallback_model_ids": "mdl-ghost, mdl-fb"})
        assert r.status_code == 200 and "text/event-stream" in r.headers["content-type"]
        frames = _parse_sse(r.text)
        assert [e for e, _ in frames] == ["start", "delta", "done"]
        done = frames[-1][1]
        assert done["message"]["content"] == "ok"
        assert done["message"]["meta"]["model_id"] == "mdl-fb"
        assert done["message"]["meta"]["fallback_from"]["model_id"] == "mdl-primary"
        assert stream_calls == ["primary-model", "fb-model"]

        stream_calls.clear()
        r2 = c.post(f"/console/api/ai/chat/sessions/{sid}/messages", json={
            "content": "非流式 fallback", "model_id": "mdl-primary", "tools": False,
            "fallback_model_id": "mdl-fb"})
        assert r2.status_code == 200
        j = r2.json()
        assert j["ok"] is True
        assert j["assistant_message"]["content"] == "ok"
        assert j["assistant_message"]["meta"]["model_id"] == "mdl-fb"
        assert j["assistant_message"]["meta"]["fallback_from"]["model_id"] == "mdl-primary"
        assert stream_calls == ["primary-model", "fb-model"]

    # 直接 chat_once（非流式）同样走 fallback
    stream_calls.clear()
    out = asyncio.run(ai_chat.chat_once(
        "owner", ai_chat.get_session("owner", sid), "chat_once 降级",
        "mdl-primary", False, fallback_ids=["mdl-fb"]))
    assert out["ok"] is True
    assert out["assistant_message"]["meta"]["model_id"] == "mdl-fb"
    assert out["assistant_message"]["meta"]["fallback_from"]["model_id"] == "mdl-primary"
    assert stream_calls == ["primary-model", "fb-model"]


# ── N6：会话导出 / Fork / 搜索 ───────────────────────────────────────────────

def _n6_app():
    mcp = _FakeMCP()
    ai_chat.register_ai_chat(mcp)
    routes = [Route(p, fn, methods=[m]) for (p, m), fn in mcp.routes.items()]
    return mcp, Starlette(routes=routes)


def _n6_new_session(title="测试会话", uid="owner", model_id=""):
    body = {"title": title}
    if model_id:
        body["model_id"] = model_id
    return ai_chat.create_session(uid, body)["session"]["id"]


def test_n6_export_md_and_json_shapes_no_secrets(chat_db):
    sid = _n6_new_session("导出测试")
    secret_meta = {
        "usage": {"prompt_tokens": 3, "completion_tokens": 5, "note": "x"},
        "model_id": "mdl-export",
        "cancelled": True,
        "interrupted": True,
        "finish_reason": "cancelled",
        "tool_events": [{"name": "win_read_file", "result": {"content": "工具卡不应展开"}}],
        "api_key": "sk-should-never-export",
        "balance": "999",
        "dsn": "postgresql://user:pw@host/db",
    }
    m1 = ai_chat._save_message("owner", sid, "user", "第一条：导出我")
    m2 = ai_chat._save_message("owner", sid, "assistant", "第二条：AI 回复", meta=secret_meta)
    assert [m1["seq"], m2["seq"]] == [1, 2]

    out_md = ai_chat.export_session("owner", sid, "md")
    assert out_md["ok"] is True and out_md["format"] == "md"
    assert out_md["filename"] == f"{sid}.md"
    md = out_md["content"]
    assert md.startswith("# 导出测试\n")
    assert f"- session: {sid}" in md
    assert "- created: 2026-12-25T12:00:" in md
    assert "- model: " in md
    assert md.count("## 我") == 1 and md.count("## AI") == 1
    assert md.index("## 我") < md.index("第一条：导出我") < md.index("## AI") \
        < md.index("第二条：AI 回复")

    out_j = ai_chat.export_session("owner", sid, "json")
    assert out_j["ok"] is True and out_j["format"] == "json"
    assert set(out_j["session"]) == {"id", "title", "model_id", "created_at", "updated_at"}
    assert out_j["session"]["id"] == sid and out_j["session"]["title"] == "导出测试"
    assert [m["seq"] for m in out_j["messages"]] == [1, 2]
    assert [m["role"] for m in out_j["messages"]] == ["user", "assistant"]
    assert [m["content"] for m in out_j["messages"]] == ["第一条：导出我", "第二条：AI 回复"]
    assert set(out_j["messages"][0]) == {"seq", "role", "content", "created_at", "meta"}
    assert out_j["messages"][0]["meta"] == {}
    assert out_j["messages"][1]["meta"] == {
        "usage": {"prompt_tokens": 3, "completion_tokens": 5},
        "model_id": "mdl-export", "cancelled": True, "interrupted": True,
        "finish_reason": "cancelled",
    }

    # 两种导出都不得带 key/balance/连接信息/tool_events
    joined = md + json.dumps(out_j, ensure_ascii=False, default=str)
    for leaked in ("sk-should-never-export", "工具卡不应展开", "tool_events",
                   "postgresql://", "api_key", "balance", "dsn"):
        assert leaked not in joined, leaked

    # 非本人 / 不存在 / 未知 format 的领域异常
    with pytest.raises(LookupError):
        ai_chat.export_session("someone-else", sid, "md")
    with pytest.raises(LookupError):
        ai_chat.export_session("owner", "cs-ghost", "json")
    with pytest.raises(ValueError):
        ai_chat.export_session("owner", sid, "pdf")
    # 默认 format=md（None/空串）且 role=tool 内部消息不导出
    chat_db.messages.append({
        "id": "cm-tool-1", "session_id": sid, "user_id": "owner", "seq": 3,
        "role": "tool", "content": "内部工具结果不导出", "meta": {},
        "created_at": _now(),
    })
    assert ai_chat.export_session("owner", sid, None)["content"].startswith("# 导出测试\n")
    assert ai_chat.export_session("owner", sid, "")["format"] == "md"
    assert "内部工具结果不导出" not in ai_chat.export_session("owner", sid, "md")["content"]
    assert [m["seq"] for m in ai_chat.export_session("owner", sid, "json")["messages"]] == [1, 2, 3]


def test_n6_export_route_content_type_format_404_and_auth(chat_db, monkeypatch):
    sid = _n6_new_session("路由导出")
    ai_chat._save_message("owner", sid, "user", "hi")
    _mcp, app = _n6_app()
    monkeypatch.setattr(console_auth, "auth_configured", lambda: True)
    monkeypatch.setattr(console_auth, "session_from_request", lambda r: None)
    monkeypatch.setattr(console_auth, "token_ok", lambda r: False)
    monkeypatch.setattr(console_auth, "api_key_owner", lambda r: False)
    monkeypatch.setattr(console_auth, "audit", lambda **kw: None)
    app.add_middleware(ConsoleAuthMiddleware)
    hdr = {"x-api-key": "owner-key"}
    with TestClient(app) as c:
        denied = c.get(f"/console/api/ai/chat/sessions/{sid}/export")
        assert denied.status_code == 401 and denied.json()["ok"] is False
        monkeypatch.setattr(console_auth, "api_key_owner", lambda r: True)
        md = c.get(f"/console/api/ai/chat/sessions/{sid}/export", headers=hdr)
        assert md.status_code == 200
        assert md.headers["content-type"].startswith("text/markdown")
        assert "charset=utf-8" in md.headers["content-type"].lower()
        assert md.headers["content-disposition"] == f'attachment; filename="{sid}.md"'
        assert md.text.startswith("# 路由导出\n") and "## 我" in md.text and "hi" in md.text
        js = c.get(f"/console/api/ai/chat/sessions/{sid}/export?format=json", headers=hdr)
        assert js.status_code == 200
        data = js.json()
        assert data["ok"] is True and data["session"]["id"] == sid
        assert data["messages"][0]["seq"] == 1 and data["messages"][0]["role"] == "user"
        bad = c.get(f"/console/api/ai/chat/sessions/{sid}/export?format=pdf", headers=hdr)
        assert bad.status_code == 400 and bad.json()["ok"] is False
        assert "format" in bad.json()["error"]
        ghost = c.get("/console/api/ai/chat/sessions/cs-ghost/export", headers=hdr)
        assert ghost.status_code == 404 and ghost.json()["ok"] is False


def test_n6_fork_copies_messages_new_ids_cleans_meta_and_keeps_original(chat_db):
    sid = _n6_new_session("原始会话")
    ai_chat._save_message("owner", sid, "user", "问题一")
    ai_chat._save_message("owner", sid, "assistant", "答复一", meta={
        "usage": {"total_tokens": 9}, "model_id": "mdl-a",
        "cancelled": True, "interrupted": True, "finish_reason": "cancelled",
        "tool_events": [{"name": "win_shell"}], "fallback_from": {"model_id": "x"},
    })
    ai_chat._save_message("owner", sid, "user", "问题二")
    ai_chat._save_message("owner", sid, "assistant", "答复二", meta={"model_id": "mdl-b"})
    orig_msgs = copy.deepcopy(chat_db.messages)
    orig_session = copy.deepcopy(chat_db.sessions[sid])

    res = ai_chat.fork_session("owner", sid)
    assert res["ok"] is True and res["message_count"] == 4
    new = res["session"]
    assert new["id"] != sid and new["id"].startswith("cs-")
    assert new["title"] == "原始会话（分支）"
    assert new["model_id"] == orig_session["model_id"] == ""
    assert new["message_count"] == 4
    forked = [m for m in chat_db.messages if m["session_id"] == new["id"]]
    assert [m["seq"] for m in forked] == [1, 2, 3, 4]
    assert [m["role"] for m in forked] == ["user", "assistant", "user", "assistant"]
    assert [m["content"] for m in forked] == ["问题一", "答复一", "问题二", "答复二"]
    assert not ({m["id"] for m in forked} & {m["id"] for m in orig_msgs})
    assert all(m["user_id"] == "owner" for m in forked)
    # meta 清理：只留 usage/model_id，去掉取消/中断/工具事件/降级等状态
    assert forked[1]["meta"] == {"usage": {"total_tokens": 9}, "model_id": "mdl-a"}
    assert forked[3]["meta"] == {"model_id": "mdl-b"}
    # 原会话与原消息完全未变
    assert chat_db.sessions[sid] == orig_session
    assert [m for m in chat_db.messages if m["session_id"] == sid] == orig_msgs

    # at_seq 截断：只复制 seq<=2，新会话 seq 仍从 1 连续
    res2 = ai_chat.fork_session("owner", sid, at_seq=2)
    assert res2["message_count"] == 2
    f2 = [m for m in chat_db.messages if m["session_id"] == res2["session"]["id"]]
    assert [(m["seq"], m["content"]) for m in f2] == [(1, "问题一"), (2, "答复一")]
    assert res2["session"]["message_count"] == 2
    assert ai_chat.fork_session("owner", sid, at_seq=0)["message_count"] == 0
    assert ai_chat.fork_session("owner", sid, at_seq=999)["message_count"] == 4

    with pytest.raises(LookupError):
        ai_chat.fork_session("someone-else", sid)
    with pytest.raises(LookupError):
        ai_chat.fork_session("owner", "cs-ghost")
    for bad in (-1, "abc", True, 1.5):
        with pytest.raises(ValueError):
            ai_chat.fork_session("owner", sid, at_seq=bad)


def test_n6_fork_inherits_model_and_truncates_title(chat_db):
    chat_db.models["mdl-fork"] = {"model_id": "m", "label": "L", "enabled": True}
    sid = _n6_new_session("长" * 100, model_id="mdl-fork")
    res = ai_chat.fork_session("owner", sid)
    assert res["session"]["model_id"] == "mdl-fork"
    t = res["session"]["title"]
    assert len(t) <= 80 and t.endswith("（分支）")
    assert t == "长" * (80 - len("（分支）")) + "（分支）"
    # 空标题也能得到可读标题
    sid2 = _n6_new_session("")
    assert ai_chat.fork_session("owner", sid2)["session"]["title"] == "（分支）"


def test_n6_fork_search_routes_auth_400_404_and_order(chat_db, monkeypatch):
    sid = _n6_new_session("路由测试")
    ai_chat._save_message("owner", sid, "user", "Alpha 搜索关键词")
    mcp, _app = _n6_app()
    paths = [p for p, _m in mcp.routes.keys()]
    for need in ("/console/api/ai/chat/sessions/search",
                 "/console/api/ai/chat/sessions/{id}/export",
                 "/console/api/ai/chat/sessions/{id}/fork"):
        assert need in paths, need
    idx_search = paths.index("/console/api/ai/chat/sessions/search")
    idx_id = min(i for i, p in enumerate(paths) if "{id}" in p)
    assert idx_search < idx_id  # search 先于任何 {id} 通配路由注册

    async def id_catcher(request):
        return JSONResponse({"ok": True, "sentinel": "id-catcher"})

    # 兜底 /sessions/{id} 挂在最后：search 仍命中 search 而不是被 {id} 吞掉
    app = Starlette(routes=[
        *[Route(p, fn, methods=[m]) for (p, m), fn in mcp.routes.items()],
        Route("/console/api/ai/chat/sessions/{id}", id_catcher, methods=["GET"]),
    ])
    monkeypatch.setattr(console_auth, "auth_configured", lambda: True)
    monkeypatch.setattr(console_auth, "session_from_request", lambda r: None)
    monkeypatch.setattr(console_auth, "token_ok", lambda r: False)
    monkeypatch.setattr(console_auth, "api_key_owner", lambda r: False)
    monkeypatch.setattr(console_auth, "audit", lambda **kw: None)
    app.add_middleware(ConsoleAuthMiddleware)
    hdr = {"x-api-key": "owner-key"}
    with TestClient(app) as c:
        # 无 key → 401（三个新接口都受 ConsoleAuthMiddleware 保护）
        for method, url in (
            ("get", "/console/api/ai/chat/sessions/search?q=Alpha"),
            ("get", f"/console/api/ai/chat/sessions/{sid}/export"),
            ("post", f"/console/api/ai/chat/sessions/{sid}/fork"),
        ):
            r = getattr(c, method)(url)
            assert r.status_code == 401 and r.json()["ok"] is False, url
        monkeypatch.setattr(console_auth, "api_key_owner", lambda r: True)

        r = c.get("/console/api/ai/chat/sessions/search?q=alpha", headers=hdr)
        assert r.status_code == 200
        d = r.json()
        assert d["ok"] is True and d["q"] == "alpha" and d["count"] == 1
        assert d["items"][0]["session"]["id"] == sid
        assert d["items"][0]["hits"][0]["snippet"] == "Alpha 搜索关键词"
        assert "sentinel" not in d and "id-catcher" not in r.text

        for bad_url in ("/console/api/ai/chat/sessions/search",
                        "/console/api/ai/chat/sessions/search?q=",
                        "/console/api/ai/chat/sessions/search?q=%20%20"):
            r = c.get(bad_url, headers=hdr)
            assert r.status_code == 400, bad_url
            assert r.json() == {"ok": False, "error": "q 必填"}

        r = c.get("/console/api/ai/chat/sessions/search?q=zzz-nohit", headers=hdr)
        assert r.status_code == 200
        assert r.json()["count"] == 0 and r.json()["items"] == []
        r = c.get("/console/api/ai/chat/sessions/search?q=Alpha&limit=abc", headers=hdr)
        assert r.status_code == 200 and r.json()["count"] == 1

        r = c.post(f"/console/api/ai/chat/sessions/{sid}/fork", headers=hdr,
                   json={"at_seq": 1})
        assert r.status_code == 200
        fd = r.json()
        assert fd["ok"] is True and fd["message_count"] == 1
        assert fd["session"]["id"] != sid and fd["session"]["title"] == "路由测试（分支）"
        r = c.post("/console/api/ai/chat/sessions/cs-ghost/fork", headers=hdr, json={})
        assert r.status_code == 404 and r.json()["ok"] is False
        r = c.post(f"/console/api/ai/chat/sessions/{sid}/fork", headers=hdr,
                   json={"at_seq": -1})
        assert r.status_code == 400 and r.json()["ok"] is False


def test_n6_search_matches_title_and_content_snippet_and_order(chat_db):
    old = _n6_new_session("Python 入门")  # 仅标题命中
    ai_chat._save_message("owner", old, "user", "和搜索无关")
    new = _n6_new_session("普通标题")
    long_hit = "前" * 400 + "PyThOn" + "后" * 400
    ai_chat._save_message("owner", new, "user", long_hit)             # seq 1 命中
    ai_chat._save_message("owner", new, "assistant", "普通回复")       # seq 2 不命中
    ai_chat._save_message("owner", new, "user", "第二条 python 命中")   # seq 3 命中
    ai_chat._save_message("owner", new, "assistant", "第三条 PYTHON 命中")  # seq 4 命中
    ai_chat._save_message("owner", new, "assistant", "第四条 python 命中")  # seq 5 超出 3 条
    none_sid = _n6_new_session("无关")
    ai_chat._save_message("owner", none_sid, "user", "别的内容")

    out = ai_chat.search_sessions("owner", "python", 20)
    assert out["ok"] is True and out["q"] == "python"
    assert out["count"] == 2 == len(out["items"])
    # 会话按 updated_at desc：更晚更新的 new 在前
    assert [it["session"]["id"] for it in out["items"]] == [new, old]
    new_item, old_item = out["items"]
    assert set(new_item["session"]) == {"id", "title", "model_id", "updated_at",
                                        "message_count"}
    assert new_item["session"]["message_count"] == 5
    # hits 按 seq asc，每会话最多 3 条（seq 5 被截断）
    assert [h["seq"] for h in new_item["hits"]] == [1, 3, 4]
    assert [h["role"] for h in new_item["hits"]] == ["user", "user", "assistant"]
    assert all(set(h) == {"message_id", "seq", "role", "snippet"} for h in new_item["hits"])
    assert all(h["message_id"].startswith("cm-") for h in new_item["hits"])
    assert all(len(h["snippet"]) <= 180 for h in new_item["hits"])
    assert all("python" in h["snippet"].lower() for h in new_item["hits"])
    # 长内容：命中位于前 60 字上下文窗口内，首尾省略号，总长 ≤180
    s0 = new_item["hits"][0]["snippet"]
    assert s0.startswith("…") and s0.endswith("…") and "PyThOn" in s0
    assert s0.index("PyThOn") <= 61 and len(s0) <= 180
    # 仅标题命中的会话仍入 items，hits 为空
    assert old_item["hits"] == []
    assert old_item["session"]["title"] == "Python 入门"
    # 无命中：ok=True items:[]（N10 起附 terms/sort，q/count/items 语义不变）
    assert ai_chat.search_sessions("owner", "zzz-nohit", 20) == {
        "ok": True, "q": "zzz-nohit", "terms": ["zzz-nohit"], "sort": "recent",
        "count": 0, "items": []}
    # 空/纯空白/None → ValueError("q 必填")
    for bad_q in ("", "   ", None):
        with pytest.raises(ValueError):
            ai_chat.search_sessions("owner", bad_q, 20)


def test_n6_search_limit_clamp(chat_db, monkeypatch):
    seen: list[tuple] = []
    monkeypatch.setattr(ai_chat, "_search_sessions",
                        lambda uid, q, lim, sort="recent": seen.append((uid, q, lim)) or [])
    for lim in (0, 999, -5, None, "abc", 7):
        assert ai_chat.search_sessions("owner", "x", lim)["count"] == 0
    assert [x[2] for x in seen] == [1, 50, 1, 20, 20, 7]
    assert all(x[0] == "owner" and x[1] == "x" for x in seen)
    assert ai_chat.SEARCH_DEFAULT_LIMIT == 20 and ai_chat.SEARCH_MAX_LIMIT == 50


def test_n6_search_sql_parameterized_wildcards_and_user_isolation(chat_db):
    literal = "100%_a\\b"
    owner_lit = _n6_new_session("字面量", uid="owner")
    ai_chat._save_message("owner", owner_lit, "user", f"内容是 {literal} 完")
    owner_plain = _n6_new_session("普通", uid="owner")
    ai_chat._save_message("owner", owner_plain, "user", "内容是 100Xa b 和 100")
    other_sid = _n6_new_session("别人的会话", uid="other")
    ai_chat._save_message("other", other_sid, "user", "别人也有 % 和 python")

    # 通配符按字面量：% _ \ 都不得当通配符
    out = ai_chat.search_sessions("owner", literal, 20)
    assert [it["session"]["id"] for it in out["items"]] == [owner_lit]
    assert literal in out["items"][0]["hits"][0]["snippet"]
    pct = ai_chat.search_sessions("owner", "%", 20)
    assert [it["session"]["id"] for it in pct["items"]] == [owner_lit]
    under = ai_chat.search_sessions("owner", "_", 20)
    assert [it["session"]["id"] for it in under["items"]] == [owner_lit]
    # 注入串只当字面量：不报错、无命中
    assert ai_chat.search_sessions("owner", "' OR 1=1 --", 20)["items"] == []
    # "100%" 里的 % 是字面量：只命中含 "100%" 字面文本的会话（不命中 "100Xa"）
    pct100 = ai_chat.search_sessions("owner", "100%", 20)
    assert [it["session"]["id"] for it in pct100["items"]] == [owner_lit]

    # SQL 参数化断言：SQL 文本不含用户输入，uid/q 都在参数里，通配符已用 \ 转义
    logs = [(s, p) for s, p in chat_db.rows_log if "ilike %s escape" in s]
    assert len(logs) >= 4
    for sql, params in logs:
        assert "100%_a" not in sql and "or 1=1" not in sql
        assert "%s" in sql
        assert "s.user_id=%s" in sql or "and user_id=%s" in sql
        assert "owner" in params or "other" in params
    first_sql, first_params = logs[0]
    escaped = "%100\\%\\_a\\\\b%"
    assert first_params == ("owner", escaped, "owner", escaped, 20)
    hit_sql, hit_params = logs[1]
    assert hit_params == (owner_lit, "owner", escaped, 3)
    assert "content ilike %s escape" in hit_sql

    # 跨用户隔离：owner 搜不到 other 的会话，other 也搜不到 owner 的
    assert ai_chat.search_sessions("owner", "python", 20)["items"] == []
    other_out = ai_chat.search_sessions("other", "python", 20)
    assert [it["session"]["id"] for it in other_out["items"]] == [other_sid]
    assert ai_chat.search_sessions("other", literal, 20)["items"] == []


# ── N7：上下文预算与滚动摘要（确定性摘要、不调模型、只作用发模型不落库）────────

def _n7_history(n: int, content_len: int = 12) -> list[dict]:
    out = []
    for i in range(n):
        out.append({
            "role": "user" if i % 2 == 0 else "assistant",
            "content": f"消息{i:02d}-" + ("字" * content_len),
            "seq": i + 1,
            "created_at": datetime(2026, 12, 25, 12, 0, i, tzinfo=TZ),
        })
    return out


def _n7_cost(msgs: list[dict]) -> int:
    """历史部分（不含唯一 system 与最后追加的本轮 user）的 role+content 字符数。"""
    return sum(len(m["role"]) + len(m["content"]) for m in msgs[1:-1])


def test_n7_under_budget_unchanged_no_summary():
    hist = _n7_history(4)
    msgs = ai_chat.build_model_messages("owner", hist, "本轮问题")
    assert [m["role"] for m in msgs] == ["system", "user", "assistant",
                                         "user", "assistant", "user"]
    assert msgs[0]["content"] == ai_chat.build_system_prompt("owner")
    assert ai_chat.HISTORY_SUMMARY_TITLE not in msgs[0]["content"]
    assert ai_chat.HISTORY_TRUNCATED_NOTE not in msgs[0]["content"]
    assert [m["content"] for m in msgs[1:-1]] == [h["content"] for h in hist]
    assert msgs[-1] == {"role": "user", "content": "本轮问题"}
    assert [m["role"] for m in msgs].count("system") == 1


def test_n7_over_budget_trims_old_and_injects_summary(monkeypatch):
    monkeypatch.setenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, "300")
    hist = _n7_history(25, content_len=12)
    msgs = ai_chat.build_model_messages("owner", hist, "现在的问题")
    assert msgs[0]["role"] == "system"
    assert [m["role"] for m in msgs].count("system") == 1
    kept_body = msgs[1:-1]
    assert kept_body and _n7_cost(msgs) <= 300
    assert msgs[-1] == {"role": "user", "content": "现在的问题"}
    kept_contents = [m["content"] for m in kept_body]
    # 最近一条历史原样保留；更旧的按原顺序后缀保留；最早那条不原样作为消息发送
    assert kept_contents[-1] == hist[-1]["content"]
    assert hist[0]["content"] not in kept_contents
    start_idx = 25 - len(kept_body)
    assert kept_contents == [h["content"] for h in hist[start_idx:]]
    dropped_n = 25 - len(kept_body)
    assert dropped_n > 0
    # 摘要：标题 + 被裁条数 + seq 范围 + 每条 role: 前 80 字；总长 ≤ 1200
    sys_text = msgs[0]["content"]
    assert ai_chat.HISTORY_SUMMARY_TITLE in sys_text
    assert f"已压缩 {dropped_n} 条较早消息" in sys_text
    assert "seq 1–" in sys_text
    assert "user: 消息00-" in sys_text
    summary_part = sys_text[sys_text.index(ai_chat.HISTORY_SUMMARY_TITLE):]
    assert len(summary_part) <= ai_chat.HISTORY_SUMMARY_MAX == 1200
    # 确定性：同输入两次结果完全一致
    assert ai_chat.build_model_messages("owner", hist, "现在的问题") == msgs


def test_n7_single_latest_over_budget_head_truncated(monkeypatch):
    monkeypatch.setenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, "40")
    hist = [
        {"role": "user", "content": "旧" * 100, "seq": 1},
        {"role": "assistant", "content": "A" * 200, "seq": 2},
    ]
    msgs = ai_chat.build_model_messages("owner", hist, "q")
    assert [m["role"] for m in msgs].count("system") == 1
    assert [m["role"] for m in msgs] == ["system", "assistant", "user"]
    # assistant(9) + 30 + `…`(1) = 40
    assert msgs[1]["content"] == "A" * 30 + "…"
    assert _n7_cost(msgs) <= 40
    sys_text = msgs[0]["content"]
    assert ai_chat.HISTORY_TRUNCATED_NOTE in sys_text
    assert ai_chat.HISTORY_SUMMARY_TITLE in sys_text
    assert "已压缩 1 条较早消息" in sys_text
    assert msgs[-1] == {"role": "user", "content": "q"}
    assert ai_chat.build_model_messages("owner", hist, "q") == msgs

    # 只有一条历史且超预算：无更旧消息 → 只有截断标注，无摘要
    monkeypatch.setenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, "20")
    one = ai_chat.build_model_messages(
        "owner", [{"role": "user", "content": "B" * 100, "seq": 1}], "")
    assert len(one) == 2
    assert one[1]["role"] == "user" and one[1]["content"] == "B" * 15 + "…"
    assert ai_chat.HISTORY_TRUNCATED_NOTE in one[0]["content"]
    assert ai_chat.HISTORY_SUMMARY_TITLE not in one[0]["content"]


def test_n7_budget_env_parse_invalid_uses_default(monkeypatch):
    monkeypatch.delenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, raising=False)
    assert ai_chat.HISTORY_CHAR_BUDGET_DEFAULT == 24000
    assert ai_chat._history_char_budget() == 24000
    for raw in ("", "  ", "abc", "12x", "-1", "0", "0.5"):
        monkeypatch.setenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, raw)
        assert ai_chat._history_char_budget() == 24000, raw
    monkeypatch.setenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, "123")
    assert ai_chat._history_char_budget() == 123
    monkeypatch.setenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, " 456 ")
    assert ai_chat._history_char_budget() == 456


def test_n7_tiny_budget_empty_history_no_crash(monkeypatch):
    # 空历史正常
    assert ai_chat.build_model_messages("owner", [], "") == [
        {"role": "system", "content": ai_chat.build_system_prompt("owner")}]
    empty = ai_chat.build_model_messages("owner", [], "你好")
    assert [m["role"] for m in empty] == ["system", "user"]
    assert ai_chat.HISTORY_SUMMARY_TITLE not in empty[0]["content"]

    # 预算 1：最新消息连 role+`…` 都放不下 → 全进摘要，不崩，仍只有一条 system
    monkeypatch.setenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, "1")
    tiny = ai_chat.build_model_messages("owner", _n7_history(5, 20), "hi")
    assert [m["role"] for m in tiny] == ["system", "user"]
    assert ai_chat.HISTORY_SUMMARY_TITLE in tiny[0]["content"]
    assert "已压缩 5 条较早消息" in tiny[0]["content"]
    assert tiny[-1] == {"role": "user", "content": "hi"}
    assert _n7_cost(tiny) == 0

    # 预算 5：user(4)+空内容刚好放进 5，标注截断但仍受控
    monkeypatch.setenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, "5")
    five = ai_chat.build_model_messages(
        "owner", [{"role": "user", "content": "C" * 50, "seq": 1}], "q")
    assert [m["role"] for m in five] == ["system", "user", "user"]
    assert five[1]["content"] == ""
    assert _n7_cost(five) <= 5
    assert ai_chat.HISTORY_TRUNCATED_NOTE in five[0]["content"]

    # env=0 视为默认 24000：短历史不裁剪无摘要
    monkeypatch.setenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, "0")
    z = ai_chat.build_model_messages("owner", _n7_history(4), "q")
    assert ai_chat.HISTORY_SUMMARY_TITLE not in z[0]["content"]
    assert len(z) == 1 + 4 + 1


def test_n7_tool_and_system_history_filtered_without_breaking(monkeypatch):
    monkeypatch.setenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, "60")
    hist = [
        {"role": "system", "content": "旧系统提示"},
        {"role": "user", "content": "U" * 30, "seq": 1},
        {"role": "tool", "content": "工具结果" * 10, "tool_call_id": "c1"},
        {"role": "assistant", "content": "回答",
         "tool_calls": [{"id": "c1", "type": "function"}], "seq": 2},
        {"role": "user", "content": "V" * 30, "seq": 3},
        {"role": "assistant", "content": "最近回答", "seq": 4},
    ]
    msgs = ai_chat.build_model_messages("owner", hist, "q")
    assert [m["role"] for m in msgs].count("system") == 1
    assert all(m["role"] in ("user", "assistant") for m in msgs[1:])
    # 历史结构维持纯文本 user/assistant：system/tool 被剔除，tool_calls 不带入历史消息
    assert all(set(m.keys()) == {"role", "content"} for m in msgs[1:])
    assert all("旧系统提示" not in m["content"] and "工具结果" not in m["content"]
               for m in msgs[1:])
    kept = msgs[1:-1]
    assert kept and kept[-1]["content"] == "最近回答"
    assert _n7_cost(msgs) <= 60
    sys_text = msgs[0]["content"]
    assert ai_chat.HISTORY_SUMMARY_TITLE in sys_text
    assert "旧系统提示" not in sys_text and "工具结果" not in sys_text
    # 保留的仍是原顺序后缀（不破坏 user/assistant 先后关系）
    assert [m["content"] for m in kept] == [h["content"] for h in hist[3:6]
                                            if h["role"] in ("user", "assistant")][-len(kept):]


def test_n7_chat_events_budget_summary_not_persisted(chat_db, monkeypatch):
    sid = ai_chat.create_session("owner", {})["session"]["id"]
    for i in range(25):
        role = "user" if i % 2 == 0 else "assistant"
        ai_chat._save_message("owner", sid, role, f"历史{i:02d}-" + "字" * 20, {})
    before = [(m["seq"], m["role"], m["content"]) for m in chat_db.messages]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    monkeypatch.setenv(ai_chat.HISTORY_CHAR_BUDGET_ENV, "300")

    captured: list[list[dict]] = []

    def fake_stream(ep_, messages, tools, on_delta):
        captured.append(copy.deepcopy(messages))
        on_delta("收到")
        return {"content": "收到", "tool_calls": [], "usage": {},
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    # _load_history：默认只取 HISTORY_LIMIT=20 条，附带 seq/created_at；调大后能取全 25 条
    hist_loaded = ai_chat._load_history("owner", sid)
    assert len(hist_loaded) == ai_chat.HISTORY_LIMIT == 20
    assert hist_loaded[0]["seq"] == 6 and hist_loaded[-1]["seq"] == 25
    assert all("created_at" in m for m in hist_loaded)
    monkeypatch.setattr(ai_chat, "HISTORY_LIMIT", 25)
    hist_all = ai_chat._load_history("owner", sid)
    assert len(hist_all) == 25 and hist_all[0]["seq"] == 1
    monkeypatch.setattr(ai_chat, "HISTORY_LIMIT", 20)

    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "本轮"))
    assert events[-1][0] == "done"
    msgs = captured[0]
    assert [m["role"] for m in msgs].count("system") == 1
    sys_text = msgs[0]["content"]
    assert ai_chat.HISTORY_SUMMARY_TITLE in sys_text
    assert "seq 6–" in sys_text
    assert msgs[-1] == {"role": "user", "content": "本轮"}
    kept_body = msgs[1:-1]
    assert kept_body and _n7_cost(msgs) <= 300
    assert kept_body[-1]["content"] == "历史24-" + "字" * 20
    # 落库不变：只在尾部新增本轮 user/assistant，无 system/摘要，老消息 seq/content 原样
    after = [(m["seq"], m["role"], m["content"]) for m in chat_db.messages]
    assert after[:25] == before
    assert [m["seq"] for m in chat_db.messages] == list(range(1, 28))
    assert all(m["role"] != "system" for m in chat_db.messages)
    assert all(ai_chat.HISTORY_SUMMARY_TITLE not in str(m["content"])
               for m in chat_db.messages)
    assert all(ai_chat.HISTORY_SUMMARY_TITLE not in json.dumps(m["meta"], ensure_ascii=False)
               for m in chat_db.messages)

    # chat_once 共用 chat_events/build_model_messages：非流式同样带摘要
    captured.clear()
    out = asyncio.run(ai_chat.chat_once(
        "owner", ai_chat.get_session("owner", sid), "再问一次", "", False))
    assert out["ok"] is True
    assert ai_chat.HISTORY_SUMMARY_TITLE in captured[0][0]["content"]
    assert [m["role"] for m in captured[0]].count("system") == 1


# ── N10：会话搜索增强（多词 AND / 只搜 user+assistant / sort=relevance）──────────

def test_n10_multi_term_and_cross_fields_and_terms_response(chat_db):
    # 会话 A：term1 命中标题、term2 命中消息内容（跨字段 AND 命中）
    sid_a = _n6_new_session("Python 部署笔记")
    ai_chat._save_message("owner", sid_a, "user", "怎么用 FastAPI 起服务")
    ai_chat._save_message("owner", sid_a, "assistant", "用 uvicorn 启动")
    # 会话 B：两个词都在普通消息里
    sid_b = _n6_new_session("普通标题")
    ai_chat._save_message("owner", sid_b, "user", "先写 python 脚本")
    ai_chat._save_message("owner", sid_b, "assistant", "再接入 fastapi 路由")

    # 多空格/大小写：q 原样去首尾空白保留，terms 按空白切分（大小写不敏感去重）
    out = ai_chat.search_sessions("owner", "  Python   FASTAPI  ", 20)
    assert out["ok"] is True
    assert out["q"] == "Python   FASTAPI"
    assert out["terms"] == ["Python", "FASTAPI"]
    assert out["sort"] == "recent"
    assert out["count"] == 2 == len(out["items"])
    assert set(out.keys()) == {"ok", "q", "terms", "sort", "count", "items"}
    ids = [it["session"]["id"] for it in out["items"]]
    assert ids == [sid_b, sid_a]  # 默认 updated_at desc 不变
    by_id = {it["session"]["id"]: it for it in out["items"]}
    # 会话 A：标题命中 python，消息命中 FastAPI → hits 只含命中任一通知消息，snippet 含命中词
    a = by_id[sid_a]
    assert len(a["hits"]) == 1 and a["hits"][0]["seq"] == 1
    assert "fastapi" in a["hits"][0]["snippet"].lower()
    assert set(a["hits"][0]) == {"message_id", "seq", "role", "snippet"}
    assert "router" not in a["hits"][0]["snippet"].lower()
    b = by_id[sid_b]
    assert [h["seq"] for h in b["hits"]] == [1, 2]

    # terms 解析上限：最多 5 词、每词截断 ≤64、大小写不敏感去重
    q6 = "alpha Alpha beta gamma delta epsilon zeta"
    assert ai_chat._search_terms(q6) == ["alpha", "beta", "gamma", "delta", "epsilon"]
    long_word = "x" * 100
    assert ai_chat._search_terms(f"  {long_word}  y ") == ["x" * 64, "y"]
    assert ai_chat._search_terms("   ") == []
    assert ai_chat.SEARCH_MAX_TERMS == 5 and ai_chat.SEARCH_TERM_MAX_LEN == 64
    out5 = ai_chat.search_sessions("owner", q6, 20)
    assert out5["terms"] == ["alpha", "beta", "gamma", "delta", "epsilon"]
    # 第 6 个词 zeta 被丢弃：不参与 AND，不命中也不影响
    assert out5["count"] == 0


def test_n10_missing_one_term_no_match(chat_db):
    sid = _n6_new_session("只含一个词")
    ai_chat._save_message("owner", sid, "user", "这里只有 python")
    # 缺 fastapi → 不命中
    out = ai_chat.search_sessions("owner", "python fastapi", 20)
    assert out["count"] == 0 and out["items"] == []
    assert out["terms"] == ["python", "fastapi"]
    # 跨消息补齐第二个词：同一词可命中任一消息（不要求同一条消息含全部词）
    ai_chat._save_message("owner", sid, "assistant", "这里补上 fastapi")
    out2 = ai_chat.search_sessions("owner", "python fastapi", 20)
    assert [it["session"]["id"] for it in out2["items"]] == [sid]
    assert [h["seq"] for h in out2["items"][0]["hits"]] == [1, 2]
    # 三个词缺一：仍不命中
    assert ai_chat.search_sessions("owner", "python fastapi redis", 20)["items"] == []
    # 标题命中一个词 + 消息没有另一个词 → 不命中
    sid_t = _n6_new_session("redis 入门")
    ai_chat._save_message("owner", sid_t, "user", "与另一个无关")
    assert ai_chat.search_sessions("owner", "redis python", 20)["items"] == []
    # 但标题命中 redis + 消息命中 python → 命中（标题+内容跨字段）
    ai_chat._save_message("owner", sid_t, "user", "其实讲的是 python 客户端")
    hit = ai_chat.search_sessions("owner", "redis python", 20)
    assert [it["session"]["id"] for it in hit["items"]] == [sid_t]
    assert [h["seq"] for h in hit["items"][0]["hits"]] == [2]


def test_n10_wildcards_escape_and_parameterized_sql(chat_db):
    literal = "100%_a\\b"
    sid = _n6_new_session("字面量词")
    ai_chat._save_message("owner", sid, "user", f"{literal} 还有 第二个词 done")
    decoy = _n6_new_session("干扰")
    ai_chat._save_message("owner", decoy, "user", "100Xa b 还有 第二个词 done")

    out = ai_chat.search_sessions("owner", "100%_a\\b  done", 20)
    assert [it["session"]["id"] for it in out["items"]] == [sid]
    assert out["terms"] == ["100%_a\\b", "done"]
    assert "100%_a\\b" in out["items"][0]["hits"][0]["snippet"]

    # SQL 参数化断言：两词各一组参数，分别转义 % _ \，AND 组合；用户输入不进 SQL 文本
    logs = [(s, p) for s, p in chat_db.rows_log if "ilike %s escape" in s]
    sess_sql, sess_params = logs[0]
    esc = "%100\\%\\_a\\\\b%"
    assert sess_sql.count("s.title ilike %s escape") == 2
    assert sess_sql.count(") and (s.title ilike") == 1
    assert sess_params == ("owner", esc, "owner", esc, "%done%", "owner", "%done%", 20)
    assert "100%_a" not in sess_sql and "or 1=1" not in sess_sql
    hits_sql, hits_params = logs[1]
    assert hits_sql.count("content ilike %s escape") == 2
    assert " or " in hits_sql and "role in ('user','assistant')" in hits_sql
    assert hits_params == (sid, "owner", esc, "%done%", 3)

    # 注入串只当字面量：不报错、无命中
    assert ai_chat.search_sessions("owner", "' OR 1=1 -- done", 20)["items"] == []
    # 单 % / _ 仍按字面量跨词 AND
    assert [it["session"]["id"] for it in
            ai_chat.search_sessions("owner", "% _ done", 20)["items"]] == [sid]


def test_n10_role_tool_messages_excluded(chat_db):
    sid = _n6_new_session("普通会话")
    ai_chat._save_message("owner", sid, "user", "alpha 用户提问")
    chat_db.messages.append({
        "id": "cm-tool-n10", "session_id": sid, "user_id": "owner", "seq": 2,
        "role": "tool", "content": "beta 工具内部长文本 secretword", "meta": {},
        "created_at": _now(),
    })
    ai_chat._save_message("owner", sid, "assistant", "gamma 助手回复")

    # 只在 role=tool 消息里的词不命中（单独或作为 AND 的一词）
    assert ai_chat.search_sessions("owner", "secretword", 20)["items"] == []
    assert ai_chat.search_sessions("owner", "alpha secretword", 20)["items"] == []
    assert ai_chat.search_sessions("owner", "alpha beta", 20)["items"] == []

    # 命中 user/assistant 时才返回；hits 里不出现 role=tool 行
    out = ai_chat.search_sessions("owner", "alpha gamma", 20)
    assert [it["session"]["id"] for it in out["items"]] == [sid]
    hits = out["items"][0]["hits"]
    assert [h["seq"] for h in hits] == [1, 3]
    assert [h["role"] for h in hits] == ["user", "assistant"]
    assert all("secretword" not in h["snippet"] for h in hits)

    # 搜索 SQL 明确带 role in ('user','assistant') 过滤（会话 SQL 的 exists 与 hits SQL）
    logs = [s for s, _p in chat_db.rows_log if "ilike %s escape" in s]
    assert logs and all("m.role in ('user','assistant')" in s or
                        "role in ('user','assistant')" in s for s in logs)


def test_n10_snippet_first_matching_term_and_hits_limit(chat_db):
    sid = _n6_new_session("摘要测试")
    # 内容里 beta 先出现（idx=100），alpha 后出现（idx=170）→ snippet 取最先命中的 beta 上下文
    content_1 = "前" * 100 + "beta" + "中" * 65 + "alpha" + "后" * 100
    ai_chat._save_message("owner", sid, "user", content_1)              # seq 1
    # 只含 alpha（另一个词在别的消息里）
    ai_chat._save_message("owner", sid, "assistant", "这里只讲 alpha")   # seq 2
    ai_chat._save_message("owner", sid, "user", "又一条 beta 与 alpha")  # seq 3
    ai_chat._save_message("owner", sid, "assistant", "第四条 alpha beta")  # seq 4
    ai_chat._save_message("owner", sid, "user", "第五条 alpha")           # seq 5 超出 3 条

    out = ai_chat.search_sessions("owner", "alpha beta", 20)
    assert out["count"] == 1
    hits = out["items"][0]["hits"]
    assert [h["seq"] for h in hits] == [1, 2, 3]  # 每会话仍 ≤3 条，seq asc
    assert ai_chat.SEARCH_HITS_LIMIT == 3
    assert all(len(h["snippet"]) <= ai_chat.SEARCH_SNIPPET_MAX == 180 for h in hits)
    s1 = hits[0]["snippet"]
    assert s1.startswith("…") and s1.endswith("…")
    assert "beta" in s1 and "alpha" not in s1  # 不被后面的词覆盖
    # 单独函数：最先命中词（同位置取词序靠前）
    assert ai_chat._search_snippet(content_1, ["alpha", "beta"]).find("beta") >= 0
    assert "alpha" not in ai_chat._search_snippet(content_1, ["alpha", "beta"])
    both_far = "z" * 130 + "alpha" + "z" * 130 + "beta"
    snip = ai_chat._search_snippet(both_far, ["alpha", "beta"])
    assert "alpha" in snip and "beta" not in snip  # alpha 位置更靠前
    same = "x" * 120 + "pq" + "y" * 120
    assert "pq" in ai_chat._search_snippet(same, ["q", "p"])  # p 位置更靠前
    # 兼容 N6：q 为 str 时行为不变
    assert "PyThOn" in ai_chat._search_snippet("前" * 400 + "PyThOn" + "后" * 400, "python")
    # 仅标题命中时 hits 为空；snippet 长度受控
    sid_t = _n6_new_session("alpha beta 标题")
    ot = ai_chat.search_sessions("owner", "alpha beta", 20)
    assert sid_t in [it["session"]["id"] for it in ot["items"]]
    assert {it["session"]["id"]: it for it in ot["items"]}[sid_t]["hits"] == []


def test_n10_sort_relevance_vs_default_recent(chat_db):
    # old：标题同时含两词（标题命中词数 2），内容也覆盖两词 → 相关度高
    old = _n6_new_session("Alpha Beta 双词标题")
    ai_chat._save_message("owner", old, "user", "alpha beta 同条内容")
    # mid：标题不含，内容两条各命中一词 → 中等
    mid = _n6_new_session("普通标题二")
    ai_chat._save_message("owner", mid, "user", "只有 alpha")
    ai_chat._save_message("owner", mid, "assistant", "只有 beta")
    # new：最后更新，标题不含，单条内容含两词
    new = _n6_new_session("最新会话")
    ai_chat._save_message("owner", new, "user", "最新一条同时有 alpha beta")

    base = ai_chat.search_sessions("owner", "alpha beta", 20)
    assert [it["session"]["id"] for it in base["items"]] == [new, mid, old]
    assert base["sort"] == "recent"
    assert ai_chat.search_sessions("owner", "alpha beta", 20, "recent") == base
    # 未知 sort 值按 recent 容错（不报错）
    weird = ai_chat.search_sessions("owner", "alpha beta", 20, "weird")
    assert weird["sort"] == "recent"
    assert [it["session"]["id"] for it in weird["items"]] == [new, mid, old]

    rel = ai_chat.search_sessions("owner", "alpha beta", 20, "relevance")
    assert rel["sort"] == "relevance"
    # old：标题 2 词×2 + 内容 2 词 = 6；mid/new 都=2，同分 hits 多者（mid 2 条）在前
    assert [it["session"]["id"] for it in rel["items"]] == [old, mid, new]
    # 排序后返回项仍只有 session/hits（无内部 _score 泄露）
    assert all(set(it) == {"session", "hits"} for it in rel["items"])
    # limit 在 relevance 下仍生效，count=len(items)≤limit
    rel1 = ai_chat.search_sessions("owner", "alpha beta", 1, "relevance")
    assert rel1["count"] == 1 and rel1["items"][0]["session"]["id"] == old
    # 无命中时 terms/sort 仍返回
    none = ai_chat.search_sessions("owner", "alpha nomatch", 20, "relevance")
    assert none == {"ok": True, "q": "alpha nomatch", "terms": ["alpha", "nomatch"],
                    "sort": "relevance", "count": 0, "items": []}


def test_n10_route_passes_terms_and_sort(chat_db):
    sid = _n6_new_session("路由增强")
    ai_chat._save_message("owner", sid, "user", "多词 alpha beta")
    mcp, _app = _n6_app()
    handler = mcp.routes[("/console/api/ai/chat/sessions/search", "GET")]

    req = _FakeReq(query_params={"q": "alpha beta", "limit": "10", "sort": "relevance"})
    resp = asyncio.run(handler(req))
    assert resp.status_code == 200
    data = json.loads(resp.body.decode("utf-8"))
    assert data["ok"] is True and data["terms"] == ["alpha", "beta"]
    assert data["sort"] == "relevance" and data["count"] == 1
    assert data["items"][0]["session"]["id"] == sid

    # q 空白仍 400；缺 sort 走 recent
    bad = asyncio.run(handler(_FakeReq(query_params={"q": "   "})))
    assert bad.status_code == 400
    assert json.loads(bad.body.decode("utf-8")) == {"ok": False, "error": "q 必填"}
    ok = asyncio.run(handler(_FakeReq(query_params={"q": "alpha"})))
    assert ok.status_code == 200
    assert json.loads(ok.body.decode("utf-8"))["sort"] == "recent"


# ── N11：技能只读工具 skill_search / skill_get 本地执行（复用 app/skills.py，不 enqueue）──

def test_n11_skill_search_local_tool_loop(chat_db, monkeypatch):
    from app import skills as skills_mod

    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    monkeypatch.setattr(agent_run, "enqueue",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("skill_search 不应 enqueue/走 winTool")))
    seen_recall: list[dict] = []

    def fake_recall(query, category="", limit=3, user_id=None, record=True,
                    source="mcp", conversation_id=""):
        seen_recall.append({"query": query, "limit": limit, "uid": user_id,
                            "record": record, "source": source})
        return {"ok": True, "query": query, "candidates": [
            {"id": f"local/skill-{i}", "title": f"技能{i}",
             "description": "描述" * 250, "when_to_use": "x", "enabled": True}
            for i in range(8)
        ]}

    monkeypatch.setattr(skills_mod, "recall", fake_recall)
    monkeypatch.setattr(skills_mod, "list_skills",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("recall 有候选时不应再调 list_skills")))
    calls: list[list[dict]] = []

    def fake_stream(ep_, messages, tools, on_delta):
        calls.append(copy.deepcopy(messages))
        if len(calls) == 1:
            assert any(t["function"]["name"] == "skill_search" for t in tools)
            return {"content": "", "tool_calls": [{
                "id": "tc-sk-1", "name": "skill_search",
                "arguments": json.dumps({"query": "审查 PR", "limit": 99}),
            }], "usage": {}, "finish_reason": "tool_calls"}
        on_delta("已找到相关技能")
        return {"content": "已找到相关技能", "tool_calls": [],
                "usage": {}, "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "有没有审查 PR 的技能"))
    assert [e for e, _ in events] == ["start", "tool", "tool", "delta", "done"]
    t_start, t_done = events[1][1], events[2][1]
    assert t_start["status"] == "start" and t_start["name"] == "skill_search"
    assert t_done["status"] == "done" and t_done["call_id"] == "tc-sk-1"
    res = t_done["result"]
    assert res["ok"] is True and res["tool"] == "skill_search"
    assert res["truncated"] is False and len(res["text"]) <= 2000
    assert set(res.keys()) == {"ok", "tool", "text", "truncated"}
    items = json.loads(res["text"])
    assert len(items) == 5                       # limit 99 clamp 到 5
    for i, it in enumerate(items):
        assert it["name"] == f"local/skill-{i}" and it["slug"] == f"skill-{i}"
        assert it["title"] == f"技能{i}"
        assert len(it["snippet"]) <= 300 and len(it["snippet"]) > 0
    # 权限口径：复用 skills.recall，透传 owner + record + source
    assert seen_recall == [{"query": "审查 PR", "limit": 5, "uid": "owner",
                            "record": True, "source": "ai_chat"}]
    # 第二轮模型收到 role=tool 结果继续生成最终回答
    tool_msgs = [m for m in calls[1] if m.get("role") == "tool"]
    assert len(tool_msgs) == 1 and tool_msgs[0]["tool_call_id"] == "tc-sk-1"
    assert json.loads(tool_msgs[0]["content"])["tool"] == "skill_search"
    assert events[-1][1]["message"]["content"] == "已找到相关技能"
    assert events[-1][1]["message"]["meta"]["tool_events"][0]["status"] == "done"


def test_n11_skill_search_default_limit_no_results_and_truncation(monkeypatch):
    from app import skills as skills_mod

    seen_limits: list[int] = []
    seen_list: list[dict] = []

    def fake_recall(query, category="", limit=3, user_id=None, **kw):
        seen_limits.append(limit)
        return {"ok": True, "candidates": [
            {"id": f"local/s{i}", "title": f"t{i}", "description": "d"}
            for i in range(5)]}

    monkeypatch.setattr(skills_mod, "recall", fake_recall)
    r1 = ai_chat._run_skill_tool("owner", "skill_search", {"query": "x"})
    r2 = ai_chat._run_skill_tool("owner", "skill_search", {"query": "x", "limit": 99})
    r3 = ai_chat._run_skill_tool("owner", "skill_search", {"query": "x", "limit": 0})
    assert seen_limits == [3, 5, 3]              # 默认 3，上限 5，0/非法回落默认
    assert r1["ok"] and len(json.loads(r1["text"])) == 3
    assert r2["ok"] and len(json.loads(r2["text"])) == 5
    assert r1["truncated"] is False and len(r1["text"]) <= 2000

    # recall 无候选 → 退回 list_skills(q, enabled=on, user_id=owner)；仍无 → 未找到相关技能
    monkeypatch.setattr(skills_mod, "recall",
                        lambda *a, **k: {"ok": True, "candidates": []})

    def fake_list(q="", enabled="all", limit=200, user_id=None, **kw):
        seen_list.append({"q": q, "enabled": enabled, "limit": limit, "uid": user_id})
        return {"ok": True, "total": 0, "items": []}

    monkeypatch.setattr(skills_mod, "list_skills", fake_list)
    r4 = ai_chat._run_skill_tool("owner", "skill_search", {"query": "无关"})
    assert r4 == {"ok": True, "tool": "skill_search", "text": "未找到相关技能",
                  "truncated": False}
    assert seen_list == [{"q": "无关", "enabled": "on", "limit": 3, "uid": "owner"}]
    r5 = ai_chat._run_skill_tool("owner", "skill_search", {"query": "  "})
    assert r5["ok"] is False and r5["tool"] == "skill_search" and "query" in r5["error"]

    # 总文本截断 ≤2000 并标 truncated（标题长 + 摘要≤300）
    monkeypatch.setattr(skills_mod, "recall", lambda *a, **k: {"ok": True, "candidates": [
        {"id": f"local/long-{i}", "title": "标" * 300, "description": "摘" * 500}
        for i in range(5)]})
    r6 = ai_chat._run_skill_tool("owner", "skill_search", {"query": "x", "limit": 5})
    assert r6["ok"] is True and r6["truncated"] is True
    assert len(r6["text"]) == 2000


def test_n11_skill_get_local_tool_done_error_and_truncation(chat_db, monkeypatch):
    from app import skills as skills_mod

    sid = ai_chat.create_session("owner", {})["session"]["id"]
    ep = _EP()
    monkeypatch.setattr(ai_chat, "resolve_chat_endpoint",
                        lambda uid, req, sess: (ep, "mdl-fake", ""))
    monkeypatch.setattr(agent_run, "enqueue",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("skill_get 不应 enqueue/走 winTool")))
    seen_get: list[dict] = []
    secret_body = "SECRET-SKILL-BODY " + ("步骤" * 1500)

    def fake_get(skill_id, user_id=None, record=True, action="load", query="",
                 source="mcp", conversation_id="", project=""):
        seen_get.append({"id": skill_id, "uid": user_id, "record": record,
                         "action": action, "source": source})
        if skill_id == "local/ok":
            return {"ok": True, "id": skill_id, "title": "好技能", "enabled": True,
                    "body": secret_body}
        if skill_id == "local/off":
            return {"ok": True, "id": skill_id, "title": "停用技能", "enabled": False,
                    "body": "不应返回"}
        if skill_id == "local/empty":
            return {"ok": True, "id": skill_id, "title": "空技能", "enabled": True,
                    "body": "  ", "description": ""}
        return {"ok": False, "error": f"skill 不存在: {skill_id}"}

    monkeypatch.setattr(skills_mod, "get_skill", fake_get)
    monkeypatch.setattr(skills_mod, "list_skills",
                        lambda *a, **k: {"ok": True, "items": []})
    calls: list[list[dict]] = []

    def fake_stream(ep_, messages, tools, on_delta):
        calls.append(copy.deepcopy(messages))
        if len(calls) == 1:
            return {"content": "", "tool_calls": [
                {"id": "tc-sg-1", "name": "skill_get",
                 "arguments": json.dumps({"name": "local/ok"})},
                {"id": "tc-sg-2", "name": "skill_get",
                 "arguments": json.dumps({"name": "local/missing"})},
                {"id": "tc-sg-3", "name": "skill_get",
                 "arguments": json.dumps({"name": ""})},
                {"id": "tc-sg-4", "name": "skill_get",
                 "arguments": json.dumps({"name": "local/off"})},
                {"id": "tc-sg-5", "name": "skill_get",
                 "arguments": json.dumps({"name": "local/empty"})},
            ], "usage": {}, "finish_reason": "tool_calls"}
        on_delta("已读技能")
        return {"content": "已读技能", "tool_calls": [], "usage": {},
                "finish_reason": "stop"}

    monkeypatch.setattr(ai_chat, "_stream_model", fake_stream)
    events = _collect(ai_chat.chat_events(
        "owner", ai_chat.get_session("owner", sid), "用一下好技能"))
    assert [e for e, _ in events] == ["start"] + ["tool"] * 10 + ["delta", "done"]
    tool_evs = [d for e, d in events if e == "tool"]
    assert [d["status"] for d in tool_evs] == [
        "start", "done", "start", "error", "start", "error",
        "start", "error", "start", "error"]

    done1 = tool_evs[1]
    assert done1["call_id"] == "tc-sg-1" and done1["result"]["ok"] is True
    assert done1["result"]["tool"] == "skill_get" and done1["result"]["truncated"] is True
    assert len(done1["result"]["text"]) == 2000
    assert set(done1["result"].keys()) == {"ok", "tool", "text", "truncated"}
    assert "好技能" in done1["result"]["text"]

    err2 = tool_evs[3]
    assert err2["call_id"] == "tc-sg-2" and err2["result"]["ok"] is False
    assert "技能不存在" in err2["error"] and err2["error"] == err2["result"]["error"]
    assert "name" in tool_evs[5]["error"]           # 空名本地拒绝，不调 skills
    assert "停用" in tool_evs[7]["error"]            # disabled 不返回正文
    assert "空" in tool_evs[9]["error"]
    # 权限口径：get_skill 透传 owner + record + source，且空名不调用
    assert [g["id"] for g in seen_get] == ["local/ok", "local/missing", "local/off", "local/empty"]
    assert all(g["uid"] == "owner" and g["record"] is True
               and g["source"] == "ai_chat" and g["action"] == "load" for g in seen_get)

    # 5 个 tool_call 的结果按 tool_call_id 回传第二轮模型
    got_tool = [m for m in calls[1] if m.get("role") == "tool"]
    assert [m["tool_call_id"] for m in got_tool] == [
        "tc-sg-1", "tc-sg-2", "tc-sg-3", "tc-sg-4", "tc-sg-5"]
    assert json.loads(got_tool[0]["content"])["ok"] is True
    assert json.loads(got_tool[1]["content"])["ok"] is False
    # 技能正文不落 ai_chat_message：SSE 事件带 text，但落库 meta.tool_events 去掉了 text
    meta_ev = events[-1][1]["message"]["meta"]["tool_events"]
    assert meta_ev[0]["status"] == "done" and "text" not in meta_ev[0]["result"]
    assert meta_ev[0]["result"]["ok"] is True and meta_ev[0]["result"]["tool"] == "skill_get"
    for m in chat_db.messages:
        assert "SECRET-SKILL-BODY" not in str(m.get("content") or "")
        assert "SECRET-SKILL-BODY" not in json.dumps(m.get("meta"), ensure_ascii=False)
    assert all(m["role"] in ("user", "assistant") for m in chat_db.messages)
    hist = ai_chat._load_history("owner", sid)
    assert all("SECRET-SKILL-BODY" not in str(m.get("content") or "") for m in hist)


def test_n11_skill_get_slug_resolution_and_exceptions(monkeypatch):
    from app import skills as skills_mod

    seen: list[str] = []

    def fake_get(skill_id, **kw):
        seen.append(skill_id)
        if skill_id == "local/my-skill":
            return {"ok": True, "id": skill_id, "title": "我的技能", "enabled": True,
                    "body": "正文内容"}
        return {"ok": False, "error": f"skill 不存在: {skill_id}"}

    def fake_list(q="", **kw):
        return {"ok": True, "items": [
            {"id": "local/other", "title": "别的"},
            {"id": "local/my-skill", "title": "我的技能"},
        ]}

    monkeypatch.setattr(skills_mod, "get_skill", fake_get)
    monkeypatch.setattr(skills_mod, "list_skills", fake_list)
    r = ai_chat._run_skill_tool("owner", "skill_get", {"name": "my-skill"})
    assert r["ok"] is True and r["tool"] == "skill_get" and r["truncated"] is False
    assert "正文内容" in r["text"] and "我的技能" in r["text"]
    assert seen == ["my-skill", "local/my-skill"]
    # 按 title 也能解析到 id
    r2 = ai_chat._run_skill_tool("owner", "skill_get", {"name": "我的技能"})
    assert r2["ok"] is True and "正文内容" in r2["text"]

    # 异常 → 可读 error，不抛
    def boom(*a, **k):
        raise RuntimeError("db down")

    monkeypatch.setattr(skills_mod, "recall", boom)
    e1 = ai_chat._run_skill_tool("owner", "skill_search", {"query": "x"})
    assert e1["ok"] is False and e1["tool"] == "skill_search"
    assert "技能工具执行异常" in e1["error"] and "db down" not in e1["error"]
    monkeypatch.setattr(skills_mod, "get_skill", boom)
    e2 = ai_chat._run_skill_tool("owner", "skill_get", {"name": "x"})
    assert e2["ok"] is False and e2["tool"] == "skill_get" and e2["error"]
    e3 = ai_chat._run_skill_tool("owner", "skill_nope", {})
    assert e3["ok"] is False and "未知技能工具" in e3["error"]


def test_n11_skill_tools_schema_system_prompt_and_not_wintool():
    assert ai_chat.SKILL_TOOL_NAMES == frozenset({"skill_search", "skill_get"})
    assert ai_chat.SKILL_SEARCH_DEFAULT_LIMIT == 3
    assert ai_chat.SKILL_SEARCH_MAX_LIMIT == 5
    assert ai_chat.SKILL_TOOL_SNIPPET_MAX == 300 and ai_chat.SKILL_TOOL_TEXT_MAX == 2000
    names = {t["function"]["name"] for t in ai_chat.AI_TOOLS}
    assert {"skill_search", "skill_get"} <= names
    assert {"skill_search", "skill_get"} <= set(ai_chat.TOOL_NAMES)
    ss = [t["function"] for t in ai_chat.AI_TOOLS
          if t["function"]["name"] == "skill_search"][0]
    assert ss["parameters"]["required"] == ["query"]
    assert ss["parameters"]["properties"]["query"]["type"] == "string"
    assert ss["parameters"]["properties"]["limit"]["type"] == "integer"
    sg = [t["function"] for t in ai_chat.AI_TOOLS
          if t["function"]["name"] == "skill_get"][0]
    assert sg["parameters"]["required"] == ["name"]
    assert sg["parameters"]["properties"]["name"]["type"] == "string"
    assert "skill_search" in ai_chat.SYSTEM_PROMPT_BASE
    assert "skill_get" in ai_chat.SYSTEM_PROMPT_BASE
    # 不加入 winTool 审批白名单；既有 4 个 win_* 工具不动
    for n in ("skill_search", "skill_get"):
        assert n not in approval.AI_CHAT_READONLY_TOOLS
        assert approval.check(n, {}, "")[0] != approval.ALLOW
    for n in ("win_list_dir", "win_read_file", "win_list_processes", "win_shell"):
        assert n in names and n in approval.AI_CHAT_READONLY_TOOLS


# ── N12：OpenAI GET /v1/models（只读、仅 enabled、去重排序、401 形状、脱敏）───

def _n12_app():
    mcp = _FakeMCP()
    ai_chat.register_ai_chat(mcp)
    fn = mcp.routes[("/v1/models", "GET")]
    app = Starlette(routes=[Route("/v1/models", fn, methods=["GET"])])
    return mcp, app, fn


def test_n12_models_route_auth_shape_sort_dedupe_no_secrets(chat_db, monkeypatch):
    chat_db.models.update({
        "mdl-1": {"id": "mdl-1", "vendor_id": "vend-a", "model_id": "zeta-model",
                  "label": "Z", "enabled": True},
        "mdl-2": {"id": "mdl-2", "vendor_id": "vend-b", "model_id": "alpha-model",
                  "label": "A", "enabled": True},
        "mdl-3": {"id": "mdl-3", "vendor_id": "vend-b", "model_id": "zeta-model",
                  "label": "Z2", "enabled": True},
        "mdl-4": {"id": "mdl-4", "vendor_id": "vend-a", "model_id": "off-model",
                  "label": "O", "enabled": False},
        "mdl-5": {"id": "mdl-5", "vendor_id": "vend-a", "model_id": "", "label": "",
                  "enabled": True},
    })
    chat_db.vendor_names["vend-a"] = "供应商A"
    chat_db.vendor_names["vend-b"] = "供应商B"
    monkeypatch.setattr(service, "resolve_user", _n4_fake_resolve_user)
    mcp, app, _fn = _n12_app()
    registered = {p for p, _m in mcp.routes}
    assert "/v1/models" in registered and ("/v1/models", "GET") in mcp.routes
    assert ("/v1/chat/completions", "POST") in mcp.routes
    for p in ("/console/api/ai/chat/sessions", "/console/api/ai/chat/sessions/search"):
        assert p in registered

    # 根路径 /v1/models 不进 ConsoleAuthMiddleware，由 handler 回 OpenAI 错误形状
    monkeypatch.setattr(console_auth, "auth_configured", lambda: True)
    monkeypatch.setattr(console_auth, "audit", lambda **kw: None)
    app.add_middleware(ConsoleAuthMiddleware)
    with TestClient(app) as c:
        for hdr in ({}, {"Authorization": "Bearer wrong-key"}, {"x-api-key": "other-key"}):
            r = c.get("/v1/models", headers=hdr)
            assert r.status_code == 401, r.text
            err = r.json()["error"]
            assert err["type"] == "invalid_request_error" and err["code"] == "invalid_api_key"
            assert err["param"] is None and "message" in err and "ok" not in r.json()
        for hdr in ({"Authorization": "Bearer owner-key-secret"},
                    {"x-api-key": "owner-key-secret"}):
            r = c.get("/v1/models", headers=hdr)
            assert r.status_code == 200, r.text
            body = r.json()
            assert set(body.keys()) == {"object", "data"}
            assert body["object"] == "list"
            assert [m["id"] for m in body["data"]] == ["alpha-model", "zeta-model"]
            assert body["data"][0] == {"id": "alpha-model", "object": "model",
                                       "created": 0, "owned_by": "vend-b"}
            assert body["data"][1] == {"id": "zeta-model", "object": "model",
                                       "created": 0, "owned_by": "vend-a"}
            # 仅 enabled、去重（mdl-3 同 id 不重复）、无 mdL 主键/敏感字段
            text = r.text
            assert "off-model" not in text
            for bad in ("owner-key-secret", "sk-", "base_url", "api_key", "key_masked",
                        "mdl-1", "mdl-3", "供应商A"):
                assert bad not in text and bad not in str(dict(r.headers))
        # ?vendor_id= 过滤 + 空列表 200
        r = c.get("/v1/models?vendor_id=vend-a",
                  headers={"Authorization": "Bearer owner-key-secret"})
        assert r.status_code == 200
        assert [m["id"] for m in r.json()["data"]] == ["zeta-model"]
        r = c.get("/v1/models?vendor_id=vend-none",
                  headers={"Authorization": "Bearer owner-key-secret"})
        assert r.status_code == 200 and r.json() == {"object": "list", "data": []}


def test_n12_models_empty_list_and_lookup_failure_shape(chat_db, monkeypatch):
    monkeypatch.setattr(service, "resolve_user", _n4_fake_resolve_user)
    _mcp, app, _fn = _n12_app()
    hdr = {"Authorization": "Bearer owner-key-secret"}
    with TestClient(app) as c:
        r = c.get("/v1/models", headers=hdr)
        assert r.status_code == 200 and r.json() == {"object": "list", "data": []}
        # 查询异常 → 500 OpenAI 错误形状（不回显内部细节）
        monkeypatch.setattr(ai_chat, "_rows",
                            lambda *a, **k: (_ for _ in ()).throw(RuntimeError("db down key=sk-x")))
        r = c.get("/v1/models", headers=hdr)
        assert r.status_code == 500
        err = r.json()["error"]
        assert err["type"] == "api_error" and err["code"] == "model_lookup_failed"
        assert "sk-x" not in r.text and "db down" not in r.text


# ── N16：模型用量统计 GET /console/api/ai/usage ──────────────────────────────

def _n16_rows():
    return [
        {"session_id": "cs-1", "model_id": "mdl-a", "vendor_id": "v-a",
         "day": "2026-12-24", "prompt_tokens": 10, "completion_tokens": 5,
         "total_tokens": 15, "cancelled": False},
        {"session_id": "cs-1", "model_id": "mdl-a", "vendor_id": "v-a",
         "day": "2026-12-25", "prompt_tokens": 20, "completion_tokens": 10,
         "total_tokens": None, "cancelled": True},          # total 缺失 → 20+10=30
        {"session_id": "cs-2", "model_id": "mdl-b", "vendor_id": "v-b",
         "day": "2026-12-25", "prompt_tokens": 7, "completion_tokens": 3,
         "total_tokens": 10, "cancelled": False},
        {"session_id": "cs-2", "model_id": "", "vendor_id": "",
         "day": "2026-12-23", "prompt_tokens": 0, "completion_tokens": 0,
         "total_tokens": None, "cancelled": True},           # key → unknown，total 0
    ]


def test_n16_usage_groups_model_session_day_vendor_aggregation_and_sort(chat_db, monkeypatch):
    calls = []

    def fake_fetch(uid, days):
        calls.append((uid, days))
        return _n16_rows()

    monkeypatch.setattr(ai_chat, "_fetch_usage_rows", fake_fetch)
    expected_totals = {"messages": 4, "prompt_tokens": 37, "completion_tokens": 18,
                       "total_tokens": 55, "cancelled_messages": 2}

    out = ai_chat.usage_summary("owner", None, None)
    assert calls == [("owner", 7)]
    assert out["ok"] is True and out["days"] == 7 and out["group"] == "model"
    assert out["totals"] == expected_totals
    # model：total_tokens desc, key asc；key=meta.model_id，缺失/空 → unknown
    assert out["buckets"] == [
        {"key": "mdl-a", "messages": 2, "prompt_tokens": 30,
         "completion_tokens": 15, "total_tokens": 45},
        {"key": "mdl-b", "messages": 1, "prompt_tokens": 7,
         "completion_tokens": 3, "total_tokens": 10},
        {"key": "unknown", "messages": 1, "prompt_tokens": 0,
         "completion_tokens": 0, "total_tokens": 0},
    ]

    sess = ai_chat.usage_summary("owner", 7, "session")
    assert sess["group"] == "session" and sess["totals"] == expected_totals
    assert [(b["key"], b["messages"], b["total_tokens"]) for b in sess["buckets"]] == [
        ("cs-1", 2, 45), ("cs-2", 2, 10)]

    vend = ai_chat.usage_summary("owner", 7, "vendor")
    assert [(b["key"], b["messages"], b["total_tokens"]) for b in vend["buckets"]] == [
        ("v-a", 2, 45), ("v-b", 1, 10), ("unknown", 1, 0)]

    day = ai_chat.usage_summary("owner", 7, "day")
    # day 按 key(YYYY-MM-DD) asc，与 tokens 大小无关
    assert day["buckets"] == [
        {"key": "2026-12-23", "messages": 1, "prompt_tokens": 0,
         "completion_tokens": 0, "total_tokens": 0},
        {"key": "2026-12-24", "messages": 1, "prompt_tokens": 10,
         "completion_tokens": 5, "total_tokens": 15},
        {"key": "2026-12-25", "messages": 2, "prompt_tokens": 27,
         "completion_tokens": 13, "total_tokens": 40},
    ]

    # 每个 group：bucket 字段集固定、各项求和 == totals（不重不漏）
    for grp in ("model", "session", "day", "vendor"):
        o = ai_chat.usage_summary("owner", 7, grp)
        assert set(o) == {"ok", "days", "group", "totals", "buckets"}
        for b in o["buckets"]:
            assert set(b) == {"key", "messages", "prompt_tokens",
                              "completion_tokens", "total_tokens"}
        for metric in ("messages", "prompt_tokens", "completion_tokens", "total_tokens"):
            assert sum(b[metric] for b in o["buckets"]) == o["totals"][metric], (grp, metric)
    # 未传 uid → DEFAULT_USER(owner)
    assert ai_chat.usage_summary("", 7, "model")["ok"] is True
    assert calls[-1] == ("owner", 7)


def test_n16_usage_empty_and_dirty_values_do_not_crash(chat_db, monkeypatch):
    monkeypatch.setattr(ai_chat, "_fetch_usage_rows", lambda uid, days: [])
    assert ai_chat.usage_summary("owner", 7, "model") == {
        "ok": True, "days": 7, "group": "model",
        "totals": {"messages": 0, "prompt_tokens": 0, "completion_tokens": 0,
                   "total_tokens": 0, "cancelled_messages": 0},
        "buckets": [],
    }

    dirty = [
        # 数字串可接受；completion 非数字 → 0；total 非数字 → 回落 12+0
        {"session_id": "cs-d", "model_id": "mdl-d", "day": "2026-12-25",
         "prompt_tokens": "12", "completion_tokens": "abc", "total_tokens": "oops"},
        # 负数/None/bool → 0；cancelled 字符串 "true" 算取消
        {"session_id": "cs-d", "model_id": "mdl-d", "day": "2026-12-25",
         "prompt_tokens": -5, "completion_tokens": None, "total_tokens": True,
         "cancelled": "true"},
        # total=0 是有效值，不回落（保留 0）
        {"session_id": "cs-d", "model_id": "mdl-d", "day": "2026-12-25",
         "prompt_tokens": 4, "completion_tokens": 6, "total_tokens": 0},
        "garbage", None, 123,
        # 缺 key：model_id/day/session_id 空 → unknown；float 非整 → 0
        {"prompt_tokens": True, "completion_tokens": 2.5, "total_tokens": 3.5},
    ]
    monkeypatch.setattr(ai_chat, "_fetch_usage_rows", lambda uid, days: dirty)
    out = ai_chat.usage_summary("owner", 7, "model")
    # 非 dict 行跳过；4 条有效行
    assert out["totals"] == {"messages": 4, "prompt_tokens": 16,
                             "completion_tokens": 6, "total_tokens": 12,
                             "cancelled_messages": 1}
    assert out["buckets"] == [
        {"key": "mdl-d", "messages": 3, "prompt_tokens": 16,
         "completion_tokens": 6, "total_tokens": 12},
        {"key": "unknown", "messages": 1, "prompt_tokens": 0,
         "completion_tokens": 0, "total_tokens": 0},
    ]
    # 缺 key 的维度都落 unknown 不炸
    day = ai_chat.usage_summary("owner", 7, "day")
    assert [(b["key"], b["messages"]) for b in day["buckets"]] == [
        ("2026-12-25", 3), ("unknown", 1)]
    sess = ai_chat.usage_summary("owner", 7, "session")
    assert [(b["key"], b["messages"]) for b in sess["buckets"]] == [
        ("cs-d", 3), ("unknown", 1)]
    vend = ai_chat.usage_summary("owner", 7, "vendor")
    assert [(b["key"], b["messages"], b["total_tokens"]) for b in vend["buckets"]] == [
        ("unknown", 4, 12)]


def test_n16_usage_days_default_clamp_and_invalid(chat_db, monkeypatch):
    calls = []

    def fake_fetch(uid, days):
        calls.append((uid, days))
        return []

    monkeypatch.setattr(ai_chat, "_fetch_usage_rows", fake_fetch)
    cases = [
        (None, 7), ("", 7), ("  ", 7), ("abc", 7), ("7.5", 7), (True, 7), (False, 7),
        (0, 1), (-3, 1), (1, 1), (7, 7), (90, 90), (91, 90), (999, 90),
        ("14", 14), (" 30 ", 30), ("91", 90), ("0", 1),
    ]
    for raw, want in cases:
        calls.clear()
        out = ai_chat.usage_summary("owner", raw, "model")
        assert out["days"] == want, (raw, out["days"])
        assert calls == [("owner", want)], (raw, calls)
    assert ai_chat.USAGE_DEFAULT_DAYS == 7
    assert (ai_chat.USAGE_MIN_DAYS, ai_chat.USAGE_MAX_DAYS) == (1, 90)


def test_n16_usage_group_invalid_raises_and_normalizes(chat_db, monkeypatch):
    calls = []
    monkeypatch.setattr(ai_chat, "_fetch_usage_rows",
                        lambda uid, days: calls.append((uid, days)) or _n16_rows())
    for bad in ("bogus", "models", "user", "vendor2", "模型"):
        calls.clear()
        with pytest.raises(ValueError) as ei:
            ai_chat.usage_summary("owner", 7, bad)
        assert "group" in str(ei.value)
        assert calls == []  # 非法 group 在取数前就拒，不执行 SQL
    for raw, want in ((None, "model"), ("", "model"), ("   ", "model"),
                      ("MODEL", "model"), (" Session ", "session"),
                      ("DAY", "day"), ("Vendor", "vendor")):
        out = ai_chat.usage_summary("owner", 7, raw)
        assert out["group"] == want, raw
    assert ai_chat.USAGE_GROUPS == ("model", "session", "day", "vendor")


def test_n16_usage_sql_parameterized_structure_and_no_interpolation(chat_db, monkeypatch):
    seen = []

    def rec(sql, params=()):
        seen.append((sql, tuple(params)))
        return []

    monkeypatch.setattr(ai_chat, "_rows", rec)
    out = ai_chat.usage_summary("owner", 7, "model")
    assert out["totals"]["messages"] == 0 and out["buckets"] == []
    assert len(seen) == 1
    sql, params = seen[0]
    assert params == ("owner", "7")
    assert sql.count("%s") == 2 == len(params)
    low = " ".join(sql.split()).lower()
    # owner 隔离 + assistant + meta.usage 对象 + 时间窗都是固定 SQL/参数
    assert "from mem.ai_chat_message m" in low
    assert "where m.user_id = %s" in low and "m.role = 'assistant'" in low
    assert "m.meta ? 'usage'" in low
    assert "jsonb_typeof(m.meta -> 'usage') = 'object'" in low
    assert "created_at >= now() - (%s::text || ' days')::interval" in low
    # JSONB 安全取值：正则守卫 + ::bigint，不直接对脏值转 int
    assert low.count("~ '^[0-9]{1,18}$'") == 3
    assert low.count("::bigint") == 3
    assert "(m.meta #>> '{usage,prompt_tokens}')::bigint" in low
    assert "(m.meta #>> '{usage,completion_tokens}')::bigint" in low
    assert "(m.meta #>> '{usage,total_tokens}')::bigint" in low
    assert "'{cancelled}'" in low and "'{model_id}'" in low
    # vendor 映射：join 带 user_id 且按模型行 pk，不跨用户；无拼接
    assert "left join mem.llm_model lm" in low
    assert "on lm.user_id = m.user_id and lm.id = (m.meta #>> '{model_id}')" in low

    # 注入串只进参数，不进 SQL 文本；days 用 clamp 后整数转文本
    evil = "owner'; drop table mem.ai_chat_message; --"
    seen.clear()
    ai_chat.usage_summary(evil, 999, "session")
    sql2, params2 = seen[0]
    assert sql2 == sql
    assert params2 == (evil, "90")
    assert "drop table" not in sql2 and "owner" not in sql2


def test_n16_usage_fake_db_owner_isolation_window_and_cancelled(chat_db):
    chat_db.models["mdl-a"] = {"vendor_id": "v-a", "enabled": True, "model_id": "m-a"}
    chat_db.models["mdl-b"] = {"vendor_id": "v-b", "enabled": True, "model_id": "m-b"}
    s_owner = _n6_new_session("用量 owner")
    s_other = _n6_new_session("用量 other", uid="other")

    def add(sid, uid, role, meta, created_at=None):
        seq = max((m["seq"] for m in chat_db.messages if m["session_id"] == sid),
                  default=0) + 1
        chat_db.messages.append({
            "id": f"cm-u{sid[-4:]}-{len(chat_db.messages)}", "session_id": sid,
            "user_id": uid, "seq": seq, "role": role, "content": "x", "meta": meta,
            "created_at": created_at or _now(),
        })

    add(s_owner, "owner", "assistant",
        {"model_id": "mdl-a", "usage": {"prompt_tokens": 10, "completion_tokens": 5,
                                        "total_tokens": 15}, "cancelled": False})
    add(s_owner, "owner", "assistant",
        {"model_id": "mdl-a", "usage": {"prompt_tokens": 2, "completion_tokens": 3},
         "cancelled": True})                                    # total 缺失 → 5
    add(s_owner, "owner", "assistant",
        {"model_id": "mdl-missing", "usage": {"prompt_tokens": "bad",
                                              "completion_tokens": "7"}})  # 0 + 7 → total 7
    add(s_owner, "owner", "user",
        {"model_id": "mdl-a", "usage": {"prompt_tokens": 99, "completion_tokens": 99,
                                        "total_tokens": 198}})  # role=user 不计
    add(s_owner, "owner", "assistant", {"model_id": "mdl-a"})   # 无 meta.usage 不计
    add(s_owner, "owner", "assistant",
        {"model_id": "mdl-a", "usage": None})                   # usage 非对象（脏）不计
    add(s_owner, "owner", "assistant",
        {"model_id": "mdl-a", "usage": {"prompt_tokens": 1, "completion_tokens": 1,
                                        "total_tokens": 2}},
        created_at=_now() - timedelta(days=10))                 # 窗口外（days=7 不计）
    add(s_other, "other", "assistant",
        {"model_id": "mdl-b", "usage": {"prompt_tokens": 50, "completion_tokens": 50,
                                        "total_tokens": 100}})  # 他人不计

    out = ai_chat.usage_summary("owner", 7, "model")
    assert out["totals"] == {"messages": 3, "prompt_tokens": 12,
                             "completion_tokens": 15, "total_tokens": 27,
                             "cancelled_messages": 1}
    assert out["buckets"] == [
        {"key": "mdl-a", "messages": 2, "prompt_tokens": 12,
         "completion_tokens": 8, "total_tokens": 20},
        {"key": "mdl-missing", "messages": 1, "prompt_tokens": 0,
         "completion_tokens": 7, "total_tokens": 7},
    ]
    # days=30 把 10 天前的 owner 消息纳入（窗口参数生效），仍不纳入他人
    out30 = ai_chat.usage_summary("owner", 30, "model")
    assert out30["days"] == 30 and out30["totals"]["messages"] == 4
    assert out30["totals"]["total_tokens"] == 29
    # 维度：vendor 映射（mdl-a→v-a；未知模型→unknown），day 按 UTC 日期
    vend = ai_chat.usage_summary("owner", 7, "vendor")
    assert [(b["key"], b["messages"], b["total_tokens"]) for b in vend["buckets"]] == [
        ("v-a", 2, 20), ("unknown", 1, 7)]
    day = ai_chat.usage_summary("owner", 7, "day")
    assert [(b["key"], b["messages"]) for b in day["buckets"]] == [("2026-12-25", 3)]
    # 跨用户隔离：other 只看到自己的 1 条 100 tokens
    other = ai_chat.usage_summary("other", 7, "session")
    assert other["totals"]["messages"] == 1
    assert other["totals"]["total_tokens"] == 100
    assert [b["key"] for b in other["buckets"]] == [s_other]


def test_n16_usage_route_registration_conflict_free_auth_400_and_clamp(chat_db, monkeypatch):
    from app import ai_models

    class _DupMCP(_FakeMCP):
        def __init__(self):
            super().__init__()
            self.dups = []

        def custom_route(self, path, methods):
            m = (methods or ["GET"])[0]
            deco = super().custom_route(path, methods)

            def wrap(fn):
                if (path, m) in self.routes:
                    self.dups.append((path, m))
                return deco(fn)

            return wrap

    mcp = _DupMCP()
    ai_models.register_ai_models(mcp)
    ai_chat.register_ai_chat(mcp)
    assert mcp.dups == []  # 与现有 /console/api/ai/* 路由无重复注册/互相覆盖
    assert [k for k in mcp.routes if k[0] == "/console/api/ai/usage"] == [
        ("/console/api/ai/usage", "GET")]
    # 既有 ai 路由仍在（未破坏）
    for key in (("/console/api/ai/vendors", "GET"), ("/console/api/ai/models", "GET"),
                ("/console/api/ai/chat/sessions", "POST"),
                ("/console/api/ai/chat/sessions/search", "GET"),
                ("/console/api/ai/chat/sessions/{id}/cancel", "POST"),
                ("/v1/chat/completions", "POST"), ("/v1/models", "GET")):
        assert key in mcp.routes, key

    chat_db.models["mdl-a"] = {"vendor_id": "v-a", "enabled": True}
    sid = _n6_new_session("路由用量")
    ai_chat._save_message("owner", sid, "assistant", "reply", meta={
        "model_id": "mdl-a",
        "usage": {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15},
    })

    app = Starlette(routes=[Route(p, fn, methods=[m])
                            for (p, m), fn in mcp.routes.items()])
    monkeypatch.setattr(console_auth, "auth_configured", lambda: True)
    monkeypatch.setattr(console_auth, "session_from_request", lambda r: None)
    monkeypatch.setattr(console_auth, "token_ok", lambda r: False)
    monkeypatch.setattr(console_auth, "api_key_owner", lambda r: False)
    monkeypatch.setattr(console_auth, "audit", lambda **kw: None)
    app.add_middleware(ConsoleAuthMiddleware)
    hdr = {"x-api-key": "owner-key"}
    with TestClient(app) as c:
        # 无 key → 401（ConsoleAuthMiddleware 统一保护 /console/api/*）
        r = c.get("/console/api/ai/usage")
        assert r.status_code == 401 and r.json()["ok"] is False
        monkeypatch.setattr(console_auth, "api_key_owner", lambda r: True)

        r = c.get("/console/api/ai/usage", headers=hdr)
        assert r.status_code == 200
        d = r.json()
        assert d["ok"] is True and d["days"] == 7 and d["group"] == "model"
        assert d["totals"] == {"messages": 1, "prompt_tokens": 10,
                               "completion_tokens": 5, "total_tokens": 15,
                               "cancelled_messages": 0}
        assert d["buckets"] == [{"key": "mdl-a", "messages": 1,
                                 "prompt_tokens": 10, "completion_tokens": 5,
                                 "total_tokens": 15}]

        # days 越界 clamp 90；非法 days 回落默认 7；group 生效
        r = c.get("/console/api/ai/usage?days=999&group=day", headers=hdr)
        assert r.status_code == 200
        assert r.json()["days"] == 90 and r.json()["group"] == "day"
        assert r.json()["buckets"][0]["key"] == "2026-12-25"
        r = c.get("/console/api/ai/usage?days=abc&group=session", headers=hdr)
        assert r.status_code == 200
        assert r.json()["days"] == 7 and r.json()["group"] == "session"
        assert [b["key"] for b in r.json()["buckets"]] == [sid]
        r = c.get("/console/api/ai/usage?days=0", headers=hdr)
        assert r.status_code == 200 and r.json()["days"] == 1

        # group 非法 → 400 可读错误（不 500、不泄露内部细节、不执行查询）
        for bad in ("bogus", "models", "x'; drop table mem.ai_chat_message; --"):
            r = c.get("/console/api/ai/usage", params={"group": bad}, headers=hdr)
            assert r.status_code == 400, bad
            j = r.json()
            assert j["ok"] is False and "group" in j["error"]
            assert "model/session/day/vendor" in j["error"]
            assert "drop table" not in r.text and "traceback" not in r.text.lower()

# ── N17：会话管理：重命名 / 删除 / 清空 ──────────────────────────────────────

def test_n17_rename_session_cleans_title_keeps_fields_and_updated_at(chat_db):
    chat_db.models["mdl-n17"] = {"vendor_id": "v1", "enabled": True}
    sid = _n6_new_session("旧标题", model_id="mdl-n17")
    ai_chat._save_message("owner", sid, "user", "你好")
    before = ai_chat.get_session("owner", sid)

    # 中文 + 全角空格 + 制表/换行 + NUL/零宽空格：空白折叠，控制字符去掉
    out = ai_chat.rename_session("owner", sid, "  新\u3000标题 \t 第一\n行\x00\u200b  ")
    assert out["ok"] is True
    s = out["session"]
    assert s["title"] == "新 标题 第一 行"
    assert s["id"] == sid and s["model_id"] == "mdl-n17"
    assert s["message_count"] == 1  # 消息未被触碰
    assert s["created_at"] == before["created_at"]
    assert s["updated_at"] > before["updated_at"]  # updated_at 前进
    assert [m["content"] for m in chat_db.messages if m["session_id"] == sid] == ["你好"]

    # 纯中文标题原样保留（内部单空格保留）
    out2 = ai_chat.rename_session("owner", sid, "季度复盘：预算与排期")
    assert out2["session"]["title"] == "季度复盘：预算与排期"
    assert out2["session"]["updated_at"] > s["updated_at"]
    # 响应字段集与既有 Session 视图一致
    assert set(out2["session"]) == {"id", "title", "model_id", "created_at",
                                    "updated_at", "message_count"}


def test_n17_rename_validation_400_and_404(chat_db):
    sid = _n6_new_session("原标题")
    for bad in (None, "", "   \t\n ", 5, 0, True, 1.5, ["x"], {"t": "x"},
                "x" * 81, "\x00\u200b\x07"):
        with pytest.raises(ValueError) as ei:
            ai_chat.rename_session("owner", sid, bad)
        assert "title" in str(ei.value), bad
    assert ai_chat.get_session("owner", sid)["title"] == "原标题"  # 校验失败不动库
    assert not any("update mem.ai_chat_session set title=%s, updated_at=now()" in s
                   for s, _p in chat_db.exec_log if "title=%s, updated_at" in s)

    # 80 字整可过；81 已在上面拒
    t80 = "标" * 80
    assert ai_chat.rename_session("owner", sid, t80)["session"]["title"] == t80
    # 首尾空白不计入长度（去空白后 80 字）
    t80p = "  " + "字" * 80 + "  "
    assert ai_chat.rename_session("owner", sid, t80p)["session"]["title"] == "字" * 80
    # 内部空白折叠后长度判定：40 字 + 40 空格 + 40 字 → 折叠成 81 字 → 拒
    with pytest.raises(ValueError):
        ai_chat.rename_session("owner", sid, "甲" * 40 + " " * 40 + "乙" * 40)
    # 折叠后恰好 80（39+1+40）
    ok80 = "甲" * 39 + "   " + "乙" * 40
    assert ai_chat.rename_session("owner", sid, ok80)["session"]["title"] == "甲" * 39 + " " + "乙" * 40

    # 404：不存在 / 非本人 / 空 id
    with pytest.raises(LookupError):
        ai_chat.rename_session("owner", "cs-ghost", "新标题")
    with pytest.raises(LookupError):
        ai_chat.rename_session("other", sid, "篡改标题")
    with pytest.raises(LookupError):
        ai_chat.rename_session("owner", "   ", "新标题")
    # 非法 title + 不存在会话：先校验输入 → ValueError（文档口径）
    with pytest.raises(ValueError):
        ai_chat.rename_session("owner", "cs-ghost", "")
    assert ai_chat.get_session("owner", sid)["title"] == "甲" * 39 + " " + "乙" * 40


def test_n17_delete_session_messages_cancel_and_user_isolation(chat_db):
    chat_db.models["mdl-n17"] = {"vendor_id": "v1", "enabled": True}
    s1 = _n6_new_session("待删会话", model_id="mdl-n17")
    s2 = _n6_new_session("保留会话A")
    s3 = _n6_new_session("别人的会话", uid="other")
    for i in range(3):
        ai_chat._save_message("owner", s1, "user", f"q{i}")
    for i in range(2):
        ai_chat._save_message("owner", s2, "user", f"k{i}")
    ai_chat._save_message("other", s3, "user", "别的用户")
    ai_chat.request_cancel("owner", s1)
    ai_chat.request_cancel("owner", s2)
    ai_chat.request_cancel("other", s3)

    out = ai_chat.delete_session("owner", s1)
    assert out == {"ok": True, "deleted": True, "session_id": s1, "deleted_messages": 3}
    assert ai_chat.get_session("owner", s1) is None and s1 not in chat_db.sessions
    assert all(m["session_id"] != s1 for m in chat_db.messages)
    assert s1 not in chat_db.cancels
    # 先删消息再删会话（SQL 顺序）
    dels = [s for s, _p in chat_db.exec_log
            if s.startswith("delete from mem.ai_chat_message") or s.startswith("delete from mem.ai_chat_session")]
    assert dels[-2].startswith("delete from mem.ai_chat_message") and dels[-2].count("session_id=%s and user_id=%s")
    assert dels[-1].startswith("delete from mem.ai_chat_session where id=%s and user_id=%s")

    # 其它会话、其它用户、模型表、cancel 都不受影响
    assert ai_chat.get_session("owner", s2)["message_count"] == 2
    assert [m["content"] for m in chat_db.messages if m["session_id"] == s2] == ["k0", "k1"]
    assert s2 in chat_db.cancels
    assert ai_chat.get_session("other", s3)["message_count"] == 1
    assert [m["content"] for m in chat_db.messages if m["session_id"] == s3] == ["别的用户"]
    assert s3 in chat_db.cancels
    assert set(chat_db.models) == {"mdl-n17"}

    # 重复删 404；删别人的会话 404 且数据不动；ghost 404
    with pytest.raises(LookupError):
        ai_chat.delete_session("owner", s1)
    with pytest.raises(LookupError):
        ai_chat.delete_session("owner", s3)
    assert ai_chat.get_session("other", s3)["message_count"] == 1 and s3 in chat_db.cancels
    with pytest.raises(LookupError):
        ai_chat.delete_session("owner", "cs-ghost")


def test_n17_clear_session_keeps_session_and_restarts_seq(chat_db):
    chat_db.models["mdl-n17"] = {"vendor_id": "v1", "enabled": True}
    sid = _n6_new_session("清空测试", model_id="mdl-n17")
    s_other = _n6_new_session("别人的", uid="other")
    ai_chat._save_message("other", s_other, "user", "别人的消息")
    for role, text in (("user", "u1"), ("assistant", "a1"), ("user", "u2")):
        ai_chat._save_message("owner", sid, role, text)
    ai_chat.request_cancel("owner", sid)
    before = ai_chat.get_session("owner", sid)
    assert before["message_count"] == 3

    out = ai_chat.clear_session("owner", sid)
    assert out["ok"] is True and out["session_id"] == sid and out["deleted_messages"] == 3
    s = out["session"]
    assert s["message_count"] == 0 and s["title"] == "清空测试" and s["model_id"] == "mdl-n17"
    assert s["id"] == sid and s["created_at"] == before["created_at"]
    assert s["updated_at"] > before["updated_at"]
    assert [m for m in chat_db.messages if m["session_id"] == sid] == []
    assert sid not in chat_db.cancels
    assert ai_chat.list_messages("owner", sid)["items"] == []
    # 别人的会话不受影响
    assert ai_chat.get_session("other", s_other)["message_count"] == 1

    # 重复 clear 幂等 200 n=0
    out2 = ai_chat.clear_session("owner", sid)
    assert out2["ok"] is True and out2["deleted_messages"] == 0
    assert out2["session"]["message_count"] == 0 and out2["session"]["title"] == "清空测试"

    # 清空后新消息 seq 从 1 重新开始（coalesce(max(seq),0)+1），标题不被首句覆盖
    m1 = ai_chat._save_message("owner", sid, "user", "新一轮")
    m2 = ai_chat._save_message("owner", sid, "assistant", "新答复")
    assert [m1["seq"], m2["seq"]] == [1, 2]
    assert [m["seq"] for m in ai_chat.list_messages("owner", sid)["items"]] == [1, 2]
    assert ai_chat.get_session("owner", sid)["title"] == "清空测试"

    # 非本人 / ghost → LookupError；再清一次删 2 条
    with pytest.raises(LookupError):
        ai_chat.clear_session("other", sid)
    with pytest.raises(LookupError):
        ai_chat.clear_session("owner", "cs-ghost")
    with pytest.raises(LookupError):
        ai_chat.delete_session("owner", s_other)
    assert ai_chat.clear_session("owner", sid)["deleted_messages"] == 2


def test_n17_routes_auth_no_shadowing_and_status_codes(chat_db, monkeypatch):
    mcp = _FakeMCP()
    ai_chat.register_ai_chat(mcp)
    for key in (("/console/api/ai/chat/sessions/{id}", "PUT"),
                ("/console/api/ai/chat/sessions/{id}", "PATCH"),
                ("/console/api/ai/chat/sessions/{id}", "DELETE"),
                ("/console/api/ai/chat/sessions/{id}/clear", "POST"),
                ("/console/api/ai/chat/sessions/search", "GET"),
                ("/console/api/ai/chat/sessions/{id}/export", "GET"),
                ("/console/api/ai/chat/sessions/{id}/fork", "POST"),
                ("/console/api/ai/chat/sessions/{id}/messages", "GET"),
                ("/console/api/ai/chat/sessions/{id}/messages", "POST"),
                ("/console/api/ai/chat/sessions/{id}/stream", "POST"),
                ("/console/api/ai/chat/sessions/{id}/cancel", "POST")):
        assert key in mcp.routes, key
    keys = list(mcp.routes)
    assert keys.index(("/console/api/ai/chat/sessions/search", "GET")) < keys.index(
        ("/console/api/ai/chat/sessions/{id}", "PUT"))
    assert keys.index(("/console/api/ai/chat/sessions/search", "GET")) < keys.index(
        ("/console/api/ai/chat/sessions/{id}", "DELETE"))

    app = Starlette(routes=[Route(p, fn, methods=[m]) for (p, m), fn in mcp.routes.items()])
    monkeypatch.setattr(console_auth, "auth_configured", lambda: True)
    monkeypatch.setattr(console_auth, "session_from_request", lambda r: None)
    monkeypatch.setattr(console_auth, "token_ok", lambda r: False)
    monkeypatch.setattr(console_auth, "api_key_owner", lambda r: False)
    monkeypatch.setattr(console_auth, "audit", lambda **kw: None)
    app.add_middleware(ConsoleAuthMiddleware)
    hdr = {"x-api-key": "owner-key"}
    sid = _n6_new_session("路由测试")
    ai_chat._save_message("owner", sid, "user", "路由搜索关键字hello")
    with TestClient(app) as c:
        # 无 key 401（ConsoleAuthMiddleware 统一保护，含 PUT/PATCH/DELETE）
        assert c.patch(f"/console/api/ai/chat/sessions/{sid}", json={"title": "x"}).status_code == 401
        assert c.put(f"/console/api/ai/chat/sessions/{sid}", json={"title": "x"}).status_code == 401
        assert c.delete(f"/console/api/ai/chat/sessions/{sid}").status_code == 401
        assert c.post(f"/console/api/ai/chat/sessions/{sid}/clear").status_code == 401
        monkeypatch.setattr(console_auth, "api_key_owner", lambda r: True)

        # PATCH / PUT 重命名（中文 + 空白折叠）
        r = c.patch(f"/console/api/ai/chat/sessions/{sid}", json={"title": "  PATCH \t  标题  "}, headers=hdr)
        assert r.status_code == 200
        d = r.json()
        assert d["ok"] is True and d["session"]["title"] == "PATCH 标题" and d["session"]["id"] == sid
        r = c.put(f"/console/api/ai/chat/sessions/{sid}", json={"title": "PUT 中文 标题"}, headers=hdr)
        assert r.status_code == 200 and r.json()["session"]["title"] == "PUT 中文 标题"

        # 400 可读（空/超长/非字符串/缺字段/非 JSON body）
        for body in ({"title": ""}, {"title": "   "}, {"title": "长" * 81},
                     {"title": 123}, {"title": None}, {"title": ["a"]}, {}):
            r = c.put(f"/console/api/ai/chat/sessions/{sid}", json=body, headers=hdr)
            assert r.status_code == 400, body
            j = r.json()
            assert j["ok"] is False and "title" in j["error"]
        r = c.patch(f"/console/api/ai/chat/sessions/{sid}", content=b"not-json",
                    headers={**hdr, "Content-Type": "application/json"})
        assert r.status_code == 400 and "title" in r.json()["error"]

        # 404 不存在
        assert c.put("/console/api/ai/chat/sessions/cs-ghost", json={"title": "x"}, headers=hdr).status_code == 404
        assert c.delete("/console/api/ai/chat/sessions/cs-ghost", headers=hdr).status_code == 404
        assert c.post("/console/api/ai/chat/sessions/cs-ghost/clear", headers=hdr).status_code == 404

        # 路由不吞：/sessions/search 仍命中（内容词 + 改名后的标题词）
        r = c.get("/console/api/ai/chat/sessions/search", params={"q": "hello"}, headers=hdr)
        assert r.status_code == 200
        j = r.json()
        assert j["ok"] is True and [s["session"]["id"] for s in j["items"]] == [sid]
        r = c.get("/console/api/ai/chat/sessions/search", params={"q": "PUT 中文"}, headers=hdr)
        assert r.status_code == 200 and [s["session"]["id"] for s in r.json()["items"]] == [sid]
        # export / messages / fork / cancel 仍命中
        r = c.get(f"/console/api/ai/chat/sessions/{sid}/export?format=json", headers=hdr)
        assert r.status_code == 200 and r.json()["session"]["title"] == "PUT 中文 标题"
        r = c.get(f"/console/api/ai/chat/sessions/{sid}/messages", headers=hdr)
        assert r.status_code == 200 and [m["seq"] for m in r.json()["items"]] == [1]
        r = c.post(f"/console/api/ai/chat/sessions/{sid}/fork", json={}, headers=hdr)
        assert r.status_code == 200 and r.json()["ok"] is True
        assert r.json()["session"]["id"] != sid
        r = c.post(f"/console/api/ai/chat/sessions/{sid}/cancel", json={}, headers=hdr)
        assert r.status_code == 200 and r.json()["ok"] is True
        # GET /sessions/{id} 未定义 GET → 405（不会被 /sessions/search 或其它吞）
        assert c.get(f"/console/api/ai/chat/sessions/{sid}", headers=hdr).status_code == 405

        # clear → 200 n=1（并清掉 cancel 标记），会话/标题/模型保留；重复 clear 200 n=0
        r = c.post(f"/console/api/ai/chat/sessions/{sid}/clear", headers=hdr)
        assert r.status_code == 200
        d = r.json()
        assert d["ok"] is True and d["session_id"] == sid and d["deleted_messages"] == 1
        assert d["session"]["message_count"] == 0 and d["session"]["title"] == "PUT 中文 标题"
        assert sid not in chat_db.cancels
        r = c.post(f"/console/api/ai/chat/sessions/{sid}/clear", headers=hdr)
        assert r.status_code == 200 and r.json()["deleted_messages"] == 0

        # DELETE → 200；重复删 → 404
        r = c.delete(f"/console/api/ai/chat/sessions/{sid}", headers=hdr)
        assert r.status_code == 200
        assert r.json() == {"ok": True, "deleted": True, "session_id": sid, "deleted_messages": 0}
        r = c.delete(f"/console/api/ai/chat/sessions/{sid}", headers=hdr)
        assert r.status_code == 404 and r.json()["ok"] is False
        # 被删会话不再出现在搜索里；删除前 fork 出的分支会话（已复制该消息）不受影响
        r = c.get("/console/api/ai/chat/sessions/search", params={"q": "hello"}, headers=hdr)
        assert r.status_code == 200
        hit_ids = [s["session"]["id"] for s in r.json()["items"]]
        assert sid not in hit_ids and len(hit_ids) == 1
        assert hit_ids[0].startswith("cs-") and hit_ids[0] != sid


def test_n17_real_mcp_http_app_route_hit(chat_db, monkeypatch):
    """真实 MCP Server(http_app) 下 PUT/PATCH/DELETE /sessions/{id} 与 /clear、/search 也能按序命中。"""
    from fastmcp import FastMCP

    server = FastMCP("n17-test")
    ai_chat.register_ai_chat(server)
    app = server.http_app()
    app.add_middleware(ConsoleAuthMiddleware)
    monkeypatch.setattr(console_auth, "auth_configured", lambda: True)
    monkeypatch.setattr(console_auth, "session_from_request", lambda r: None)
    monkeypatch.setattr(console_auth, "token_ok", lambda r: False)
    monkeypatch.setattr(console_auth, "api_key_owner", lambda r: True)
    monkeypatch.setattr(console_auth, "audit", lambda **kw: None)
    hdr = {"x-api-key": "owner-key"}
    sid = _n6_new_session("真实路由")
    ai_chat._save_message("owner", sid, "user", "真实路由搜索词zzz")
    with TestClient(app) as c:
        r = c.get("/console/api/ai/chat/sessions/search", params={"q": "zzz"}, headers=hdr)
        assert r.status_code == 200 and [s["session"]["id"] for s in r.json()["items"]] == [sid]
        r = c.patch(f"/console/api/ai/chat/sessions/{sid}", json={"title": "真实 改名"}, headers=hdr)
        assert r.status_code == 200 and r.json()["session"]["title"] == "真实 改名"
        r = c.put(f"/console/api/ai/chat/sessions/{sid}", json={"title": "真实 PUT"}, headers=hdr)
        assert r.status_code == 200 and r.json()["session"]["title"] == "真实 PUT"
        r = c.post(f"/console/api/ai/chat/sessions/{sid}/clear", headers=hdr)
        assert r.status_code == 200 and r.json()["deleted_messages"] == 1
        r = c.delete(f"/console/api/ai/chat/sessions/{sid}", headers=hdr)
        assert r.status_code == 200 and r.json()["deleted"] is True
        assert c.delete(f"/console/api/ai/chat/sessions/{sid}", headers=hdr).status_code == 404
