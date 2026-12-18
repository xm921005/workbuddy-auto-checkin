# -*- coding: utf-8 -*-
"""查询所有签到账号的积分余额，输出一张表。

为什么走 GitHub Actions：全部账号的 token 都存在云端 Secrets / Actions 缓存里，
本地只有当前登录号，直连只能查到一个。本脚本生成一份临时工作流在云端逐个查询，
把结果拉回本地跟 accounts.json 的备注合并成表格，跑完自动删除临时工作流。

用法: python 查询积分.py
"""
import base64
import datetime
import io
import json
import os
import re
import sys
import time
import unicodedata
import zipfile

import requests

REPO = "xm921005/workbuddy-auto-checkin"
BASE_DIR = os.path.dirname(os.path.abspath(__file__))
API = "https://api.github.com"
WF_NAME = "wb-point-query"
WF_PATH = f".github/workflows/{WF_NAME}.yml"

with open(os.path.join(BASE_DIR, "token不能上传仓库，不要删除文件.txt"), encoding="utf-8") as f:
    PAT = f.read().split("\n")[13].strip()  # 行14 = xm921005
H = {"Authorization": f"Bearer {PAT}", "Accept": "application/vnd.github+json"}

# 云端执行体：只打印 QRY 行，不打印手机号（仓库是 public，日志对外可见）
CLOUD = r'''
import os, time, requests
from workbuddy_checkin import get_access_token, API_BASE, X_DOMAIN, UA

def query(tok, uid):
    h = {'Accept':'application/json','Authorization':'Bearer '+tok,
         'Content-Type':'application/json','X-User-Id':uid,
         'X-Domain':X_DOMAIN,'User-Agent':UA,'Accept-Language':'zh'}
    body = {'PageNumber':1,'PageSize':100,'ProductCode':'p_tcaca',
            'Status':[0,3],'OnlyValidPeriod':True}
    last = None
    for _ in range(3):
        try:
            last = requests.post(API_BASE+'/billing/meter/get-user-resource',
                                 headers=h, json=body, timeout=25)
            if last.status_code == 200:
                break
        except Exception:
            time.sleep(2)
    if last is None or last.status_code != 200:
        return None
    j = last.json()
    if j.get('code') != 0:
        return None
    accts = ((j.get('data',{}).get('Response',{}).get('Data',{}) or {}).get('Accounts',[]) or [])
    total = 0.0
    for a in accts:
        try:
            total += float(a.get('CycleCapacityRemainPrecise') or a.get('CycleCapacityRemain') or 0)
        except Exception:
            pass
    return total

n = 1
while (os.environ.get('WB_ACCESS_TOKEN_'+str(n+1)) or
       os.environ.get('WB_REFRESH_TOKEN_'+str(n+1))):
    n += 1

for i in range(1, n+1):
    prefix = '' if i == 1 else '_'+str(i)
    tok, uid, src = get_access_token(prefix)
    if not tok:
        print('QRY account=%d uid=? remain=FAIL' % i)
        continue
    remain = query(tok, uid)
    print('QRY account=%d uid=%s remain=%s' % (
        i, (uid or '?')[:8], ('%.2f' % remain) if remain is not None else 'FAIL'))
'''


def build_wf():
    src = open(os.path.join(BASE_DIR, ".github/workflows/checkin.yml"), encoding="utf-8").read()
    src = src.replace("name: WorkBuddy Daily Check-in", f"name: {WF_NAME}", 1)
    body = "\n".join("          " + ln for ln in CLOUD.strip("\n").split("\n"))
    run_block = "        run: |\n          python3 - <<'PYEOF'\n" + body + "\n          PYEOF"
    if "        run: python workbuddy_checkin.py" not in src:
        raise SystemExit("模板中未找到 run 步骤，需手动调整")
    return src.replace("        run: python workbuddy_checkin.py", run_block, 1)


def api(path, method="get", **kw):
    return getattr(requests, method.lower())(API + path, headers=H, timeout=60, **kw)


def get_sha():
    r = api(f"/repos/{REPO}/contents/{WF_PATH}")
    return r.json().get("sha") if r.status_code == 200 else None


def put_file(content):
    payload = {"message": "temp: point query",
               "content": base64.b64encode(content.encode()).decode()}
    sha = get_sha()
    if sha:
        payload["sha"] = sha
    r = api(f"/repos/{REPO}/contents/{WF_PATH}", "PUT", json=payload)
    print("上传临时工作流:", r.status_code)
    return r.status_code in (200, 201)


