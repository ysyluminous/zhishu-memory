"""init.sql 增量补齐：把 migrations/ 里尚未收录的迁移，按生成器同样的顺序与格式
追加进 install/init.sql，并刷新头部生成时间与「收录迁移清单」注释。

背景
----
`tools/build_init_sql.py` 是 init.sql 的唯一生成器：它把 baseline + schema-* +
migrations/*.sql 全部内联重放，再追加公开预设种子。设计上是「全量重建」——
需要连库取种子（线上 CNPG 只在 k3s 节点内可达），所以在离线/受限环境里很难跑。

本脚本解决两个实际问题：
  1. init.sql 长期没重建 → migrations/ 新增的迁移（包括搜索倒排层）从未进包；
  2. 生成器强依赖线上库 → 无法在离线环境增量维护。

做法：不重新生成整份文件（那需要种子），而是
  - 按生成器同样的排序规则，算出「应有迁移序列」；
  - 找出 init.sql 中缺失的那些；
  - 用生成器同款的 _read() 规整逻辑（剥 begin/commit、剥 \restrict、剥
    set_config('search_path')）内联追加；
  - 追加位置在「预设种子」块之前 —— 种子块必须留在最后（它依赖前面的表已建好）；
  - 同步刷新头部注释里的迁移清单，便于下次肉眼核对。

用法：
    python tools/sync_init_sql.py            # 补齐 + 写回
    python tools/sync_init_sql.py --check    # 只报告缺哪些，不写
"""
from __future__ import annotations

import re
import sys
from datetime import datetime, timezone
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
MIGRATIONS_DIR = REPO / "migrations"
INIT = REPO / "install" / "init.sql"
SCHEMA_FILES = sorted(REPO.glob("schema-*.sql"))
SEED_MARKER = "-- ── 预设种子（公开层，build_init_sql.py 从库里导出）────────────────────"
BASE_MIG = "2026-11-29-baseline-all.sql"


def _read(p: Path) -> str:
    """与 tools/build_init_sql.py::_read 同款规整。"""
    body = p.read_text(encoding="utf-8-sig")
    lines = [
        ln for ln in body.splitlines()
        if not re.match(r"^\s*(begin|commit|rollback)\s*;", ln, re.I)
        and not ln.startswith("\\restrict") and not ln.startswith("\\unrestrict")
        and "set_config('search_path'" not in ln
    ]
    return "\n".join(lines).strip().rstrip(";").strip()


def desired_migrations() -> list[Path]:
    """与生成器一致：migrations/*.sql（去 -rollback、去 baseline）按文件名排序。"""
    return sorted(
        p for p in MIGRATIONS_DIR.glob("*.sql")
        if not p.name.endswith("-rollback.sql") and p.name != BASE_MIG
    )


def present_migrations(text: str) -> set[str]:
    """init.sql 里已收录的迁移文件名。"""
    found = set(re.findall(r"^-- ── migrations/([^\s─]+?\.sql)", text, re.M))
    # 合并行（多个迁移内联在同一条注释里）也要能识别
    for m in re.finditer(r"^-- ── migrations/(.+?) ──\s*$", text, re.M):
        for name in re.findall(r"(\d{4}-\d{2}-\d{2}-[\w\-]+\.sql)", m.group(1)):
            found.add(name)
    return found


def main() -> int:
    text = INIT.read_text(encoding="utf-8")
    have = present_migrations(text)
    want = desired_migrations()
    missing = [p for p in want if p.name not in have]

    if not missing:
        print(f"init.sql 已覆盖全部 {len(want)} 个迁移，无需补齐")
        return 0

    print(f"init.sql 已收录 {len(have & {p.name for p in want})}/{len(want)} 个迁移，缺失 {len(missing)}:")
    for p in missing:
        print(f"  - {p.name}")

    if "--check" in sys.argv:
        return 1

    # 组装缺失迁移的 SQL 块（顺序与生成器一致）
    blocks = []
    for p in missing:
        blocks.append(f"-- ── migrations/{p.name} ──\n{_read(p)};")

    # 插入点：种子块之前
    idx = text.find(SEED_MARKER)
    if idx < 0:
        print("ERROR: 在 init.sql 里找不到预设种子标记，无法确定插入点", file=sys.stderr)
        return 2
    insert_at = idx
    # 回退到种子块所在段的起始（去掉前面的空行）
    prefix = text[:insert_at].rstrip("\n")
    suffix = text[insert_at:]

    new_text = prefix + "\n\n" + "\n\n".join(blocks) + "\n\n\n" + suffix

    # 刷新头部生成时间
    stamp = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    new_text = re.sub(
        r"^-- 由 tools/build_init_sql\.py 生成于 .*$",
        f"-- 由 tools/build_init_sql.py 生成于 {stamp}（+ tools/sync_init_sql.py 增量补齐 {len(missing)} 个迁移）",
        new_text, count=1, flags=re.M,
    )

    # 在头部追加收录清单（便于下次肉眼核对）
    all_names = sorted(have | {p.name for p in missing})
    manifest = ["-- ── 收录迁移清单（tools/sync_init_sql.py 维护，共 %d 个）──" % len(all_names)]
    manifest += [f"--   {n}" for n in all_names]
    manifest_block = "\n".join(manifest)
    if "收录迁移清单" not in new_text:
        anchor = new_text.find("-- ── migrations/2026-11-29-baseline-all.sql")
        if anchor < 0:
            print("ERROR: 找不到 baseline 锚点", file=sys.stderr)
            return 2
        new_text = new_text[:anchor] + manifest_block + "\n" + new_text[anchor:]

    INIT.write_text(new_text, encoding="utf-8", newline="\n")
    print(f"\n已补齐 {len(missing)} 个迁移 → {INIT}（{len(new_text)} chars）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
