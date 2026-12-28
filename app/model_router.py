"""模型供应商路由 / 别名解析 / 失败降级（2026-12-26，P0）。

复用 mem.llm_vendor + mem.llm_model（唯一真源，见 llm_panel_source）：
  * match_model_ref：mdl-* 主键 / vendor/model / model_id / label / 别名 → 模型行；
  * parse_model_intent：从团队群聊自然语言里识别「让 X 模型去做 …」并解析到已配置模型；
    未配置的供应商（如 ai_roster 里出现但 llm_vendor 没登记的 opencode-go）明确返回
    unresolved + 同名可用候选，不静默替换；
  * resolve_chain：task.want_model → goal/brief.model_policy → ai_roster.meta.model_order
    → 默认模型（+ 环境变量 TEAM_MODEL_FALLBACKS 候选），全部解析为 Endpoint；
  * complete_chain：按候选顺序调用 /chat/completions；仅在可降级错误（401/402/403/
    404/408/429/5xx、连接/超时、空正文）且尚未向调用方产出任何内容时切下一候选；
    400/422 输入/参数错误不降级（reasoning_effort 不支持则同候选去掉该字段重试一次）；
    返回实际命中的 model/vendor/fallback_from，供 task_run_log 记录，密钥不打印。
"""
from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
from typing import Any
from urllib.request import Request as UrlRequest, urlopen

from .config import DEFAULT_USER, MEM_DSN
from . import llm_panel_source
from .console import _one, _rows

log = logging.getLogger("zhishu-memory.model_router")

_FALLBACK_STATUS = {401, 402, 403, 404, 408, 409, 425, 429}
_HARD_STATUS = {400, 413, 422}
_ENV_FALLBACK = "TEAM_MODEL_FALLBACKS"


