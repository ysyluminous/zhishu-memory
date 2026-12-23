# -*- coding: utf-8 -*-
"""B1 结构化数据操作层自测（t-20261217-8b7d5f）。

跑法（容器内，需 PYTHONPATH=/app 且 MEM_DSN 指向 zhishu-mem-pg）：
    python /tmp/db_tools_selftest.py

覆盖：正常只读、危险语句拦截矩阵、dry-run 预览、token 确认、落库+备份、
按 backup_id 回滚、重复回滚拒绝。测试表 mem.zz_b1_selftest 与相关审计行用后清理。
"""
import json

import psycopg

from app import db_tools as D


def J(x, cap=700):
    print(json.dumps(x, ensure_ascii=False, default=str)[:cap])


def main():
    print("== dbs:", D.dbs())

    with psycopg.connect(D.MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute("drop table if exists mem.zz_b1_selftest")
            cur.execute("create table mem.zz_b1_selftest(id int primary key, v text)")
            cur.execute("insert into mem.zz_b1_selftest values (1,'a'),(2,'b')")
        c.commit()

    print("== 1 正常只读");            J(D.query("mem", "select id,v from mem.zz_b1_selftest order by id"))
    print("== 2 DROP 拦截");           J(D.query("mem", "drop table mem.zz_b1_selftest"))
    print("== 3 无 WHERE UPDATE");     J(D.apply("mem", "update mem.zz_b1_selftest set v='x'"))
    print("== 4 多语句");              J(D.query("mem", "select 1; select 2"))
    print("== 5 SELECT INTO");        J(D.query("mem", "select * into t2 from mem.zz_b1_selftest"))
    print("== 6 恒真 WHERE");         J(D.apply("mem", "delete from mem.zz_b1_selftest where 1=1"))
    print("== 7 错列 dry-run");       J(D.apply("mem", "update mem.zz_b1_selftest set nope=1 where id=1"))
    print("== 8 未知库 key");         J(D.query("nope", "select 1"))

    r = D.apply("mem", "delete from mem.zz_b1_selftest where id=1")
    print("== 9 DELETE dry-run");      J(r)
    tok = r.get("preview_token", "")

    print("== 10 token 不匹配");      J(D.apply("mem", "delete from mem.zz_b1_selftest where id=1",
                                              confirm=True, token="deadbeef"))
    print("== 11 apply 删除");        r2 = D.apply("mem", "delete from mem.zz_b1_selftest where id=1",
                                                  confirm=True, token=tok); J(r2)
    bid = r2.get("backup_id")
    print("== 12 删除后行数");        J(D.query("mem", "select count(*) c from mem.zz_b1_selftest"))
    print("== 13 回滚");              J(D.rollback(bid))
    print("== 14 回滚后数据");        J(D.query("mem", "select id,v from mem.zz_b1_selftest order by id"))
    print("== 15 重复回滚拒绝");      J(D.rollback(bid))

    # 清理（测试表 + 本测试产生的备份/审计）
    with psycopg.connect(D.MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute("delete from mem.db_change_backup where stmt ilike '%zz_b1_selftest%'")
            cur.execute("delete from mem.task_event where note ilike '%zz_b1_selftest%'")
            cur.execute("drop table if exists mem.zz_b1_selftest")
        c.commit()
    with psycopg.connect(D.MEM_DSN) as c:
        with c.cursor() as cur:
            cur.execute("select count(*) from mem.db_change_backup where stmt ilike '%zz_b1_selftest%'")
            left = cur.fetchone()[0]
        c.commit()
    print("cleaned; backup rows left:", left)


if __name__ == "__main__":
    main()
