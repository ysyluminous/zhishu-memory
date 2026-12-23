"""标准开工流程（B3 / t-20261217-7d8109）。

用户痛点原话：「每次任务应固定『先查库→再查谷歌→再执行』」，不能靠 AI 自觉。
本模块把这套顺序**固化成可引用的流程定义**（flow_process + flow_node），并把同一份
内容落成 prompt_template 的「动作序列」块（key=flow.precheck-v1），供 compat 镜像 /
派单话术 / 任务卡 precheck_flow 引用。

边界：
- 只定义与播种，不接管执行；执行仍走各通道 AI 与 dispatcher。
- 幂等：重复 seed 不产生重复行（process upsert、node 先删后插、prompt_template 按内容比对）。
- 失败分支是一等公民：查库为空/不可达 → 转 web；web 不可达 → 如实降级上报，禁止编造。
"""
from __future__ import annotations

import json
import logging

import psycopg

from .config import MEM_DSN

log = logging.getLogger("dsh-zhishu-memory.flow_presets")

PRECHECK_FLOW_ID = "flow:precheck-v1"
PROMPT_KEY = "flow.precheck-v1"

# 开工前检查动作序列（节点即顺序；失败分支写在 gate/title 里，不另起流程）
PRECHECK_NODES = [
    ("读角色规则与契约", "agent", "mandatory",
     "role_preflight：身份声明→清场→重载规则→自检",
     "按 want_post/岗位取 rules_refs；缺契约先补 docs/org/collab-contract-v1.md"),
    ("gate 查记忆", "agent", "mandatory",
     "rules + context 事项路径",
     "未调 gate 不许动手；会话原文只在显式 conv_search 时读"),
    ("db_query 查库核实现状", "agent(db_tools)", "mandatory",
     "只读查询证据（表/行数/最近记录）",
     "失败分支：查库为空或不可达 → 如实记录，转 web 检索，禁止凭记忆编数据"),
    ("web/search 调研外部做法", "agent", "fallback",
     "可引用的外部依据（≤3 条，带链接）",
     "失败分支：web 不可达 → 在交付里写明『未联网，结论仅基于库内证据』"),
    ("对照 entity_registry 确认 entity_target", "agent", "mandatory",
     "结论将落到的 entity_key 清单",
     "key 必须已在注册表；不在则先建议登记（B2），不要自创新实体名"),
    ("claim 认领 + run_log claim(seq=1)", "agent", "mandatory",
     "run_log claim",
     "claim 冲突停手；已有执行痕迹先核对再决定是否 force"),
    ("执行 + progress 心跳", "agent", "heartbeat",
     "产物路径 + 心跳",
     "长任务按 heartbeat 间隔写 run_log progress，不做静默长跑"),
    ("回写四件套", "agent(writeback)", "mandatory",
     "remember(decision/rule, 带 anchor) + 产物落位 + run_log finish + 状态 done",
     "缺回写即未完成；B2 扫到 writeback_missing 会被通报"),
    ("独立验收", "reviewer", "accept",
     "accept_result 写回",
     "交独立验收，勿自验自结；不通过打回，不强行 done"),
]


