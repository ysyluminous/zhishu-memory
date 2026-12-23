"""异步回写整理进程（B2 / t-20261217-fcbeba）。

用户痛点原话：「除了任务卡还有思路、项目和功能等其他几十个实体类型，如果我不说，
就永远不会写回任务日志或者别的实体入库……应该有一个异步进程专门负责摘要和实体划分以及整理。」

本模块是 R1 内核的一个 server job，每轮 tick 做一次「缺口扫描 → 分类 → 提议 → 出报告」。

v1 口径（明确边界，不越权）：
- **只扫描 + 分类 + 提议**：命中已有实体的只统计；疑似新实体的写 `mem.entity_register_suggestion`
  （state=pending，复用 agent_pipeline.suggest_entity 的幂等 upsert），**绝不自动挂载/自动建表**
  ——自动挂载留 v2，本报告与指标都会如实标注 auto_mount=false。
- 三类缺口来源：
  ① `mem.task_event action='writeback_missing'`（近 N 天，按 reason 聚类）；
  ② `mem.entity_register_suggestion state='pending'`（含超期 >7 天）；
  ③ 未归类线索：近期 task_event 正文与 extract.body 里的引号名词/「XX实体·XX表」提及，
     去掉已在注册表中的，按频次出候选清单。
- 判定方式：**规则模式**。LLM 策展人（app/curator.py）当前未接常驻调度，故 v1 不做 AI 判定；
  报告头必须写明「未启用 AI 判定」，不得让读者误以为分类经过模型复核。
- 产出：`mem.doc` 路径 `review/writeback-sweep-<yyyymmdd>.md`（同日覆盖）+ `mem.rsi_metric`。
- 配置：`mem.prompt_template` key=`writeback_sweep.config`，template JSON
  `{enabled:bool, days:int, auto_mount:bool}`；auto_mount 恒按 false 处理（v2 才开放）。

失败隔离：调用方（loop_daemon）已对单 job try/except；本函数内部各段也分别容错，
任何一段炸掉都不影响其余统计与报告落盘。
"""
from __future__ import annotations

import hashlib
import json
import logging
import re
from datetime import datetime, timedelta, timezone
from typing import Any

import psycopg

from .config import MEM_DSN

log = logging.getLogger("dsh-zhishu-memory.writeback_sweep")

TZ = timezone(timedelta(hours=8))
CFG_KEY = "writeback_sweep.config"
CFG_TTL = 30.0
DEFAULT_DAYS = 30
STALE_DAYS = 7          # suggestion 超过 N 天未处理视为超期
MAX_LEADS = 20          # 未归类线索候选上限
MAX_BODY_CHARS = 120    # 单条正文进报告的截断长度

_CFG_CACHE: dict[str, Any] = {"at": 0.0, "enabled": True, "days": DEFAULT_DAYS,
                              "auto_mount": False}

# 「疑似新实体」的弱信号：引号内的短名词，或「XX实体 / XX表 / XX卡片」句式
# 仅取「XX实体 / XX表 / XX卡片 / XX类型」这种明确带类型后缀的句式；
# v1 不用引号抽词——会话语料里引号常跨句配对，会切出「不代/从六个」这类碎片。
_NOUN_HINT = re.compile(r"([一-龥A-Za-z][一-龥A-Za-z0-9_.]{1,20})(?:实体|表|卡片|类型)")
_STOP = {"一个", "这个", "那个", "我们", "你们", "他们", "可以", "需要", "已经", "但是",
         "如果", "所以", "然后", "现在", "目前", "今天", "昨天", "这里", "那里", "什么",
         "怎么", "不是", "没有", "就是", "还是", "觉得", "感觉", "应该", "可能"}