# ── 基础工具 ────────────────────────────────────────────────────────────────
def _compact(s: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", str(s or "").lower())


def _public(cand: dict[str, Any]) -> dict[str, Any]:
    return {
        "model_pk": cand.get("model_pk") or "",
        "model": cand.get("model") or "",
        "label": cand.get("label") or cand.get("model") or "",
        "vendor_id": cand.get("vendor_id") or "",
        "vendor_key": cand.get("vendor_key") or "",
        "vendor_name": cand.get("vendor_name") or "",
    }


def _cand(row: dict[str, Any]) -> dict[str, Any] | None:
    ep = llm_panel_source.endpoint_for_row(row)
    if ep is None or not getattr(ep, "configured", False):
        return None
    return {
        "model_pk": str(row.get("model_pk") or ""),
        "model": str(row.get("model_id") or row.get("model") or ""),
        "label": str(row.get("label") or row.get("model_id") or ""),
        "vendor_id": str(row.get("vendor_id") or ""),
        "vendor_key": str(row.get("vendor_key") or ""),
        "vendor_name": str(row.get("vendor_name") or ""),
        "is_default": bool(row.get("is_default")),
        "is_free": bool(row.get("is_free")),
        "priority_order": int(row.get("priority_order") or 100),
        "row": row,
        "endpoint": ep,
    }


def _rows_cands(uid: str) -> list[dict[str, Any]]:
    try:
        rows = llm_panel_source.list_enabled_models(uid)
    except Exception:  # noqa: BLE001
        log.exception("list_enabled_models failed uid=%s", uid)
        rows = []
    out = []
    for r in rows:
        c = _cand(r)
        if c:
            out.append(c)
    return out


def _suggestions(cands: list[dict[str, Any]], limit: int = 5) -> list[dict[str, Any]]:
    return [_public(c) for c in cands[:limit]]


def _norm_ref(ref: str) -> str:
    return str(ref or "").strip().lower()


def match_model_ref(user_id: str | None, ref: str,
                    cands: list[dict[str, Any]] | None = None) -> dict[str, Any] | None:
    """按 mdl-* / vendor/model / model_id / label / 紧凑别名解析到单个可用模型。"""
    r = _norm_ref(ref)
    if not r:
        return None
    cs = cands if cands is not None else _rows_cands(user_id or DEFAULT_USER)
    if not cs:
        return None
    # 1) 精确：model_pk / model_id / label / vendor_key/model_id / vendor_key:model_id
    for c in cs:
        keys = {
            str(c["model_pk"]).lower(),
            c["model"].lower(),
            c["label"].lower(),
            f"{c['vendor_key']}/{c['model']}".lower(),
            f"{c['vendor_key']}:{c['model']}".lower(),
        }
        if r in keys:
            return c
    # 2) 模型尾部（A/B 型 model_id：vendor/model 去掉 vendor 前缀）
    tail = r.split("/", 1)[-1]
    for c in cs:
        ctail = c["model"].split("/", 1)[-1].lower()
        if tail == ctail or tail == c["label"].lower():
            return c
    # 3) 紧凑别名（忽略 - _ / . 空格）
    cp = _compact(r)
    if cp:
        for c in cs:
            if cp in {_compact(c["model"]), _compact(c["label"]),
                      _compact(c["model"].split("/", 1)[-1]),
                      _compact(f"{c['vendor_key']}{c['model']}")}:
                return c
    return None


# ── 自然语言模型意图 ─────────────────────────────────────────────────────────
def _tail_tokens(model: str) -> list[str]:
    tail = str(model or "").split("/", 1)[-1].lower()
    return [t for t in re.split(r"[^a-z0-9]+", tail) if t]


def _model_pattern(model: str) -> re.Pattern[str] | None:
    toks = _tail_tokens(model)
    if not toks:
        return None

    def _one(t: str) -> str:
        if re.fullmatch(r"v\d+", t):  # deepseek-v4.1-flash 允许写成 deepseek 4.1 flash
            return r"v?" + re.escape(t[1:])
        return re.escape(t)

    # 模型名 tokens 间允许 . - _ / 空格；边界避免短模型误命中更长模型（如 glm-5 vs glm-5.1）
    body = r"[^a-z0-9]{0,3}".join(_one(t) for t in toks)
    try:
        return re.compile(r"(?<![a-z0-9_.-])" + body + r"(?![a-z0-9_.-])")
    except re.error:
        return None


def _roster_aliases(uid: str) -> list[dict[str, str]]:
    try:
        rows = _rows("select distinct vendor, model from mem.ai_roster "
                     "where user_id=%s and coalesce(vendor,'')<>''", (uid,))
    except Exception:  # noqa: BLE001
        return []
    return [{"vendor": str(r.get("vendor") or ""), "model": str(r.get("model") or "")}
            for r in rows if str(r.get("vendor") or "").strip()]


def parse_model_intent(user_id: str | None, text: str,
                       cands: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """从群聊文本识别模型指定。

    返回：
      {"requested": "", "ok": True, "model": None, ...}                     无模型提及
      {"requested": "<ref>", "ok": True, "model": {public}, ...}            已解析
      {"requested": "<ref>", "ok": False, "error": "...", "suggestions":[]} 提及但未配置/不可用
    """
    uid = user_id or DEFAULT_USER
    t = str(text or "")
    low = t.lower()
    cs = cands if cands is not None else _rows_cands(uid)
    out: dict[str, Any] = {"requested": "", "ok": True, "model": None,
                           "unresolved": False, "error": "", "suggestions": []}

    # 1) 显式 mdl-* 主键
    m = re.search(r"\bmdl-[a-z0-9]+\b", low)
    if m:
        ref = m.group(0)
        hit = match_model_ref(uid, ref, cs)
        if hit:
            out.update(requested=ref, model=_public(hit))
            return out
        out.update(requested=ref, ok=False, unresolved=True,
                   error=f"模型 {ref} 不存在或未启用；请先在「模型管理」配置并启用",
                   suggestions=_suggestions(cs))
        return out

    vendor_keys: dict[str, str] = {}
    vendor_names: dict[str, str] = {}
    for c in cs:
        if c["vendor_key"]:
            vendor_keys[c["vendor_key"].lower()] = c["vendor_key"]
        if c["vendor_name"]:
            vendor_names[c["vendor_name"].lower()] = c["vendor_name"]
    compact_text = _compact(t)

    # 已配置供应商被提及（vendor_key / vendor_name / vendor_name 里的词，如「七牛」「星辰」）
    hinted_vendor_ids: set[str] = set()
    hinted_vendor_keys: set[str] = set()
    for c in cs:
        vk = c["vendor_key"].lower()
        vn = c["vendor_name"].lower()
        hit = False
        if vk and (vk in low or (_compact(vk) and _compact(vk) in compact_text)):
            hit = True
        if vn and (vn in low or (_compact(vn) and len(_compact(vn)) >= 3 and _compact(vn) in compact_text)):
            hit = True
        if not hit and vn:
            for tok in re.findall(r"[a-z]{4,}|[\u4e00-\u9fff]{2,}", vn):
                ct = _compact(tok)
                if (tok in low) or (len(ct) >= 3 and ct in compact_text):
                    hit = True
                    break
        if hit:
            hinted_vendor_ids.add(c["vendor_id"])
            if vk:
                hinted_vendor_keys.add(vk)

    # 2) ai_roster 里出现但 llm_vendor 未登记的供应商（如 opencode-go）
    configured_vendor_keys = set(vendor_keys)
    unconfigured_vendor = ""
    for al in _roster_aliases(uid):
        v = al["vendor"].strip()
        if not v or v.lower() in configured_vendor_keys:
            continue
        cv = _compact(v)
        if (v.lower() in low) or (len(cv) >= 4 and cv in compact_text):
            unconfigured_vendor = v
            break

    # 3) 配置模型匹配（按模型尾部名字 regex；多个取分数高/默认/免费优先）
    matched: list[dict[str, Any]] = []
    for c in cs:
        pat = _model_pattern(c["model"])
        if pat is not None and pat.search(low):
            matched.append(c)
            continue
        # 紧凑别名兜底（短标签/label）
        cp = _compact(c["model"].split("/", 1)[-1])
        if cp and len(cp) >= 5 and cp in compact_text:
            matched.append(c)

    if hinted_vendor_ids:
        by_vendor = [c for c in matched if c["vendor_id"] in hinted_vendor_ids]
        if by_vendor:
            matched = by_vendor
        elif matched:
            # 指定了供应商但该供应商下没有这个模型 → 不静默换供应商
            suggested = matched[:5]
            out.update(requested=f"{'/'.join(sorted(hinted_vendor_keys))}/{matched[0]['model']}",
                       ok=False, unresolved=True,
                       error=f"指定供应商（{'/'.join(sorted(hinted_vendor_keys))}）下没有匹配模型；"
                             f"已配置同名候选：{', '.join(f'{x['label']}（{x['model_pk']}）' for x in suggested)}",
                       suggestions=_suggestions(suggested))
            return out
    if matched:
        matched = sorted(matched, key=lambda c: (not c["is_default"], not c["is_free"],
                                                 c["priority_order"], c["model_pk"]))
    if unconfigured_vendor:
        sugg = matched[:5] or cs[:5]
        req = unconfigured_vendor
        if matched:
            req = f"{unconfigured_vendor}/{matched[0]['model']}"
        out.update(requested=req, ok=False, unresolved=True,
                   error=f"供应商 {unconfigured_vendor} 尚未在模型管理登记（无 base_url/key/模型行），"
                         f"当前不能路由到它；可用同名候选："
                         + ("；".join(f"{x['label']}（{x['model_pk']}，供应商 {x['vendor_key']}）" for x in sugg[:3]) or "无"),
                   suggestions=_suggestions(sugg))
        return out
    if matched:
        out.update(requested=matched[0]["model"], model=_public(matched[0]))
        return out
    return out


# ── 路由链 ───────────────────────────────────────────────────────────────────
def _parse_refs(v: Any) -> list[str]:
    out: list[str] = []
    if v is None:
        return out
    if isinstance(v, str):
        parts = v.split(",")
    elif isinstance(v, (list, tuple, set)):
        parts = []
        for x in v:
            parts.extend(str(x).split(","))
    else:
        parts = [str(v)]
    for p in parts:
        s = str(p or "").strip()
        if s and s not in out:
            out.append(s)
    return out


def _goal_policy(uid: str, goal_id: str) -> dict[str, Any]:
    gid = str(goal_id or "").strip()
    if not gid:
        return {}
    try:
        row = _one("select meta from mem.goal where user_id=%s and id=%s", (uid, gid))
    except Exception:  # noqa: BLE001
        return {}
    meta = (row or {}).get("meta")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:  # noqa: BLE001
            meta = {}
    pol = (meta or {}).get("model_policy") if isinstance(meta, dict) else {}
    return pol if isinstance(pol, dict) else {}


def _roster_order(uid: str, ai_id: str) -> list[str]:
    aid = str(ai_id or "").strip()
    if not aid:
        return []
    try:
        row = _one("select meta from mem.ai_roster where user_id=%s and id=%s", (uid, aid))
    except Exception:  # noqa: BLE001
        return []
    meta = (row or {}).get("meta")
    if isinstance(meta, str):
        try:
            meta = json.loads(meta)
        except Exception:  # noqa: BLE001
            meta = {}
    if not isinstance(meta, dict):
        return []
    return _parse_refs(meta.get("model_order")) + _parse_refs(meta.get("fallback_models"))


def resolve_chain(user_id: str | None, task: dict[str, Any] | None = None,
                  goal_id: str = "", explicit_refs: Any = None,
                  roster_ai: str = "", cands: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """解析任务/目标的模型执行链。

    优先级：explicit_refs[0] / task.want_model → brief.model_policy.primary →
    goal.meta.model_policy.primary → ai_roster.meta.model_order[0] → 默认模型；
    之后追加 fallbacks / model_order 其余 / TEAM_MODEL_FALLBACKS，去重。
    显式 primary 解析不到 → ok=False（不静默退回默认）。
    """
    uid = user_id or DEFAULT_USER
    cs = cands if cands is not None else _rows_cands(uid)
    if not cs:
        return {"ok": False, "error": "没有可用模型（mem.llm_model 无启用行或供应商非 active）",
                "primary": None, "chain": [], "suggestions": []}
    task = task if isinstance(task, dict) else {}
    brief = task.get("brief") if isinstance(task.get("brief"), dict) else {}
    if isinstance(brief, str):
        try:
            brief = json.loads(brief)
        except Exception:  # noqa: BLE001
            brief = {}
    if not isinstance(brief, dict):
        brief = {}
    tpol = brief.get("model_policy") if isinstance(brief.get("model_policy"), dict) else {}
    gpol = _goal_policy(uid, goal_id or str(task.get("goal_id") or ""))

    req_primary: list[str] = []
    opt_refs: list[str] = []
    ex = _parse_refs(explicit_refs)
    if ex:
        req_primary.append(ex[0])
        opt_refs.extend(ex[1:])
    wm = str(task.get("want_model") or "").strip()
    if wm:
        req_primary.append(wm)
    if tpol.get("primary"):
        req_primary.append(str(tpol["primary"]))
    if gpol.get("primary"):
        req_primary.append(str(gpol["primary"]))
    # 一级 fallback 候选
    opt_refs.extend(_parse_refs(tpol.get("fallbacks")))
    opt_refs.extend(_parse_refs(gpol.get("fallbacks")))
    aid = str(task.get("want_ai") or task.get("ai_id") or roster_ai or "").strip()
    opt_refs.extend(_roster_order(uid, aid))
    opt_refs.extend(_parse_refs(os.environ.get(_ENV_FALLBACK) or ""))
    primary_ref = req_primary[0] if req_primary else ""
    if not primary_ref:
        # 默认模型（list_enabled_models 已按 default/free/priority 排序）
        primary = cs[0]
    else:
        hit = match_model_ref(uid, primary_ref, cs)
        if not hit:
            return {"ok": False, "error": f"指定模型不存在或未启用：{primary_ref}",
                    "primary": None, "chain": [], "requested": primary_ref,
                    "suggestions": _suggestions(cs)}
        primary = hit
    chain: list[dict[str, Any]] = [primary]
    seen = {primary["model_pk"]}
    for ref in req_primary[1:] + opt_refs:
        hit = match_model_ref(uid, ref, cs)
        if hit and hit["model_pk"] not in seen:
            chain.append(hit)
            seen.add(hit["model_pk"])
    # 全局默认模型永远作为最后一道降级兜底（显式指定非默认模型时，失败可回落并留 fallback_from）
    if cs and cs[0]["model_pk"] not in seen:
        chain.append(cs[0])
        seen.add(cs[0]["model_pk"])
    return {"ok": True, "primary": _public(primary), "chain": chain,
            "policy": {"primary": primary["model_pk"],
                       "fallbacks": [c["model_pk"] for c in chain[1:]]}}


# ── 调用与降级 ───────────────────────────────────────────────────────────────
def _sanitize(text: Any, key: str) -> str:
    s = str(text or "")
    if key and key in s:
        s = s.replace(key, "****")
    return s[:300]


def _auth_headers(ep: Any) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    key = str(getattr(ep, "key", "") or "")
    extra = getattr(ep, "extra", {}) or {}
    style = str(extra.get("auth_style") or "bearer").lower()
    if key:
        if style == "header":
            headers["x-api-key"] = key
        else:
            headers["Authorization"] = f"Bearer {key}"
    return headers


def _post_once(ep: Any, payload: dict[str, Any], timeout: float) -> tuple[int | None, str]:
    """返回 (HTTP 状态码, 响应正文/错误文本)；网络错误 status=None。"""
    headers = _auth_headers(ep)
    extra_body = (getattr(ep, "extra", {}) or {}).get("body")
    body = dict(payload)
    if isinstance(extra_body, dict):
        body.update(extra_body)
    req = UrlRequest(ep.chat_url(), data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
                     headers=headers, method="POST")
    try:
        with urlopen(req, timeout=timeout) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            raw = resp.read().decode("utf-8", "replace")
        return status, raw
    except urllib.error.HTTPError as e:
        try:
            raw = e.read().decode("utf-8", "replace")
        except Exception:  # noqa: BLE001
            raw = str(e)
        return int(e.code), raw
    except Exception as e:  # noqa: BLE001
        return None, f"{type(e).__name__}: {e}"


def _extract_content(raw: str) -> tuple[str, str, dict]:
    try:
        data = json.loads(raw) if isinstance(raw, str) else raw
    except Exception:  # noqa: BLE001
        return "", "", {}
    try:
        ch = (data.get("choices") or [])[0]
        msg = ch.get("message") or {}
        return str(msg.get("content") or ""), str(ch.get("finish_reason") or ""), (data.get("usage") or {})
    except Exception:  # noqa: BLE001
        return "", "", {}


def complete_chain(chain: list[dict[str, Any]], system: str, user: str,
                   max_tokens: int = 2400, timeout: float = 180.0,
                   temperature: float | None = None) -> dict[str, Any]:
    """按 chain 顺序调用模型；返回 {content, model_pk, model, label, vendor_id,
    vendor_key, vendor_name, fallback_from, attempts, usage}。"""
    if not chain:
        raise RuntimeError("模型路由链为空")
    budgets_base = max(800, int(max_tokens))
    attempts: list[dict[str, Any]] = []
    last_err = "LLM 无输出"
    primary_pk = chain[0].get("model_pk") or ""
    fallback_from: dict[str, Any] | None = None
    for idx, cand in enumerate(chain):
        ep = cand["endpoint"]
        budgets = []
        for b in (budgets_base, min(budgets_base * 2, 16000)):
            if b not in budgets:
                budgets.append(b)
        cand_err = ""
        for budget in budgets:
            payload: dict[str, Any] = {
                "model": ep.model,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "max_tokens": budget,
                "reasoning_effort": "low",
            }
            if temperature is not None:
                payload["temperature"] = temperature
            status, raw = _post_once(ep, payload, timeout)
            # 个别供应商不认识 reasoning_effort：同候选去掉该字段重试一次（不算降级）
            if status in (400, 422) and ("reasoning_effort" in raw.lower()
                                         or "reasoning effort" in raw.lower()):
                payload.pop("reasoning_effort", None)
                status, raw = _post_once(ep, payload, timeout)
            if status != 200:
                err = _sanitize(raw, ep.key)
                cand_err = f"HTTP {status}: {err}" if status is not None else err
                if status is None or status in _FALLBACK_STATUS or status >= 500:
                    break  # 可降级错误：直接换下一候选（不再试更大 budget）
                # 400/413/422 输入/参数错误：不降级，直接抛
                attempts.append({"model_pk": cand["model_pk"], "model": cand["model"],
                                 "vendor_key": cand["vendor_key"], "error": cand_err})
                raise RuntimeError(f"模型输入/参数错误（不降级）[{cand['label']}]: {cand_err}")
            content, finish, usage = _extract_content(raw)
            if content.strip():
                attempts.append({"model_pk": cand["model_pk"], "model": cand["model"],
                                 "vendor_key": cand["vendor_key"], "ok": True})
                return {
                    "content": content,
                    "model_pk": cand["model_pk"],
                    "model": cand["model"],
                    "label": cand["label"],
                    "vendor_id": cand["vendor_id"],
                    "vendor_key": cand["vendor_key"],
                    "vendor_name": cand["vendor_name"],
                    "fallback_from": fallback_from if idx > 0 else None,
                    "attempts": attempts,
                    "usage": usage,
                    "finish_reason": finish,
                }
            cand_err = f"空正文（budget={budget} finish={finish} usage={usage}）"
            last_err = cand_err
        attempts.append({"model_pk": cand["model_pk"], "model": cand["model"],
                         "vendor_key": cand["vendor_key"], "error": cand_err})
        if idx == 0:
            fallback_from = {"model_pk": primary_pk, "model": cand["model"],
                             "error": cand_err[:200]}
        last_err = cand_err or last_err
    raise RuntimeError(f"模型调用全部失败（已试 {len(attempts)} 个候选）：{last_err}")
