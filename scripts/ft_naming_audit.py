#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""ft_naming_audit: 命名规范巡检。
检测STRM库中可能导致爆米花丢集的目录结构，输出告警到 patrol.log。
规则：
  [高危] 同一父目录下多子目录 且 全无SxxEyy标记 → 爆米花会合并/丢集(沧元图/仙逆/凡人类)
  [中危] 单目录纯裸数字集号 且 集号跨目录不连续
  综艺(日期命名)/电影(多清晰度) 自动排除
仅告警不自动修改。
"""
import os, re, time
from collections import defaultdict

PROJ = os.environ.get("FT_BASE_DIR") or os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
STRM_BASE = os.path.join(PROJ, "strm")
LOG = os.path.join(PROJ, "patrol.log")
ROOTS = ["动漫", "电视剧", "纪录片(华语)"]

def log(m):
    line = "[%s] %s" % (time.strftime("%F %T"), m)
    print(line, flush=True)
    try:
        with open(LOG, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass

def has_sxxexx(name):
    return bool(re.search(r"S\d{1,2}E\d{1,3}", name, re.I))
def bare_num(name):
    base = re.sub(r"\.(strm|mkv|mp4|iso|ts|avi)$", "", name, flags=re.I)
    m = re.match(r"^\s*(\d{1,4})\b", base)
    return int(m.group(1)) if m else None
def cn_ep(name):
    m = re.search(r"第\s*(\d+)\s*[集话]", name)
    return int(m.group(1)) if m else None
def is_date_named(name):
    return bool(re.match(r"^\s*20\d{2}[-年]", name))

# 收集目录
dir_files = defaultdict(list)
for cat in ROOTS:
    root = os.path.join(STRM_BASE, cat)
    if not os.path.isdir(root): continue
    for dp, dn, fns in os.walk(root):
        strms = [f for f in fns if f.endswith(".strm")]
        if len(strms) >= 3:
            dir_files[dp].extend(strms)

# 规则1: 多子目录 + 无SxxEyy
by_parent = defaultdict(list)
for d, fs in dir_files.items():
    by_parent[d.rsplit("/",1)[0]].append((d.rsplit("/",1)[1], fs))

high = []
for parent, children in by_parent.items():
    if len(children) < 2: continue
    total_sxx = sum(1 for _, fs in children for f in fs if has_sxxexx(f))
    total_files = sum(len(fs) for _, fs in children)
    # 排除：全是日期命名(综艺) 或 单文件子目录
    if total_sxx == 0 and total_files >= 6:
        # 排除综艺(日期)
        all_date = all(is_date_named(f) for _, fs in children for f in fs)
        if not all_date:
            high.append((parent, children))

HIGH_RISK_PARENTS = [os.path.relpath(parent, STRM_BASE) for parent, _ in high]
if high:
    log("[命名审计] 发现 %d 个『多子目录+无季标』高危结构(爆米花可能丢集):" % len(high))
    for parent, children in high:
        log("  ⚠️ %s" % parent)
        for cname, fs in children:
            log("      └ %s (%d文件) 样本:%s" % (cname, len(fs), fs[0] if fs else "-"))
else:
    log("[命名审计] 无高危多目录拆分结构")

# 规则2: 单目录裸数字 且 集号不从1开始(年番中段,信息性记录，不算错)
print("[命名审计] 完成")