_EDGE_JUNK = set("的了是在和与或不就都也还再又被把从向对给按以为于由当且而其此该各每某着地得及等之")
# 候选内部含动作词 → 多半是「页面新建表」这类动宾短语，不是实体名
_ACT_WORD = re.compile(r"新建|新增|添加|修改|删除|更新|查询|导入|导出|生成|处理|执行|验证|验|测试|配置|初始化|迁移|同步|备份|回滚|部署|发布|作废|对照|基准")
# 候选内部含这些字 → 多半是从句中切来的碎片（「验过才进」「产出只写」）
_FRAG_CHAR = set("才只就也还再又被把要会能得且并而或很最更太非常已曾经没未别勿")
HIGH_CONF_HITS = 2     # 命中 ≥2 次才写登记建议；=1 只在报告里列低频线索


def _now() -> datetime:
    return datetime.now(TZ)


def _cfg_row() -> dict[str, Any] | None:
    with psycopg.connect(MEM_DSN, connect_timeout=8) as c:
        with c.cursor() as cur:
            cur.execute(
                "select * from mem.prompt_template where key=%s order by version desc limit 1",
                (CFG_KEY,))
            return cur.fetchone()


def ensure_default_cfg() -> dict[str, Any]:
    """幂等建默认配置行（enabled=true，仅扫描提议）。"""
    row = _cfg_row()
    if row is None:
        payload = json.dumps({"enabled": True, "days": DEFAULT_DAYS, "auto_mount": False},
                             ensure_ascii=False)
        with psycopg.connect(MEM_DSN, connect_timeout=8) as c:
            with c.cursor() as cur:
                cur.execute(
                    """insert into mem.prompt_template
                         (key,version,source_type,title,description,template,output_schema,
                          model,temperature,enabled,output_target,batch_size,concurrency)
                       values (%s,1,'loop',%s,%s,%s,%s::jsonb,'',0,true,'',1,1)
                       on conflict (key,version) do nothing""",
                    (CFG_KEY, "回写整理进程配置", "B2 异步整理：开关/回溯天数（v1 只提议不挂载）",
                     payload, json.dumps({}, ensure_ascii=False)))
            c.commit()
    return read_cfg(force=True)


def read_cfg(force: bool = False) -> dict[str, Any]:
    now = datetime.now().timestamp()
    if not force and now - _CFG_CACHE["at"] < CFG_TTL:
        return dict(_CFG_CACHE)
    enabled, days, auto_mount = True, DEFAULT_DAYS, False
    row = _cfg_row()
    if row is not None:
        try:
            obj = json.loads(str(row.get("template") or "{}"))
        except Exception:  # noqa: BLE001
            obj = {}
        enabled = bool(obj.get("enabled", True))
        try:
            days = max(1, int(obj.get("days") or DEFAULT_DAYS))
        except (TypeError, ValueError):
            days = DEFAULT_DAYS
        # v1 恒不自动挂载：即使配置写了 true 也降级，并在返回值里标明被降级
        auto_mount = False
    _CFG_CACHE.update(at=now, enabled=enabled, days=days, auto_mount=auto_mount)
    return dict(_CFG_CACHE)


def _llm_judge_available() -> tuple[bool, str]:
    """AI 判定是否可用。v1：curator 未接常驻调度 → 不可用，如实说明。"""
    return False, "curator 未接入常驻调度，v1 仅规则模式（报告已标注）"


# ── 各扫描段（各自容错，返回 dict）────────────────────────────────────────
def _scan_missing(days: int) -> dict[str, Any]:
    since = _now() - timedelta(days=days)
    rows = []
    with psycopg.connect(MEM_DSN, connect_timeout=8) as c:
        with c.cursor() as cur:
            cur.execute(
                """select payload->>'reason' as reason, count(*) n,
                          min(created_at)::date::text first_d,
                          max(created_at)::date::text last_d,
                          (array_agg(card_key order by created_at desc))[1] sample_card,
                          (array_agg(payload->>'session_id' order by created_at desc))[1] sample_session
                   from mem.task_event
                   where action='writeback_missing' and created_at >= %s
                   group by 1 order by 2 desc""",
                (since,))
            for r in cur.fetchall():
                rows.append({"reason": str(r[0] or "(空)"), "n": int(r[1]),
                             "first": r[2], "last": r[3],
                             "sample_card": r[4] or "", "sample_session": r[5] or ""})
    return {"since": since.date().isoformat(), "groups": rows,
            "total": int(sum(g["n"] for g in rows))}


