#!/usr/bin/env python3
"""复制功能的进程内原子性/并发实测(Flask test client + 真实 SQLite 文件)。

补充 test_copy_flow.py 的黑盒 HTTP 测试。G/H 在路由的写锁事务
(`BEGIN IMMEDIATE`) 真正开始前注入竞态,验证复制逻辑在事务内二次校验:
  G. 提交瞬间所选版本被清理回收 -> 整次回滚,不产生目标键
  H. 提交瞬间目标键被其他请求抢先创建 -> 整次回滚,返回 409
  I. 清理与复制在同一数据库上交错执行,回收字节只计实际释放的正文

用法: python3 scripts/test_copy_atomic.py
"""
import importlib
import os
import re
import sqlite3
import sys
import tempfile

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

FAILURES = []


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + detail if detail else ""))
    if not cond:
        FAILURES.append(name)


def fresh_app():
    """用独立临时库加载一份 app 模块。"""
    tmp = tempfile.mkdtemp(prefix="copy-atomic-")
    os.environ["DB_PATH"] = os.path.join(tmp, "archive.db")
    if "app" in sys.modules:
        del sys.modules["app"]
    app = importlib.import_module("app")
    app.init_db()
    app.app.testing = True
    return app


def page(app, path="/"):
    with app.app.test_client() as c:
        return c.get(path).get_data(as_text=True)


def reset(app):
    with app.app.test_client() as c:
        c.post("/admin/reset")


def oid_of(app, name):
    m = re.search(r'href="/object/(\d+)">' + re.escape(name) + "<",
                  page(app, "/"))
    return int(m.group(1))


def vid_of(app, oid, num):
    html = page(app, f"/object/{oid}")
    m = re.search(r'href="/download/(\d+)">下载 v%d</a>' % num, html)
    return int(m.group(1))


def cleanup_manifest(app):
    html = page(app, "/cleanup/preview")
    return [int(v) for v in re.findall(r'value="(\d+)"', html)]


def new_object_exists(app, key):
    return re.search(r'href="/object/(\d+)">' + re.escape(key) + "<",
                     page(app, "/")) is not None


class RaceDB:
    """包住 sqlite3 连接:首次执行 BEGIN IMMEDIATE 前先跑竞态回调。

    这样竞态发生在路由已完成内存校验、但写锁事务尚未开始时,
    专门验证事务内的二次校验。
    """

    def __init__(self, conn, on_begin):
        self._conn = conn
        self._on_begin = on_begin
        self._fired = False

    def execute(self, sql, *args):
        if not self._fired and sql.strip().upper().startswith("BEGIN IMMEDIATE"):
            self._fired = True
            self._on_begin()
        return self._conn.execute(sql, *args)

    def commit(self):
        return self._conn.commit()

    def rollback(self):
        return self._conn.rollback()

    def close(self):
        return self._conn.close()


def post_with_race(app, path, data, on_begin):
    """在请求使用的连接上挂竞态回调后发出 POST。"""
    real_get_db = app.get_db

    def racing_get_db():
        from flask import g
        if "db" not in g:
            conn = sqlite3.connect(app.DB_PATH)
            conn.row_factory = sqlite3.Row
            conn.isolation_level = None  # 手动事务,便于 BEGIN IMMEDIATE
            conn.execute("PRAGMA foreign_keys = ON")
            g.db = RaceDB(conn, on_begin)
        return g.db

    app.get_db = racing_get_db
    # 视图函数闭包引用的是模块全局 get_db,替换模块属性
    app_module = sys.modules["app"]
    app_module.get_db = racing_get_db
    try:
        with app.app.test_client() as c:
            return c.post(path, data=data)
    finally:
        app.get_db = real_get_db
        app_module.get_db = real_get_db


print("=" * 60)
print("测试 G:写锁事务开始前,所选版本被清理回收")
print("=" * 60)
app = fresh_app()
reset(app)
q1 = oid_of(app, "reports/q1.txt")
v2 = vid_of(app, q1, 2)
race_conn = sqlite3.connect(app.DB_PATH)

