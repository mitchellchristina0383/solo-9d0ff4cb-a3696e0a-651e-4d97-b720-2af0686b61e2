#!/usr/bin/env python3
"""复制旧稿版本 -> 新对象键 的端到端实测(仅标准库)。

覆盖:
  D. 复制后清理:源版本被清理/源对象整体移除,副本仍可按原版号下载
  E. 清理后复制:已回收版本拒绝整次复制,目标键未写入
  F. 目标键冲突 / 非法键 / 空选择 / 多选含已回收版本(整次原子拒绝)

用法: python3 scripts/test_copy_flow.py [base_url]   默认 http://127.0.0.1:8000
"""
import re
import sys
import urllib.error
import urllib.parse
import urllib.request

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:8000"
FAILURES = []


def req(path, method="GET", data=None):
    body = None
    if data is not None:
        body = urllib.parse.urlencode(data, doseq=True).encode()
    r = urllib.request.Request(BASE + path, data=body, method=method)
    try:
        with urllib.request.urlopen(r) as resp:
            return resp.status, resp.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()


def check(name, cond, detail=""):
    print(("PASS " if cond else "FAIL ") + name + (" | " + detail if detail else ""))
    if not cond:
        FAILURES.append(name)


def reset():
    st, _ = req("/admin/reset", "POST", {})
    assert st == 200, f"reset failed: {st}"


def objects():
    """返回 {name: oid}"""
    st, html = req("/")
    assert st == 200
    return {n: int(oid) for oid, n in
            re.findall(r'href="/object/(\d+)">(\S+)</a>', html)}


def object_page(oid):
    st, html = req(f"/object/{oid}")
    assert st == 200, f"object page failed: {st}"
    return html


def copy_candidates(html):
    """对象页复制表单里的 (vid, version_num, size)。"""
    return [(int(v), int(n), int(s)) for v, n, s in re.findall(
        r'name="version_ids" value="(\d+)">\s*v(\d+)[^\n]*?([\d]+) B\)</label>',
        html)]


def copy(oid, vids, key):
    data = [("version_ids", str(v)) for v in vids]
    data.append(("new_key", key))
    return req(f"/object/{oid}/copy", "POST", data)


def copy_errors(html):
    return re.findall(r'class="copy-error">([^<]+)<', html)


def version_rows(html):
    """对象页版本表: [(version_num, tag, size)]"""
    rows = re.findall(
        r'<td>v(\d+)</td>\s*<td>(?:<span class="tag [^"]+">)?([^<]*)'
        r'(?:</span>)?</td>\s*<td>([^<]*)</td>', html)
    return [(int(n), t.strip(), s.strip()) for n, t, s in rows]


def version_ids(html):
    return {int(n): int(v) for v, n in
            re.findall(r'href="/download/(\d+)">下载 v(\d+)', html)}


def cleanup_preview_items():
    st, html = req("/cleanup/preview")
    assert st == 200
    return [(int(v), n, int(nv), int(s)) for v, n, nv, _, s in re.findall(
        r'value="(\d+)"[^>]*>\s*(\S+) v(\d+) \(([\d-]+), (\d+) B\)', html)]


def cleanup_execute(ids):
    st, html = req("/cleanup/execute", "POST", [("version_ids", str(i)) for i in ids])
    assert st == 200
    reclaimed = int(re.search(r'id="reclaimed-bytes">(\d+)<', html).group(1))
    deleted = [int(x) for x in re.findall(r'<li class="deleted" data-vid="(\d+)"', html)]
    return deleted, reclaimed


def download(vid):
    return req(f"/download/{vid}")


print("=" * 60)
print("测试 D:先复制、后清理(副本不随源清理失效)")
print("=" * 60)
reset()
objs = objects()
q1_oid = objs["reports/q1.txt"]
page = object_page(q1_oid)
cands = copy_candidates(page)
check("D1 对象页列出可下载正文版本供勾选", len(cands) == 3,
      f"候选={[(n, s) for _, n, s in cands]}")
q1_vids = version_ids(page)
q1_v2 = q1_vids[2]
src_v2_text = "Q1 财报修订版"