def _scan_suggestions() -> dict[str, Any]:
    now = _now()
    rows = []
    with psycopg.connect(MEM_DSN, connect_timeout=8) as c:
        with c.cursor() as cur:
            cur.execute(
                """select proposed_key, reason, state, created_at::date::text d,
                          date_part('day', now()-created_at) age_days
                   from mem.entity_register_suggestion
                   where user_id='owner'
                   order by created_at desc limit 100""")
            for r in cur.fetchall():
                rows.append({"key": str(r[0]), "reason": str(r[1] or "")[:MAX_BODY_CHARS],
                             "state": str(r[2]), "created": r[3],
                             "stale": float(r[4] or 0) > STALE_DAYS})
    pending = [r for r in rows if r["state"] == "pending"]
    return {"total": len(rows), "pending": len(pending),
            "stale_pending": len([r for r in pending if r["stale"]]), "items": rows[:20]}


def _registered_keys() -> set[str]:
    keys: set[str] = set()
    with psycopg.connect(MEM_DSN, connect_timeout=8) as c:
        with c.cursor() as cur:
            cur.execute("select entity_key, name_cn from mem.entity_registry "
                        "where status='active' or status is null")
            for k, cn in cur.fetchall():
                for v in (k, cn):
                    if v:
                        keys.add(str(v).strip().lower())
    return keys


def _collect_corpus(days: int, limit_per_source: int = 400) -> list[str]:
    """收集近 N 天的文本语料：task_event 正文 + extract.body 抽样。"""
    since = _now() - timedelta(days=days)
    out: list[str] = []
    with psycopg.connect(MEM_DSN, connect_timeout=8) as c:
        with c.cursor() as cur:
            cur.execute(
                """select coalesce(note,'') || ' ' || coalesce(payload::text,'')
                   from mem.task_event
                   where created_at >= %s and action in ('note','plan','retax','recover')
                   order by created_at desc limit %s""",
                (since, limit_per_source))
            out += [str(r[0]) for r in cur.fetchall()]
            cur.execute(
                """select title || ' ' || body from mem.extract
                   where created_at >= %s
                   order by created_at desc limit %s""",
                (since, limit_per_source))
            out += [str(r[0]) for r in cur.fetchall()]
    return out


def _leads(corpus: list[str], registered: set[str]) -> list[dict[str, Any]]:
    """从语料里提候选实体名：只认「XX实体/表/卡片/类型」句式。

    过滤顺序：长度 → 已登记/停用词 → 首尾虚字 → 内部动作词（动宾短语）。
    返回按频次降序，附带 high 标记（hits >= HIGH_CONF_HITS 才允许写建议）。
    """
    freq: dict[str, int] = {}
    for text in corpus:
        for m in _NOUN_HINT.finditer(text):
            w = m.group(1).strip(" .。,，、:：;；")
            if not w or len(w) < 2 or len(w) > 8:
                continue
            if w in _STOP or w.lower() in registered:
                continue
            if w[0] in _EDGE_JUNK or w[-1] in _EDGE_JUNK:
                continue
            if _ACT_WORD.search(w):
                continue
            if any(ch in _FRAG_CHAR for ch in w):
                continue
            if not re.search(r"[一-龥A-Za-z]", w):
                continue
            freq[w] = freq.get(w, 0) + 1
    ranked = sorted(freq.items(), key=lambda kv: (-kv[1], kv[0]))[:MAX_LEADS]
    return [{"name": k, "hits": v, "high": v >= HIGH_CONF_HITS} for k, v in ranked]


def _suggest(proposed_key: str, reason: str, user_id: str = "owner") -> bool:
    """复用 agent_pipeline.suggest_entity 的幂等 upsert；失败不抛（仅记日志）。"""
    try:
        from .agent_pipeline import suggest_entity
        res = suggest_entity(user_id, proposed_key, reason, "")
        return bool(res.get("created"))
    except Exception:  # noqa: BLE001
        log.exception("suggest_entity failed key=%s", proposed_key)
        return False


