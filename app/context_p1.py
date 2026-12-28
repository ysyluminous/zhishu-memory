"""上下文归一 P1：岗位/员工记忆分层、任务经验抽取、交接 handover、任务亲和路由。

口径（卡 t-20261226-fcc3b4，父卡 t-20261226-7a0b91）：
  * 不新建表：全部复用 mem.ctx_item / mem.ctx_snapshot（P0 已上线）。
  * 岗位记忆：scope_kind='post' / scope_id=post_id，ctx_type=profile|procedure|handover；
    岗位静态包从 mem.post（duties/do_rules/dont_rules/context_pack 等）投影成 active profile 块。
  * 员工记忆：scope_kind='crew' / scope_id=crew_id，ctx_type=procedure|handover；
    员工经验候选由已完成任务自动抽取（status='candidate'，带 source_refs/tags）。
  * 交接：handover() 汇总岗位/员工/待办/最近检查点 → 写 mem.ctx_snapshot(trigger=handover)
    + 岗位级 active handover 块（继任员工自动经 ctx_item 注入）。
  * 亲和路由：affinity_suggest() 用 tags 重叠 + 质量/重要度/状态权重打分；
    affinity_route() 解析为 post_id/crew_id/ai_id；collab.dispatch/team_engine 只在
    没有显式 want_post/want_ai/ai_id 时采纳，不绕既有显式指定、manual_only、审批规则。
接口（/console/api/context/*，ConsoleAuthMiddleware 鉴权）：
  POST /context/posts/sync   {post_id?}                         同步岗位静态包 → ctx_item
  POST /context/extract      {task_id, force?}                  抽取已完成任务的经验/流程候选
  POST /context/affinity     {text}                             查亲和路由建议（只读）
  POST /context/handover     {post_id?, crew_id?, ai_id?, task_id?, goal_id?, to_crew_id?, note?}
"""
from __future__ import annotations

import json
import logging
import math
import re
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

from starlette.requests import Request

from . import context_engine as ce
from .config import DEFAULT_USER
from .console import _one, _rows
from .json_out import SafeJSONResponse as JSONResponse
from .task_board import _exec

log = logging.getLogger("zhishu-memory.context_p1")
TZ = timezone(timedelta(hours=8))


# ── 标签与打分（纯函数，可离线测试）──────────────────────────────────────────

def derive_tags(text: Any, extra: Iterable[Any] | None = None, limit: int = 24) -> list[str]:
    """确定性标签提取：ASCII 词 + 中文 2/3-gram + 额外标签；供亲和路由与检索用。"""
    raw = str(text or "").lower()
    out: list[str] = []

    def add(x: Any) -> None:
        s = str(x or "").strip().lower()
        if s and s not in out:
            out.append(s)

    for m in re.findall(r"[a-z0-9][a-z0-9_.+-]{1,}", raw):
        add(m)
    for run in re.findall(r"[\u4e00-\u9fff]{2,}", raw):
        if len(run) <= 4:
            add(run)
        for n in (2, 3):
            if len(run) < n:
                continue
            for i in range(0, len(run) - n + 1):
                add(run[i:i + n])
    for x in extra or []:
        add(x)
    # 限制数量时优先保留 extra / 中文短词在前面的（add 顺序即优先级）
    return out[:max(1, int(limit or 24))]


def _tags_of(v: Any) -> set[str]:
    if isinstance(v, str) and v.strip():
        try:
            v = json.loads(v)
        except Exception:  # noqa: BLE001
            v = [v]
    if not isinstance(v, (list, tuple, set)):
        return set()
    return {str(x).strip().lower() for x in v if str(x or "").strip()}