def latest_run_id():
    r = api(f"/repos/{REPO}/actions/workflows/{WF_NAME}.yml/runs?per_page=1")
    if r.status_code == 200 and r.json().get("workflow_runs"):
        return r.json()["workflow_runs"][0]["id"]
    return None


def dispatch():
    last = None
    for _ in range(12):
        r = api(f"/repos/{REPO}/actions/workflows/{WF_NAME}.yml/dispatches", "POST",
                json={"ref": "main"})
        if r.status_code == 204:
            return True
        last = r
        time.sleep(5)
    print("!! 触发运行失败: HTTP %s %s" % (last.status_code if last else "?",
          last.text[:200] if last else ""))
    return False


def wait_run(before_id):
    last_seen = None
    for _ in range(90):
        r = api(f"/repos/{REPO}/actions/workflows/{WF_NAME}.yml/runs?per_page=1")
        if r.status_code == 200 and r.json().get("workflow_runs"):
            run = r.json()["workflow_runs"][0]
            last_seen = run
            if run["id"] != before_id and run["status"] == "completed":
                return run
        time.sleep(6)
    if last_seen:
        print("!! 最后观察到的 run: id=%s status=%s conclusion=%s (id=%s)" % (
            last_seen["id"], last_seen["status"], last_seen.get("conclusion"),
            before_id))
        print("   日志页: https://github.com/%s/actions/runs/%s" % (REPO, last_seen["id"]))
    return None


def read_log(run_id):
    r = api(f"/repos/{REPO}/actions/runs/{run_id}/logs")
    if r.status_code != 200:
        print("读取日志失败: HTTP", r.status_code)
        return []
    out = []
    z = zipfile.ZipFile(io.BytesIO(r.content))
    for n in z.namelist():
        txt = z.read(n).decode("utf-8", "ignore")
        for line in txt.splitlines():
            if "QRY account=" in line:
                out.append(line.strip())
    return out


def delete():
    sha = get_sha()
    if sha:
        r = api(f"/repos/{REPO}/contents/{WF_PATH}", "DELETE",
                json={"message": "cleanup point query", "sha": sha})
        print("清理临时工作流:", r.status_code)


def _w(s):
    return sum(2 if unicodedata.east_asian_width(c) in ("W", "F") else 1 for c in str(s))


def pad(s, width):
    s = str(s)
    return s + " " * max(0, width - _w(s))


def main():
    accounts = json.load(open(os.path.join(BASE_DIR, "_research/accounts.json"), encoding="utf-8"))["accounts"]

    if not put_file(build_wf()):
        sys.exit(1)
    time.sleep(6)
    before = latest_run_id()
    lines = []
    try:
        if not dispatch():
            print("!! 触发运行失败")
            sys.exit(1)
        print("已触发云端查询，等待结果…")
        run = wait_run(before)
        if not run:
            print("!! 等待运行超时")
            sys.exit(1)
        lines = read_log(run["id"])
    finally:
        delete()

    results = {}
    for ln in lines:
        m = re.search(r"QRY account=(\d+).*?remain=(\S+)", ln)
        if m:
            results[m.group(1)] = m.group(2)

    print()
    print("签到账号积分查询  " + datetime.datetime.now().strftime("%Y-%m-%d %H:%M"))
    print("-" * 56)
    print(pad("编号", 6) + pad("手机号", 14) + pad("备注", 14) + "积分余额")
    print("-" * 56)
    total, ok = 0.0, 0
    for k in sorted(accounts, key=lambda x: int(x)):
        acc = accounts[k]
        phone = acc.get("phone", "")
        masked = phone[:6] + "****" if len(phone) >= 6 else phone
        note = acc.get("note", "")
        bal = results.get(k, "FAIL")
        if bal == "FAIL":
            shown = "查询失败"
        else:
            shown = f"{float(bal):.2f}"
            total += float(bal)
            ok += 1
        print(pad(k, 6) + pad(masked, 14) + pad(note, 14) + shown)
    print("-" * 56)
    print(f"共 {len(accounts)} 个账号，成功 {ok} 个，积分合计 {total:.2f}")


if __name__ == "__main__":
    main()