def _write_doc(report: dict[str, Any], user_id: str = "owner") -> str:
    d = _now().strftime("%Y%m%d")
    path = f"review/writeback-sweep-{d}.md"
    body = report["markdown"]
    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()[:16]
    with psycopg.connect(MEM_DSN, connect_timeout=8) as c:
        with c.cursor() as cur:
            cur.execute(
                """insert into mem.doc (path,kind,title,body,hash,updated_at,user_id,visibility)
                   values (%s,'review',%s,%s,%s,now(),%s,'personal')
                   on conflict (path) do update set
                     title=excluded.title, body=excluded.body, hash=excluded.hash,
                     updated_at=now(), kind='review'""",
                (path, f"回写整理日报 {d}", body, digest, user_id))
        c.commit()
    return path


def _write_metrics(metrics: list[tuple[str, float, dict[str, Any]]]) -> None:
    with psycopg.connect(MEM_DSN, connect_timeout=8) as c:
        with c.cursor() as cur:
            for name, value, detail in metrics:
                cur.execute(
                    """insert into mem.rsi_metric (at,metric,value,detail,source)
                       values (now(),%s,%s,%s::jsonb,'writeback_sweep')""",
                    (name, value, json.dumps(detail, ensure_ascii=False, default=str)))
        c.commit()


# ── 主入口 ────────────────────────────────────────────────────────────────
def run_sweep(user_id: str = "owner", dry_run: bool = False) -> dict[str, Any]:
    cfg = read_cfg(force=True)
    days = int(cfg["days"])
    llm_ok, llm_note = _llm_judge_available()

    missing = suggestions = {}
    leads: list[dict[str, Any]] = []
    errors: list[str] = []
    try:
        missing = _scan_missing(days)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"missing:{type(exc).__name__}:{exc}")
        log.exception("sweep segment missing failed")
    try:
        suggestions = _scan_suggestions()
    except Exception as exc:  # noqa: BLE001
        errors.append(f"suggestions:{type(exc).__name__}:{exc}")
        log.exception("sweep segment suggestions failed")
    try:
        reg = _registered_keys()
        leads = _leads(_collect_corpus(days), reg)
    except Exception as exc:  # noqa: BLE001
        errors.append(f"leads:{type(exc).__name__}:{exc}")
        log.exception("sweep segment leads failed")

    created: list[str] = []
    if not dry_run:
        for item in leads:
            if not item.get("high"):
                continue
            reason = (f"B2 规则扫描命中 {item['hits']} 次（{days} 天语料），"
                      "待人工确认是否登记为新实体")
            if _suggest(item["name"], reason, user_id):
                created.append(item["name"])

    md = _render_markdown(days, missing, suggestions, leads, created, llm_ok, llm_note, errors)
    doc_path = ""
    if not dry_run:
        try:
            doc_path = _write_doc({"markdown": md}, user_id)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"doc:{type(exc).__name__}:{exc}")
            log.exception("sweep doc write failed")
        try:
            _write_metrics([
                ("writeback.sweep.missing_events", float(missing.get("total", 0)),
                 {"since": missing.get("since", "")}),
                ("writeback.sweep.suggestions_pending", float(suggestions.get("pending", 0)),
                 {"stale": suggestions.get("stale_pending", 0)}),
                ("writeback.sweep.leads_found", float(len(leads)), {}),
                ("writeback.sweep.suggestions_created", float(len(created)), {}),
            ])
        except Exception:  # noqa: BLE001
            log.exception("sweep metrics write failed")

    result = {
        "ok": not errors,
        "dry_run": dry_run,
        "days": days,
        "ai_judge": {"enabled": llm_ok, "note": llm_note},
        "auto_mount": False,
        "missing": missing, "suggestions": suggestions,
        "leads": leads, "suggestions_created": created,
        "doc_path": doc_path, "errors": errors,
    }
    log.info("writeback sweep ok=%s missing=%s leads=%s created=%s doc=%s",
             result["ok"], missing.get("total"), len(leads), len(created), doc_path)
    return result