def recycle_source():
    race_conn.execute("UPDATE versions SET content=NULL WHERE id=?", (v2,))
    race_conn.commit()

resp = post_with_race(app, f"/object/{q1}/copy",
                      {"version_ids": [str(v2)], "new_key": "reviews/race.txt"},
                      recycle_source)
check("G1 版本在提交瞬间已被回收 -> 拒绝(409)", resp.status_code == 409,
      f"status={resp.status_code}")
body = resp.get_data(as_text=True)
check("G2 拒绝理由说明已被清理回收", "已被清理回收" in body,
      (re.findall(r'class="copy-error">([^<]+)<', body) or [""])[0])
check("G3 整次回滚:目标键未创建", not new_object_exists(app, "reviews/race.txt"))
race_conn.close()

print()
print("=" * 60)
print("测试 H:写锁事务开始前,目标键被抢先创建")
print("=" * 60)
app = fresh_app()
reset(app)
q1 = oid_of(app, "reports/q1.txt")
v2 = vid_of(app, q1, 2)
race_conn = sqlite3.connect(app.DB_PATH)

def precreate_key():
    race_conn.execute("INSERT INTO objects(name) VALUES ('reviews/race-key.txt')")
    race_conn.commit()

resp = post_with_race(app, f"/object/{q1}/copy",
                      {"version_ids": [str(v2)], "new_key": "reviews/race-key.txt"},
                      precreate_key)
check("H1 目标键在提交瞬间已被抢先创建 -> 拒绝(409)", resp.status_code == 409,
      f"status={resp.status_code}")
body = resp.get_data(as_text=True)
check("H2 拒绝理由说明目标键已存在", "已存在" in body)
race_oid = oid_of(app, "reviews/race-key.txt")
check("H3 未向抢先创建的对象追加任何版本",
      len(re.findall(r"<tr>", page(app, f"/object/{race_oid}"))) == 1,
      f"{page(app, f'/object/{race_oid}').count('<tr>')} 行")
race_conn.close()

print()
print("=" * 60)
print("测试 I:复制与清理交错,回收字节口径")
print("=" * 60)
app = fresh_app()
reset(app)
q1 = oid_of(app, "reports/q1.txt")
v1 = vid_of(app, q1, 1)
v2 = vid_of(app, q1, 2)
with app.app.test_client() as c:
    r = c.post(f"/object/{q1}/copy",
               data={"version_ids": [str(v1), str(v2)], "new_key": "reviews/copy-i.txt"})
check("I1 先复制 v1+v2 成功", r.status_code == 200)
nid = oid_of(app, "reviews/copy-i.txt")
copy_vids = [int(x) for x in
             re.findall(r'href="/download/(\d+)">下载 v',
                        page(app, f"/object/{nid}"))]
check("I2 副本两个版号可下载", len(copy_vids) == 2, f"{copy_vids}")
manifest = cleanup_manifest(app)
manifest_sizes = [int(s) for s in
                  re.findall(r'([\d]+) B\)</label>', page(app, "/cleanup/preview"))]
with app.app.test_client() as c:
    r = c.post("/cleanup/execute",
               data={"version_ids": [str(v) for v in manifest]})
body = r.get_data(as_text=True)
reclaimed = int(re.search(r'id="reclaimed-bytes">(\d+)<', body).group(1))
check("I3 清单中的过期源版本全部删除", all(
    f'<li class="deleted" data-vid="{v}"' in body for v in manifest),
    f"manifest={manifest}")
check("I4 回收字节等于实际释放正文(337)", reclaimed == 337,
      f"reclaimed={reclaimed} 清单合计={sum(manifest_sizes)}")
for vid in copy_vids:
    with app.app.test_client() as c:
        rr = c.get(f"/download/{vid}")
    check(f"I5 源清理后副本 v 下载 200", rr.status_code == 200,
          f"status={rr.status_code}")

print()
if FAILURES:
    print(f"结果:{len(FAILURES)} 项失败 -> {FAILURES}")
    sys.exit(1)
print("结果:全部通过")