def _affinity_score_items(items: Sequence[dict[str, Any]], text: str,
                          *, limit: int = 5) -> list[dict[str, Any]]:
    """纯函数：按 tags 重叠给 post/crew 块打分并聚合到 scope。"""
    q_tags = set(derive_tags(text, limit=48))
    if not q_tags or not items:
        return []
    status_w = {"pinned": 1.25, "active": 1.0, "candidate": 0.6}
    agg: dict[tuple[str, str], dict[str, Any]] = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        st = str(it.get("status") or "active").strip().lower()
        if st not in status_w:
            continue
        exp = ce._parse_dt(it.get("expires_at"))
        if exp is not None:
            try:
                if exp <= ce._now():
                    continue
            except Exception:  # noqa: BLE001
                pass
        kind = str(it.get("scope_kind") or "")
        sid = str(it.get("scope_id") or "")
        if kind not in ("post", "crew") or not sid:
            continue
        tags = _tags_of(it.get("tags"))
        hit = q_tags & tags
        if not hit:
            continue
        q = ce._clamp(float(it.get("quality") if it.get("quality") is not None else 0.5), 0.0, 1.0)
        try:
            imp = ce._clamp(float(it.get("importance") or 3), 1.0, 5.0)
        except (TypeError, ValueError):
            imp = 3.0
        # 重叠数按 sqrt(tag 数) 归一，避免大块标签堆叠刷分
        score = (len(hit) / math.sqrt(max(2, len(tags)))) * status_w[st] \
            * (0.5 + 0.5 * q) * (0.5 + imp / 10.0)
        if str(it.get("ctx_type") or "") in ("procedure", "profile", "handover"):
            score *= 1.1
        key = (kind, sid)
        cur = agg.setdefault(key, {"scope_kind": kind, "scope_id": sid, "score": 0.0,
                                   "hits": set(), "items": [], "best_title": ""})
        cur["score"] += score
        cur["hits"].update(hit)
        cur["items"].append(str(it.get("id") or ""))
        if not cur["best_title"] or score > float(cur.get("best_score") or 0):
            cur["best_title"] = str(it.get("title") or "")
            cur["best_score"] = score
    out = []
    for cur in agg.values():
        cur = dict(cur)
        cur["score"] = round(float(cur["score"]), 6)
        cur["hits"] = sorted(cur.pop("hits"))
        cur.pop("best_score", None)
        out.append(cur)
    out.sort(key=lambda x: (-x["score"], x["scope_kind"], x["scope_id"]))
    return out[:max(1, int(limit or 5))]


def affinity_suggest(user_id: str | None = None, text: str = "", *,
                     limit: int = 5) -> list[dict[str, Any]]:
    uid = user_id or DEFAULT_USER
    try:
        rows = _rows(
            "select * from mem.ctx_item where user_id=%s and scope_kind in ('post','crew') "
            "and status in ('active','pinned','candidate') and tags <> '[]'::jsonb "
            "order by updated_at desc limit 400", (uid,))
    except Exception:  # noqa: BLE001 - 表未迁移/DB 抖动不影响主流程
        return []
    items = [ce._row_to_item(r) for r in rows]
    return _affinity_score_items(items, text, limit=limit)


def affinity_route(user_id: str | None = None, text: str = "") -> dict[str, Any]:
    """把亲和建议解析为可执行的 post_id/crew_id/ai_id（找不到返回空 dict）。"""
    uid = user_id or DEFAULT_USER
    for s in affinity_suggest(uid, text, limit=6):
        kind = s["scope_kind"]
        sid = s["scope_id"]
        if kind == "post":
            try:
                post = _one("select * from mem.post where user_id=%s and id=%s and enabled", (uid, sid))
            except Exception:  # noqa: BLE001
                post = None
            if post:
                return {"post_id": str(post.get("id") or ""), "crew_id": "",
                        "ai_id": str(post.get("bound_tool") or ""), "scope_kind": "post",
                        "scope_id": sid, "score": s["score"], "hits": s["hits"],
                        "matched_items": s["items"], "post_name": str(post.get("name") or "")}
        elif kind == "crew":
            try:
                crew = _one("select * from mem.team_crew where user_id=%s and id=%s", (uid, sid))
            except Exception:  # noqa: BLE001
                crew = None
            if crew and str(crew.get("state") or "") != "retired":
                return {"post_id": str(crew.get("post_id") or ""), "crew_id": sid,
                        "ai_id": str(crew.get("ai_id") or ""), "scope_kind": "crew",
                        "scope_id": sid, "score": s["score"], "hits": s["hits"],
                        "matched_items": s["items"], "crew_label": str(crew.get("label") or "")}
    return {}