def _render_markdown(days: int, missing: dict, suggestions: dict, leads: list,
                     created: list, llm_ok: bool, llm_note: str, errors: list) -> str:
    now = _now().strftime("%Y-%m-%d %H:%M")
    lines = [
        f"# 回写整理日报（B2 / writeback_sweep）",
        "",
        f"- 生成时间：{now}",
        f"- 回溯窗口：{days} 天",
        f"- 判定方式：{'AI 策展人（LLM）' if llm_ok else '规则模式'}"
        + ("" if llm_ok else f"（{llm_note}）"),
        "- 自动挂载：**关闭**（v1 只写登记建议，需人工在治理页确认；v2 才评估自动挂载）",
        "",
        "## 1. 回写缺口（writeback_missing）",
        "",
    ]
    groups = missing.get("groups") or []
    if groups:
        lines += ["| 原因 | 次数 | 首次 | 最近 | 样例卡 | 样例会话 |",
                  "| --- | ---: | --- | --- | --- | --- |"]
        for g in groups:
            lines.append(f"| {g['reason']} | {g['n']} | {g['first']} | {g['last']} | "
                         f"{g['sample_card']} | {g['sample_session']} |")
        lines += ["", f"合计 **{missing.get('total', 0)}** 条（自 {missing.get('since')}）。", ""]
    else:
        lines += ["（窗口内无 writeback_missing 事件）", ""]

    lines += ["## 2. 实体登记建议（entity_register_suggestion）", "",
              f"- 待处理：**{suggestions.get('pending', 0)}**，其中超期 >{STALE_DAYS} 天："
              f"**{suggestions.get('stale_pending', 0)}**", ""]
    items = suggestions.get("items") or []
    if items:
        lines += ["| 建议 key | 状态 | 创建 | 超期 | 理由 |",
                  "| --- | --- | --- | --- | --- |"]
        for it in items:
            lines.append(f"| {it['key']} | {it['state']} | {it['created']} | "
                         f"{'是' if it['stale'] else ''} | {it['reason']} |")
        lines.append("")

    lines += ["## 3. 未归类线索（规则抽取的疑似新实体）", ""]
    if leads:
        lines += ["| 候选 | 命中 | 置信 | 已写建议 |", "| --- | ---: | --- | --- |"]
        for it in leads:
            lines.append(f"| {it['name']} | {it['hits']} | "
                         f"{'高' if it.get('high') else '低（仅列出）'} | "
                         f"{'是' if it['name'] in created else '否'} |")
        lines.append("")
        lines += [f"> 命中 ≥{HIGH_CONF_HITS} 次才写登记建议；低频线索仅在报告中列出。", ""]
    else:
        lines += ["（未发现明显的新实体提及）", ""]

    lines += ["## 4. 结论与下一步", "",
              f"- 本轮新增登记建议：**{len(created)}** 条（幂等，重复运行不会重复建）。",
              "- 人工动作：到治理/实体注册表复核 pending 建议，确认后才登记（v1 不自动挂载）。",
              "- 若 writeback_missing 集中在同一 reason，优先在任务卡模板补「必填回写步骤」（B3）。",
              ""]
    if errors:
        lines += ["## 5. 异常（本轮部分降级）", ""] + [f"- {e}" for e in errors] + [""]
    return "\n".join(lines)


def register_writeback_sweep(mcp) -> None:  # noqa: ANN001
    """MCP 工具：手动触发一次整理（只读预览 / 正式）。"""

    @mcp.tool
    def writeback_sweep_run(days: int = 0, dry_run: bool = False) -> dict[str, Any]:
        """扫描回写缺口并产出整理日报（B2）。days=0 用配置；dry_run=true 只预览不落库。"""
        try:
            if days and days > 0:
                _CFG_CACHE.update(days=int(days))
            return run_sweep(dry_run=bool(dry_run))
        except Exception as exc:  # noqa: BLE001
            log.exception("writeback_sweep_run failed")
            return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