st, out = copy(q1_oid, [q1_v2], "reviews/q1-copy.txt")
check("D2 复制成功并返回结果页", st == 200 and "复制成功" in out, f"status={st}")
check("D3 副本沿用原版号", re.search(r'class="copied" data-src-vid="%d" data-version="2"' % q1_v2, out) is not None)
check("D4 副本创建日期为复制当天",
      re.search(r'<td>(\d{4}-\d{2}-\d{2})</td>', out).group(1) == __import__("datetime").date.today().isoformat())
copy_dl = re.search(r'class="copied" data-src-vid="%d".*?href="/download/(\d+)">下载 v2</a>'
                    % q1_v2, out, re.S)
check("D4b 结果页可直接按版下载副本", copy_dl is not None)
if copy_dl:
    st, body = download(int(copy_dl.group(1)))
    check("D4c 结果页下载链接返回副本正文", st == 200 and src_v2_text in body)

new_id = objects()["reviews/q1-copy.txt"]
new_page = object_page(new_id)
new_vids = version_ids(new_page)
check("D5 新对象下按原版号存在 v2", 2 in new_vids,
      f"版本={version_rows(new_page)}")
st, body = download(new_vids[2])
check("D6 复制时正文与源版本一致", st == 200 and src_v2_text in body, f"status={st}")

# 清理源对象的 v1/v2(过期非当前版)
items = cleanup_preview_items()
src_ids = [v for v, n, nv, _ in items if n == "reports/q1.txt" and nv in (1, 2)]
check("D7 副本(当天创建)不在清理清单", all(n != "reviews/q1-copy.txt" for _, n, _, _ in items))
deleted, reclaimed = cleanup_execute(src_ids)
check("D8 源 v1/v2 被清理", sorted(deleted) == sorted(src_ids), f"deleted={deleted}")
st, body = download(new_vids[2])
check("D9 源版本清理后副本仍可下载原正文", st == 200 and src_v2_text in body,
      f"status={st}")

# 清理回收字节只计实际释放的正文;副本当天创建,不在清单且不影响回收口径
items_after = cleanup_preview_items()
check("D9b 清理后再预览不含刚清理的源版本",
      all(v not in [i[0] for i in items_after] for v in src_ids),
      f"preview={[(n, nv) for _, n, nv, _ in items_after]}")
check("D9c 回收字节按实际释放的源正文计(72+66=138)",
      reclaimed == sum(s for v, _, _, s in items if v in src_ids),
      f"reclaimed={reclaimed}")

# 另外复制一个带删除标记的对象的历史正文,清理后会整体移除源对象
# (验证源对象移除不影响其副本)
todo_oid = objs["notes/todo.txt"]
todo_page = object_page(todo_oid)
todo_cands = copy_candidates(todo_page)
check("D10 带删除标记对象仅列出历史正文", len(todo_cands) == 2,
      f"候选={[n for _, n, _ in todo_cands]}")
st, out = copy(todo_oid, [v for v, _, _ in todo_cands], "reviews/todo-copy.txt")
check("D11 复制删除标记对象的历史正文成功", st == 200 and "复制成功" in out,
      f"status={st}")
todo_new = objects()["reviews/todo-copy.txt"]
todo_new_page = object_page(todo_new)
todo_vids = version_ids(todo_new_page)
check("D12 副本保留 v1/v2 两个版号", set(todo_vids) == {1, 2}, f"{sorted(todo_vids)}")

items = cleanup_preview_items()
todo_ids = [v for v, n, _, _ in items if n == "notes/todo.txt"]
deleted, _ = cleanup_execute(todo_ids)
check("D13 源对象历史正文清空后整体移除", "notes/todo.txt" not in objects())
st, body = download(todo_vids[2])
check("D14 源对象移除后副本仍可下载", st == 200 and "TODO v2" in body,
      f"status={st}")

print()
print("=" * 60)
print("测试 E:先清理、后复制(已回收版本拒绝整次复制)")
print("=" * 60)
reset()
objs = objects()
q1_oid = objs["reports/q1.txt"]
page = object_page(q1_oid)
q1_vids = version_ids(page)
cands = copy_candidates(page)
check("E1 清理前可勾选 3 个正文版本", len(cands) == 3)
items = cleanup_preview_items()
src_ids = [v for v, n, _, _ in items if n == "reports/q1.txt"]
deleted, reclaimed = cleanup_execute(src_ids)
check("E2 过期源版本被清理", set(deleted) == set(src_ids), f"deleted={deleted}")
page = object_page(q1_oid)
cands_after = copy_candidates(page)
check("E3 已回收版本不再作为可勾选候选", {n for _, n, _ in cands_after} == {3},
      f"候选={[n for _, n, _ in cands_after]}")