# ── 岗位静态包投影 ───────────────────────────────────────────────────────────

def post_pack_body(post: dict[str, Any]) -> str:
    """由 mem.post 行生成岗位静态包正文（不修改原 post，仅投影）。"""
    p = post if isinstance(post, dict) else {}
    pid = str(p.get("id") or "")
    name = str(p.get("name") or p.get("title") or pid)
    lines = [f"岗位：{name}（{pid}，key={p.get('post_key') or ''}）"]
    for label, key in (("职责", "duties"), ("说明", "description"), ("Do", "do_rules"),
                       ("Don't", "dont_rules"), ("交付物", "deliverable_spec"),
                       ("绑定通道", "bound_tool")):
        v = str(p.get(key) or "").strip()
        if v:
            lines.append(f"{label}：{v[:1200]}")
    cp = p.get("context_pack")
    if cp:
        try:
            s = cp if isinstance(cp, str) else json.dumps(cp, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            s = str(cp)
        if s and s not in ("{}", "[]", "null"):
            lines.append("岗位记忆包：" + s[:1500])
    for label, key in (("岗位记忆文档", "context_pack_path"), ("交接文档", "handover_doc_path")):
        v = str(p.get(key) or "").strip()
        if v:
            lines.append(f"{label}：{v}")
    refs = p.get("rules_refs")
    if refs:
        try:
            rs = refs if isinstance(refs, str) else json.dumps(refs, ensure_ascii=False)
        except Exception:  # noqa: BLE001
            rs = str(refs)
        if rs and rs not in ("[]", "null"):
            lines.append("规则引用：" + rs[:800])
    return "\n".join(lines)


def _post_pack_title(post: dict[str, Any]) -> str:
    return f"岗位记忆包：{post.get('name') or post.get('id') or '未命名岗位'}"


def sync_post_packs(user_id: str | None = None, *, post_id: str = "") -> dict[str, Any]:
    """把 mem.post 投影为 active 的 ctx_item(profile, static)，已有同内容跳过。"""
    uid = user_id or DEFAULT_USER
    where = ["user_id=%s", "enabled", "status <> 'archived'"]
    args: list[Any] = [uid]
    if str(post_id or "").strip():
        where.append("id=%s")
        args.append(str(post_id).strip())
    posts = _rows("select * from mem.post where " + " and ".join(where) +
                  " order by preferred_order, id", tuple(args))
    created: list[str] = []
    skipped: list[str] = []
    for post in posts:
        pid = str(post.get("id") or "")
        if not pid:
            continue
        title = _post_pack_title(post)
        body = post_pack_body(post)
        ch = ce.content_hash((title + "\n" + body).strip())
        try:
            existing = _rows(
                "select id from mem.ctx_item where user_id=%s and scope_kind='post' and scope_id=%s "
                "and ctx_type='profile' and content_hash=%s and status in ('active','pinned') limit 1",
                (uid, pid, ch))
        except Exception as exc:  # noqa: BLE001
            log.warning("sync_post_packs lookup failed post=%s: %s", pid, type(exc).__name__)
            continue
        if existing:
            skipped.append(pid)
            continue
        tags = derive_tags(
            " ".join([str(post.get("name") or ""), str(post.get("title") or ""),
                      str(post.get("post_key") or ""), str(post.get("duties") or ""),
                      str(post.get("description") or ""), str(post.get("do_rules") or ""),
                      str(post.get("dont_rules") or ""), str(post.get("deliverable_spec") or "")]),
            extra=[pid, str(post.get("post_key") or ""), "岗位", "post"], limit=32)
        try:
            res = ce.create_item(
                uid, scope_kind="post", scope_id=pid, ctx_type="profile", title=title, body=body,
                tokens_est=0, stability="static", ctx_source="deterministic",
                source_refs=[{"kind": "post", "id": pid}], tags=tags, quality=0.9, importance=5,
                status="active", exec_fn=_exec, one_fn=_one,
            )
            item = res.get("item") or {}
            created.append(str(item.get("id") or ""))
        except Exception as exc:  # noqa: BLE001
            log.warning("sync_post_packs create failed post=%s: %s", pid, type(exc).__name__)
    return {"ok": True, "total": len(posts), "created": created, "skipped": skipped,
            "created_count": len(created), "skipped_count": len(skipped)}


# ── 任务完成 → 自动抽取候选经验/流程 ─────────────────────────────────────────

def _brief_of(task: dict[str, Any]) -> dict[str, Any]:
    b = task.get("brief")
    if isinstance(b, dict):
        return b
    if isinstance(b, str) and b.strip():
        try:
            x = json.loads(b)
            return x if isinstance(x, dict) else {}
        except Exception:  # noqa: BLE001
            return {}
    return {}


def _delivery_digest(task: dict[str, Any], logs: Sequence[dict[str, Any]] | None = None) -> tuple[str, str]:
    """从任务 anchor / run_log 抽交付摘要与证据文本（去 Markdown 噪声，限长）。"""
    anchor = str(task.get("anchor") or "").strip()
    artifact = ""
    if anchor.startswith("{"):
        try:
            obj = json.loads(anchor)
            if isinstance(obj, dict):
                artifact = str(obj.get("artifact") or obj.get("head") or "")
                if obj.get("anchor"):
                    anchor = str(obj.get("anchor"))
        except Exception:  # noqa: BLE001
            pass
    notes: list[str] = []
    for lg in logs or []:
        if not isinstance(lg, dict):
            continue
        n = str(lg.get("note") or "").strip()
        if n and n not in notes:
            notes.append(n)
    delivery = artifact.strip() or "\n".join(notes)[:1200] or anchor[:500]
    delivery = re.sub(r"\s+", " ", delivery).strip()[:1400]
    evidence = anchor[:500]
    return delivery, evidence


def _lookup_task_post_crew(uid: str, task: dict[str, Any]) -> tuple[str, str, dict[str, Any] | None, dict[str, Any] | None]:
    post_id = str(task.get("want_post") or "").strip()
    crew_id = str(task.get("crew_id") or "").strip()
    crew = None
    if crew_id:
        try:
            crew = _one("select * from mem.team_crew where user_id=%s and id=%s", (uid, crew_id))
        except Exception:  # noqa: BLE001
            crew = None
    if not post_id and crew and isinstance(crew, dict):
        post_id = str(crew.get("post_id") or "").strip()
    if not post_id:
        aid = str(task.get("ai_id") or "").strip()
        if aid:
            try:
                rr = _one("select meta from mem.ai_roster where user_id=%s and id=%s", (uid, aid))
            except Exception:  # noqa: BLE001
                rr = None
            meta = ce._as_dict((rr or {}).get("meta"))
            post_id = str(meta.get("migrated_to") or "").strip()
            if not crew_id:
                crew_id = str(meta.get("crew_id") or "").strip()
                if crew_id and not crew:
                    try:
                        crew = _one("select * from mem.team_crew where user_id=%s and id=%s", (uid, crew_id))
                    except Exception:  # noqa: BLE001
                        crew = None
    if not crew and post_id and str(task.get("ai_id") or ""):
        try:
            crew = _one(
                "select * from mem.team_crew where user_id=%s and post_id=%s and ai_id=%s "
                "order by last_used_at desc nulls last, created_at desc limit 1",
                (uid, post_id, str(task.get("ai_id") or "")))
        except Exception:  # noqa: BLE001
            crew = None
    post = None
    if post_id:
        try:
            post = _one("select * from mem.post where user_id=%s and id=%s", (uid, post_id))
        except Exception:  # noqa: BLE001
            post = None
    return post_id, str((crew or {}).get("id") or crew_id if isinstance(crew, dict) else crew_id), post, crew


def _is_auto_continue_task(task: dict[str, Any]) -> bool:
    """自动续跑轮次（Qwen runner 的「第 N 轮（自动续跑）」）不作为长期岗位/员工经验来源。"""
    title = str((task or {}).get("title") or "")
    return "自动续跑" in title or "自动续跑第" in str((task or {}).get("requirement") or "")


def extract_task_experience(task_id: str, user_id: str | None = None, *,
                            force: bool = False) -> dict[str, Any]:
    """任务 done 后自动抽取：任务摘要(active) + 岗位经验候选 + 员工经验候选（带来源/tags）。

    P0 清理（t-20261227-81e9b2）：标题含「自动续跑」的 Qwen 自动轮次默认跳过，避免每轮刷出
    3 条低价值 ctx_item；人工专项任务与真实业务任务仍正常抽取。force=true 可强制抽取。
    """
    uid = user_id or DEFAULT_USER
    tid = str(task_id or "").strip()
    if not tid:
        raise ValueError("task_id 必填")
    task = _one("select * from mem.collab_task where user_id=%s and id=%s", (uid, tid))
    if not task:
        return {"ok": False, "error": "任务不存在", "task_id": tid}
    state = str(task.get("state") or "")
    if state != "done" and not force:
        return {"ok": False, "skipped": True, "task_id": tid,
                "error": f"任务状态={state or '未知'}，仅 done 可抽取（force=true 可强制）"}
    if not force and _is_auto_continue_task(task):
        return {"ok": True, "skipped": True, "task_id": tid, "reason": "auto_continue_round",
                "created": [], "skipped_items": []}
    try:
        logs = _rows("select event, note, anchor, done_items, undone_items from mem.task_run_log "
                     "where user_id=%s and task_id=%s order by id desc limit 5", (uid, tid))
    except Exception:  # noqa: BLE001
        logs = []
    title = str(task.get("title") or tid)[:140]
    req = str(task.get("requirement") or _brief_of(task).get("goal") or title)[:800]
    delivery, evidence = _delivery_digest(task, logs)
    post_id, crew_id, post, crew = _lookup_task_post_crew(uid, task)
    post_name = str((post or {}).get("name") or post_id)
    crew_label = str((crew or {}).get("label") or crew_id)
    tags = derive_tags(
        " ".join([title, req, str(task.get("capability") or ""), post_name,
                  str((post or {}).get("duties") or ""), crew_label]),
        extra=[f"task:{tid}"] + ([post_id] if post_id else []) + ([crew_id] if crew_id else [])
        + ["经验", "procedure"], limit=32)
    base_body = (
        f"来源任务：{tid}\n岗位：{post_id or '（未绑定）'} {post_name}\n员工：{crew_label or '（未绑定）'}\n"
        f"问题/目标：{title} — {req}\n可复用交付/做法：{delivery or '（无摘要，见任务卡与证据）'}\n"
        f"证据：{evidence or '（无 anchor）'}"
    )
    specs: list[dict[str, Any]] = [{
        "scope_kind": "task", "scope_id": tid, "ctx_type": "summary",
        "title": f"任务成果：{title[:70]}",
        "body": f"标题：{title}\n目标：{req}\n交付摘要：{delivery or '（无）'}\n证据：{evidence or '（无）'}",
        "status": "active", "stability": "dynamic", "quality": 0.7, "importance": 3,
        "tags": tags,
        "source_refs": [{"kind": "task", "id": tid},
                        {"kind": "anchor", "value": evidence[:200]}],
    }]
    if post_id:
        specs.append({
            "scope_kind": "post", "scope_id": post_id, "ctx_type": "procedure",
            "title": f"任务经验：{title[:70]}", "body": base_body,
            "status": "candidate", "stability": "semi", "quality": 0.65, "importance": 4,
            "tags": tags,
            "source_refs": [{"kind": "task", "id": tid}, {"kind": "post", "id": post_id}],
        })
    if crew_id:
        specs.append({
            "scope_kind": "crew", "scope_id": crew_id, "ctx_type": "procedure",
            "title": f"员工经验：{title[:70]}", "body": base_body,
            "status": "candidate", "stability": "semi", "quality": 0.65, "importance": 4,
            "tags": tags,
            "source_refs": [{"kind": "task", "id": tid}, {"kind": "crew", "id": crew_id}],
        })
    created: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for sp in specs:
        ch = ce.content_hash((sp["title"] + "\n" + sp["body"]).strip())
        try:
            dup = _rows(
                "select id from mem.ctx_item where user_id=%s and scope_kind=%s and scope_id=%s "
                "and ctx_type=%s and content_hash=%s and status not in ('archived','rejected') limit 1",
                (uid, sp["scope_kind"], sp["scope_id"], sp["ctx_type"], ch))
        except Exception:  # noqa: BLE001
            dup = []
        if dup:
            skipped.append({"scope_kind": sp["scope_kind"], "scope_id": sp["scope_id"],
                            "ctx_type": sp["ctx_type"], "existing": dup[0].get("id")})
            continue
        try:
            r = ce.create_item(
                uid, scope_kind=sp["scope_kind"], scope_id=sp["scope_id"], ctx_type=sp["ctx_type"],
                title=sp["title"], body=sp["body"], tokens_est=0, stability=sp["stability"],
                ctx_source="deterministic", source_refs=sp["source_refs"], tags=sp["tags"],
                quality=sp["quality"], importance=sp["importance"], status=sp["status"],
                exec_fn=_exec, one_fn=_one,
            )
            it = r.get("item") or {}
            created.append({"id": it.get("id"), "scope_kind": sp["scope_kind"],
                            "scope_id": sp["scope_id"], "ctx_type": sp["ctx_type"],
                            "status": sp["status"], "title": sp["title"]})
        except Exception as exc:  # noqa: BLE001
            log.warning("extract_task_experience create failed task=%s: %s", tid, type(exc).__name__)
    return {"ok": True, "task_id": tid, "post_id": post_id, "crew_id": crew_id,
            "created": created, "skipped": skipped}


# ── 交接 handover ───────────────────────────────────────────────────────────

def _latest_snapshot_for(uid: str, *, crew_id: str = "", post_id: str = "",
                         task_id: str = "", goal_id: str = "") -> dict[str, Any] | None:
    for kw in ({"crew_id": crew_id}, {"task_id": task_id}, {"goal_id": goal_id}):
        if not any(str(v or "").strip() for v in kw.values()):
            continue
        try:
            got = ce.get_latest_checkpoint(uid, **kw)
            if got:
                return got
        except Exception:  # noqa: BLE001
            continue
    return None


def handover(user_id: str | None = None, *, post_id: str = "", crew_id: str = "",
             ai_id: str = "", from_crew_id: str = "", to_crew_id: str = "",
             task_id: str = "", goal_id: str = "", note: str = "") -> dict[str, Any]:
    """生成交接检查点：汇总岗位/员工/待办/最近检查点 → snapshot(trigger=handover) + active 岗位级交接块。"""
    uid = user_id or DEFAULT_USER
    cid = str(from_crew_id or crew_id or "").strip()
    crew = None
    if cid or ai_id:
        try:
            if cid:
                crew = _one("select * from mem.team_crew where user_id=%s and id=%s", (uid, cid))
            if not crew and ai_id:
                crew = _one("select * from mem.team_crew where user_id=%s and ai_id=%s "
                            "and state <> 'retired' order by last_used_at desc nulls last limit 1",
                            (uid, str(ai_id)))
        except Exception:  # noqa: BLE001
            crew = None
    pid = str(post_id or (crew or {}).get("post_id") or "").strip()
    post = None
    if pid:
        try:
            post = _one("select * from mem.post where user_id=%s and id=%s", (uid, pid))
        except Exception:  # noqa: BLE001
            post = None
    # 未完成待办（同岗位/同员工/同 AI）
    open_tasks: list[dict[str, Any]] = []
    try:
        conds: list[str] = []
        args: list[Any] = [uid]
        if pid:
            conds.append("want_post=%s"); args.append(pid)
        if cid:
            conds.append("crew_id=%s"); args.append(cid)
        if ai_id:
            conds.append("ai_id=%s"); args.append(str(ai_id))
        if conds:
            open_tasks = _rows(
                "select id, title, state, requirement, updated_at from mem.collab_task "
                "where user_id=%s and state in ('pending','dispatched','claimed','running') and ("
                + " or ".join(conds) + ") order by updated_at desc limit 8", tuple(args))
    except Exception:  # noqa: BLE001
        open_tasks = []
    try:
        item_rows = _rows(
            "select * from mem.ctx_item where user_id=%s and status in ('active','pinned') and "
            "((scope_kind='post' and scope_id=%s) or (scope_kind='crew' and scope_id=%s)) "
            "order by importance desc, updated_at desc limit 8",
            (uid, pid, cid))
    except Exception:  # noqa: BLE001
        item_rows = []
    items = [ce._row_to_item(r) for r in item_rows]
    cp = _latest_snapshot_for(uid, crew_id=cid, post_id=pid, task_id=task_id, goal_id=goal_id)

    obj = ce.empty_summary()
    post_name = str((post or {}).get("name") or pid or "")
    crew_label = str((crew or {}).get("label") or cid or "")
    obj["objective"] = f"交接工作记忆：{post_name or '岗位'} / {crew_label or '员工'} → {to_crew_id or '岗位继任者'}"
    reqs = []
    if pid:
        reqs.append(f"岗位：{pid} {post_name}")
    if cid:
        reqs.append(f"原员工实例：{cid} {crew_label}")
    if note:
        reqs.append(f"交接说明：{note[:800]}")
    obj["requirements"] = reqs
    obj["decisions"] = []
    obj["completed"] = []
    obj["active"] = [f"{r.get('id')} [{r.get('state')}] {r.get('title')}" for r in open_tasks]
    obj["blocked"] = []
    obj["next_move"] = ["继任员工先复核上述待办、岗位记忆包与最近检查点，再继续推进；不重做已完成轮次"]
    obj["relevant_files"] = []
    ctx_lines: list[str] = []
    if post:
        ctx_lines.append("岗位记忆：" + post_pack_body(post)[:900])
    if items:
        ctx_lines.append("已沉淀岗位/员工记忆块：" + "；".join(
            f"{it.get('title') or it.get('id')}（{it.get('ctx_type')}）" for it in items[:6]))
    if cp and str(cp.get("summary_text") or "").strip():
        ctx_lines.append(f"最近检查点 {cp.get('id')}（{cp.get('summary_source')}）：{str(cp.get('summary_text'))[:1200]}")
    obj["important_context"] = ctx_lines
    text = ce.render_summary(obj, max_chars=2400)
    if not text.strip():
        text = f"交接 {post_name or pid or crew_label or cid}：{note or '无补充说明'}"
    cats = [{"key": "checkpoint", "tokens": ce.approx_tokens(text), "chars": len(text), "items": 1}]
    try:
        snap = ce.record_snapshot(
            uid, surface="other", trigger="handover", post_id=pid,
            crew_id=str(to_crew_id or cid or ""), ai_id=str(ai_id or ""),
            goal_id=str(goal_id or ""), task_id=str(task_id or ""),
            summary=obj, summary_text=text, summary_source="manual",
            categories=cats, tokens={"used": ce.approx_tokens(text)},
            window_tokens=0, budget_tokens=0, idempotent=False,
            exec_fn=_exec, one_fn=_one,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("handover snapshot failed: %s", type(exc).__name__)
        raise
    scope_kind = "post" if pid else "crew"
    scope_id = pid or cid
    if not scope_id:
        raise ValueError("handover 需要 post_id / crew_id / ai_id 至少一个")
    title = f"交接：{crew_label or post_name or scope_id} → {to_crew_id or '岗位继任者'}"[:140]
    ch = ce.content_hash((title + "\n" + text).strip())
    existing = None
    try:
        existing = _one("select * from mem.ctx_item where user_id=%s and scope_kind=%s and scope_id=%s "
                        "and ctx_type='handover' and content_hash=%s and status in ('active','pinned') limit 1",
                        (uid, scope_kind, scope_id, ch))
    except Exception:  # noqa: BLE001
        existing = None
    if existing:
        item = ce._row_to_item(existing)
    else:
        tags = derive_tags(
            " ".join([text[:2000], post_name, str((post or {}).get("duties") or ""), crew_label]),
            extra=["交接", "handover", pid, cid, str(to_crew_id or "")], limit=32)
        r = ce.create_item(
            uid, scope_kind=scope_kind, scope_id=scope_id, ctx_type="handover", title=title,
            body=text, tokens_est=0, stability="dynamic", ctx_source="manual",
            source_refs=[{"kind": "handover", "snapshot_id": snap.get("id"),
                          "from_crew": cid, "to_crew": str(to_crew_id or "")},
                         {"kind": "post", "id": pid}],
            tags=tags, quality=0.8, importance=4, status="active",
            reviewed_by="opencode", review_note="P1 handover", exec_fn=_exec, one_fn=_one,
        )
        item = r.get("item") or {}
    return {"ok": True, "snapshot_id": snap.get("id"), "item_id": item.get("id"),
            "handover_text": text, "post_id": pid, "from_crew_id": cid,
            "to_crew_id": str(to_crew_id or ""), "scope_kind": scope_kind, "scope_id": scope_id,
            "open_tasks": [r.get("id") for r in open_tasks]}


# ── HTTP 路由 ────────────────────────────────────────────────────────────────

def _uid(request: Request) -> str:
    state = getattr(request, "state", None)
    user = getattr(state, "user", None) if state is not None else None
    if isinstance(user, dict):
        user = user.get("user_id") or user.get("id")
    return str(user or DEFAULT_USER)


def _err(msg: str, code: int = 400) -> JSONResponse:
    return JSONResponse({"ok": False, "error": msg}, status_code=code)


def register_context_p1(mcp) -> None:
    """注册 /console/api/context/{posts/sync,extract,affinity,handover}。"""

    async def ctx_sync_posts(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            return _err("请求体必须是 JSON 对象")
        try:
            return JSONResponse(sync_post_packs(_uid(request), post_id=str(body.get("post_id", ""))))
        except Exception as exc:  # noqa: BLE001
            log.warning("ctx sync posts failed: %s", type(exc).__name__)
            return _err("同步岗位记忆包失败（请确认 ctx_item 迁移已执行）", 503)

    async def ctx_extract(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            return _err("请求体必须是 JSON 对象")
        tid = str(body.get("task_id", "")).strip()
        if not tid:
            return _err("task_id 必填")
        try:
            return JSONResponse(extract_task_experience(tid, _uid(request), force=bool(body.get("force"))))
        except ValueError as exc:
            return _err(str(exc), 400)
        except Exception as exc:  # noqa: BLE001
            log.warning("ctx extract failed: %s", type(exc).__name__)
            return _err("抽取任务经验失败", 503)

    async def ctx_affinity(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            return _err("请求体必须是 JSON 对象")
        text = str(body.get("text", ""))
        if not text.strip():
            return _err("text 必填")
        uid = _uid(request)
        sugs = affinity_suggest(uid, text, limit=int(body.get("limit") or 5))
        return JSONResponse({"ok": True, "suggestions": sugs, "route": affinity_route(uid, text),
                             "tags": derive_tags(text, limit=32)})

    async def ctx_handover(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:  # noqa: BLE001
            body = {}
        if not isinstance(body, dict):
            return _err("请求体必须是 JSON 对象")
        try:
            return JSONResponse(handover(
                _uid(request), post_id=str(body.get("post_id", "")),
                crew_id=str(body.get("crew_id", "")), ai_id=str(body.get("ai_id", "")),
                from_crew_id=str(body.get("from_crew_id", "")),
                to_crew_id=str(body.get("to_crew_id", "")),
                task_id=str(body.get("task_id", "")), goal_id=str(body.get("goal_id", "")),
                note=str(body.get("note", "")),
            ))
        except ValueError as exc:
            return _err(str(exc), 400)
        except Exception as exc:  # noqa: BLE001
            log.warning("ctx handover failed: %s", type(exc).__name__)
            return _err("生成交接快照失败", 503)

    mcp.custom_route("/console/api/context/posts/sync", methods=["POST"])(ctx_sync_posts)
    mcp.custom_route("/console/api/context/extract", methods=["POST"])(ctx_extract)
    mcp.custom_route("/console/api/context/affinity", methods=["POST"])(ctx_affinity)
    mcp.custom_route("/console/api/context/handover", methods=["POST"])(ctx_handover)
