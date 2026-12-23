"""local_sync 上行质量清洗单测（2026-12-23）。"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
spec = importlib.util.spec_from_file_location("local_sync", ROOT / "tools" / "local_sync.py")
ls = importlib.util.module_from_spec(spec)
assert spec and spec.loader
spec.loader.exec_module(ls)


def test_workbuddy_extracts_user_query_from_system_reminder():
    raw = ("<system-reminder data-role=\"user-context\">\n<user_info>OS Version: win32</user_info>\n"
           + ("x" * 12000) + "\n</system-reminder>\n\n<user_query>帮我查伤寒论</user_query>")
    cleaned, reason = ls.clean_message_text("workbuddy", "user", raw)
    assert reason == ""
    assert cleaned == "帮我查伤寒论"


def test_workbuddy_drops_context_only_and_summaries():
    assert ls.clean_message_text("workbuddy", "user", "<system-reminder>noise</system-reminder>")[0] == ""
    assert ls.clean_message_text("workbuddy", "user", "<cb_summary>x</cb_summary>")[0] == ""
    assert ls.clean_message_text("workbuddy", "user", "<conversation_history_summary>x</conversation_history_summary>")[0] == ""


def test_opencode_drops_injected_prompts_and_bot_system_prompts():
    cases = [
        "You are MausBot, a personal bot in OpenMausBot. You are also this person's MausBot.",
        "You are the CAPTURE step of a memory system for an assistant named MausBot.",
        "Context from OpenMausBot updated since this conversation started; it replaces any earlier copy:",
        "<background-result kind=\"shell\" id=\"1\">out</background-result>",
    ]
    for raw in cases:
        cleaned, reason = ls.clean_message_text("opencode", "user", raw)
        assert cleaned == "", raw[:40]
        assert reason


def test_opencode_keeps_real_user_text():
    raw = "【任务卡派发 · 10min】先把 pending 卡派给可用模型"
    cleaned, reason = ls.clean_message_text("opencode", "user", raw)
    assert reason == "" and cleaned == raw


def test_catpaw_strips_expert_boilerplate_keeps_task_prompt():
    raw = ("<expert_instructions>\n## Experts\n...\n</expert_instructions>\n\n"
           "<sandbox_context mode=\"full-access\" runtime=\"win32/x64\" />\n\n"
           "<memory_context>\n# 全局记忆\n</memory_context>\n\n"
           "<automation_memory_instruction>\n写 memory\n</automation_memory_instruction>\n\n"
           "【角色前提】你是「夜间 mem 摘要值守」的监督者。\n请检查积压项。")
    cleaned, reason = ls.clean_message_text("catpaw", "user", raw)
    assert reason == ""
    assert cleaned.startswith("【角色前提】你是「夜间 mem 摘要值守」的监督者。")
    assert "<expert_instructions>" not in cleaned
    assert "<memory_context>" not in cleaned


def test_catpaw_drops_continuation_summary():
    raw = "This session is being continued from a previous conversation that ran out of context. Summary..."
    cleaned, reason = ls.clean_message_text("catpaw", "user", raw)
    assert cleaned == "" and reason