# 直接提交已被回收的 vid(模拟页面旧表单/并发)
st, out = copy(q1_oid, [q1_vids[1]], "reviews/late-copy.txt")
errs = copy_errors(out)
check("E4 提交已回收版本被拒绝(409)", st == 409, f"status={st}")
check("E5 拒绝理由说明正文已被清理回收",
      any("已被清理回收" in e for e in errs), f"{errs}")
check("E6 被拒绝时目标键未写入", "reviews/late-copy.txt" not in objects())

# 多选:一个有效 + 一个已回收 -> 整次拒绝,有效版本也不复制
st, out = copy(q1_oid, [q1_vids[2], q1_vids[1]], "reviews/mixed-copy.txt")
errs = copy_errors(out)
check("E7 多选中含已回收版本时整次拒绝(409)", st == 409, f"status={st}")
check("E8 拒绝理由指出被回收的版本",
      any("已被清理回收" in e for e in errs), f"{errs}")
check("E9 整次原子拒绝:有效版本也未写入新键",
      "reviews/mixed-copy.txt" not in objects())

# 源对象被整体移除后再复制 -> 404
todo_oid = objs["notes/todo.txt"]
items = cleanup_preview_items()
todo_ids = [v for v, n, _, _ in items if n == "notes/todo.txt"]
cleanup_execute(todo_ids)
check("E10 删除标记对象清理后整体移除", "notes/todo.txt" not in objects())
st, _ = copy(todo_oid, [], "reviews/gone.txt")
check("E11 对已移除源对象复制返回 404", st == 404, f"status={st}")

print()
print("=" * 60)
print("测试 F:目标键冲突与非法输入")
print("=" * 60)
reset()
objs = objects()
q1_oid = objs["reports/q1.txt"]
page = object_page(q1_oid)
q1_vids = version_ids(page)
before = objects()

before_rows = version_rows(object_page(objs["reports/q1.txt"]))
st, out = copy(q1_oid, [q1_vids[1]], "reports/q1.txt")
errs = copy_errors(out)
check("F1 目标键已存在时拒绝(409)", st == 409, f"status={st}")
check("F2 拒绝理由说明目标键已存在",
      any("已存在" in e for e in errs), f"{errs}")
check("F3 冲突时不改动已有对象的版本",
      version_rows(object_page(objs["reports/q1.txt"])) == before_rows,
      f"{version_rows(object_page(objs['reports/q1.txt']))}")
check("F4 冲突时未新建任何对象", objects() == before)

st, out = copy(q1_oid, [q1_vids[2]], "reviews/dup.txt")
check("F5 先成功复制到新键", st == 200 and "复制成功" in out)
st, out = copy(q1_oid, [q1_vids[2]], "reviews/dup.txt")
check("F6 再次复制到同名键被拒绝(409)", st == 409, f"status={st}")

st, out = copy(q1_oid, [q1_vids[2]], "/abs/key.txt")
check("F7 以 / 开头的键被拒绝(400)", st == 400, f"status={st}")
st, out = copy(q1_oid, [q1_vids[2]], "a//b.txt")
check("F8 含空路径段的键被拒绝(400)", st == 400, f"status={st}")
st, out = copy(q1_oid, [q1_vids[2]], "  ")
errs = copy_errors(out)
check("F9 空白键被拒绝(400)", st == 400 and any("不能为空" in e for e in errs),
      f"status={st} errs={errs}")
st, out = copy(q1_oid, [], "reviews/none.txt")
check("F10 未勾选版本被拒绝(400)", st == 400 and "reviews/none.txt" not in objects(),
      f"status={st}")
st, out = copy(q1_oid, [999999], "reviews/ghost.txt")
check("F11 不存在/不属于该对象的版本被拒绝", st == 400 and "reviews/ghost.txt" not in objects(),
      f"status={st}")

print()
if FAILURES:
    print(f"结果:{len(FAILURES)} 项失败 -> {FAILURES}")
    sys.exit(1)
print("结果:全部通过")
