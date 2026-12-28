"""上下文归一 P0 迁移脚本静态自检（不连库，离线）。"""
from __future__ import annotations

import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parent.parent
MIG = ROOT / "migrations"
SQL = (MIG / "2026-12-26-ctx-item-snapshot.sql").read_text(encoding="utf-8")
ROLLBACK = (MIG / "2026-12-26-ctx-item-snapshot-rollback.sql").read_text(encoding="utf-8")


def test_migration_tables_and_idempotence():
    low = SQL.lower()
    assert "create table if not exists mem.ctx_item" in low
    assert "create table if not exists mem.ctx_snapshot" in low
    assert "begin;" in low and "commit;" in low
    for col in (
        "scope_kind", "scope_id", "ctx_type", "title", "body", "ref_path", "tokens_est",
        "stability", "ctx_source", "source_refs", "tags", "content_hash", "version",
        "supersedes_id", "quality", "importance", "use_count", "hit_count", "last_used_at",
        "status", "reviewed_by", "reviewed_at", "review_note", "expires_at", "meta",
    ):
        assert re.search(rf"\b{col}\b", SQL), col
    for col in (
        "surface", "session_id", "goal_id", "task_id", "post_id", "crew_id", "room_id",
        "ai_id", "model_id", "model_pk", "vendor", "checkpoint_seq", "covers_from_seq",
        "covers_to_seq", "summary", "summary_text", "summary_source", "prompt_prefix_hash",
        "categories", "tokens", "budget_tokens", "window_tokens", "usage_pct", "cache_hit_pct",
        "trigger",
    ):
        assert re.search(rf"\b{col}\b", SQL), col
    # 幂等索引/约束与去重
    for idx in ("ux_ctx_item_active_dedupe", "idx_ctx_item_scope", "idx_ctx_item_tags",
                "idx_ctx_snapshot_session", "idx_ctx_snapshot_goal", "idx_ctx_snapshot_task",
                "idx_ctx_snapshot_post", "idx_ctx_snapshot_crew"):
        assert "create index if not exists" in low or "create unique index if not exists" in low
        assert idx in low
    for ck in ("ctx_item_scope_ck", "ctx_item_stability_ck", "ctx_item_status_ck",
               "ctx_item_quality_ck", "ctx_item_importance_ck", "ctx_snapshot_surface_ck",
               "ctx_snapshot_source_ck", "ctx_snapshot_trigger_ck", "ctx_snapshot_pct_ck"):
        assert ck in SQL
    # additive：不触碰存量表
    for bad in ("alter table mem.post", "alter table mem.ai_roster", "drop table", "delete from"):
        assert bad not in low


def test_rollback_drops_only_new_tables():
    low = ROLLBACK.lower()
    assert "drop table if exists mem.ctx_snapshot" in low
    assert "drop table if exists mem.ctx_item" in low
    assert "mem.post" not in low and "mem.ai_" not in low
    assert "begin;" in low and "commit;" in low
    assert "_bak_ctx_item_20261226" in ROLLBACK and "_bak_ctx_snapshot_20261226" in ROLLBACK


def test_migration_file_naming_and_readme_registered():
    assert (MIG / "2026-12-26-ctx-item-snapshot.sql").exists()
    assert (MIG / "2026-12-26-ctx-item-snapshot-rollback.sql").exists()
    readme = (MIG / "README.md").read_text(encoding="utf-8")
    assert "2026-12-26-ctx-item-snapshot.sql" in readme
    assert "t-20261226-6e651c" in readme