def seed_precheck_flow(user_id: str = "owner") -> dict:
    """幂等播种：flow_process + 9 节点 + prompt_template 动作序列块。"""
    md = render_markdown(PRECHECK_FLOW_ID)
    with psycopg.connect(MEM_DSN, connect_timeout=8) as c:
        with c.cursor() as cur:
            cur.execute(
                """insert into mem.flow_process (id,user_id,title,description,status,owner_post)
                   values (%s,%s,%s,%s,'active','arbiter')
                   on conflict (id) do update set title=excluded.title,
                     description=excluded.description, updated_at=now()""",
                (PRECHECK_FLOW_ID, user_id, "开工前检查流（B3 固化）",
                 "先依据后动作：规则→gate→db_query→web→entity_target→claim→执行→回写→独立验收；"
                 "含失败分支（查库为空转 web、web 不可达降级标注）"))
            cur.execute("delete from mem.flow_node where flow_id=%s", (PRECHECK_FLOW_ID,))
            for seq, (title, executor, gate, artifact, note) in enumerate(PRECHECK_NODES, 1):
                cur.execute(
                    """insert into mem.flow_node
                         (flow_id,seq,title,executor,gate,artifact,status,source)
                       values (%s,%s,%s,%s,%s,%s,'active',%s)""",
                    (PRECHECK_FLOW_ID, seq, title, executor, gate, artifact,
                     f"preset:{PROMPT_KEY}|{note}"))
            # prompt_template 仅在有实质变化时升版本，避免无意义版本膨胀
            cur.execute("select template from mem.prompt_template where key=%s "
                        "order by version desc limit 1", (PROMPT_KEY,))
            row = cur.fetchone()
            if row is None:
                cur.execute(
                    """insert into mem.prompt_template
                         (key,version,source_type,title,description,template,output_schema,
                          model,temperature,enabled,output_target,batch_size,concurrency)
                       values (%s,1,'flow',%s,%s,%s,%s::jsonb,'',0,true,'',1,1)""",
                    (PROMPT_KEY, "开工前检查动作序列（B3）",
                     "固化『先查库→再查谷歌→再执行』的动作序列，可被任务卡 precheck_flow 引用",
                     md, json.dumps({"nodes": len(PRECHECK_NODES)}, ensure_ascii=False)))
            elif str(row[0]) != md:
                cur.execute(
                    """update mem.prompt_template
                       set template=%s, enabled=true, version=version+1, updated_at=now()
                       where key=%s and version=(select max(version) from mem.prompt_template where key=%s)""",
                    (md, PROMPT_KEY, PROMPT_KEY))
        c.commit()
    log.info("precheck flow seeded: %s (%d nodes)", PRECHECK_FLOW_ID, len(PRECHECK_NODES))
    return {"ok": True, "flow_id": PRECHECK_FLOW_ID, "nodes": len(PRECHECK_NODES),
            "prompt_key": PROMPT_KEY}


def _rows(sql: str, params: tuple = ()) -> list[tuple]:
    with psycopg.connect(MEM_DSN, connect_timeout=8) as c:
        with c.cursor() as cur:
            cur.execute(sql, params)
            return list(cur.fetchall())


def flow_exists(flow_id: str) -> bool:
    return bool(_rows("select 1 from mem.flow_process where id=%s limit 1", (flow_id,)))


def render_markdown(flow_id: str = PRECHECK_FLOW_ID) -> str:
    """把流程渲染成「动作序列」markdown；库里有节点就用库的，保证单一真源。"""
    nodes = _rows("select seq,title,executor,gate,artifact,source from mem.flow_node "
                  "where flow_id=%s order by seq", (flow_id,))
    if not nodes:
        nodes = [(i, t, e, g, a, "") for i, (t, e, g, a, _n) in enumerate(PRECHECK_NODES, 1)]
    lines = [f"## 开工前检查动作序列（{flow_id}，强制顺序）", "",
             "先依据后动作；每步失败分支必须如实留痕，禁止跳步或编造。", "",
             "| # | 动作 | 执行者 | 门禁 | 产物 |", "| ---: | --- | --- | --- | --- |"]
    for seq, title, executor, gate, artifact, _src in nodes:
        lines.append(f"| {seq} | {title} | {executor} | {gate} | {artifact} |")
    lines += ["", "### 失败分支",
              "- 查库为空/不可达：记录证据后转 web 检索，结论标注『仅外部依据』。",
              "- web 不可达：交付写明『未联网』，不得用记忆里的旧数据冒充调研。",
              "- entity_target 未登记：先写 entity_register_suggestion（B2），不要用自造实体名入库。",
              "- claim 冲突：停手核对既有执行痕迹；确需重派用 force 并留痕。", ""]
    return "\n".join(lines)


def block_text() -> str:
    """给 compat/派单话术用的短版动作序列（不含表格，便于嵌入手滑块）。"""
    return ("开工必按序：①读角色规则契约 ②gate 查规则与事项 ③db_query 核实库内现状 "
            "（为空/不可达→转 web）④web/search（不可达→标注未联网，禁编造）"
            "⑤对照 entity_registry 确认 entity_target ⑥claim+run_log ⑦执行+progress "
            "⑧回写四件套（remember 带 anchor+产物+run_log finish+done）⑨独立验收。"
            "跳步或漏回写视为未完成。")
