#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GitHub 热门开源软件抓取器
==========================
用途：抓取 github.com 上较为流行的开源软件，写入本地索引数据，
      供 gitup 索引引擎建立全文索引，实现"离线查找 GitHub 软件"。

数据源
------
1. GitHub Search API（search/repositories）
   —— 按 star 数 + 语言 + 关键词 批量取，每页 100 条，
      search 端点独立配额 10 次/分钟，适合批量抓取。
2. GitHub Trending 页面（github.com/trending）
   —— 补充"近期上升"的项目，与 star 榜互补。

配额说明（无 token）
--------------------
  core   : 60 次/小时
  search : 10 次/分钟
  一次 search 请求可取 100 条，所以抓取 1000 条仅需 10 次请求。

命令行
------
  python fetch_github.py fetch          # 抓取并落盘
  python fetch_github.py fetch --limit 800
  python fetch_github.py show           # 查看本地已抓数据统计
  python fetch_github.py query "视频压缩"  # 直接查本地 JSON

落盘
----
  E:\\GitHub\\索引数据\\github_repos.json    全部仓库记录
  E:\\GitHub\\索引数据\\github_index.json    轻量检索索引（供 gitup 用）
"""

import argparse
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

BASE = Path(__file__).resolve().parent.parent
DATA_DIR = BASE / "索引数据"
REPOS_JSON = DATA_DIR / "github_repos.json"
INDEX_JSON = DATA_DIR / "github_index.json"
LOG_DIR = BASE / "日志"

# 图形界面挂接点：progress(idx, total, label) / cancel（threading.Event）
HOOK = {"progress": None, "cancel": None}


def set_paths(base_dir):
    """图形界面调用：重设数据目录与日志目录。"""
    global BASE, DATA_DIR, REPOS_JSON, INDEX_JSON, LOG_DIR
    BASE = Path(base_dir)
    DATA_DIR = BASE / "索引数据"
    REPOS_JSON = DATA_DIR / "github_repos.json"
    INDEX_JSON = DATA_DIR / "github_index.json"
    LOG_DIR = BASE / "日志"
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    LOG_DIR.mkdir(parents=True, exist_ok=True)

API = "https://api.github.com"
UA = "GitUp-Catalog/1.0"

# 分类抓取策略：每个主题对应一组 (关键词, 语言过滤)
# 覆盖桌面实用软件、命令行工具、开发框架、音视频、图像、办公等
CATEGORIES = [
    ("音视频处理", [
        ("video editor", ""), ("video converter", ""), ("video compression", ""),
        ("ffmpeg alternative", ""), ("subtitle editor", ""), ("audio editor", ""),
        ("screen recorder", ""), ("media player", ""), ("transcoding", ""),
    ]),
    ("截图与图像", [
        ("screenshot tool", ""), ("image editor", ""), ("image converter", ""),
        ("image viewer", ""), ("photo manager", ""), ("batch image", ""),
        ("ocr", ""), ("duplicate photo finder", ""),
    ]),
    ("压缩归档", [
        ("archiver", ""), ("file compressor", ""), ("7z alternative", ""),
        ("unrar alternative", ""), ("tar archive", ""),
    ]),
    ("文档办公", [
        ("pdf editor", ""), ("pdf tools", ""), ("office suite", ""),
        ("markdown editor", ""), ("note taking", ""), ("ebook reader", ""),
        ("document converter", ""), ("spreadsheet alternative", ""),
    ]),
    ("下载与传输", [
        ("download manager", ""), ("file transfer lan", ""),
        ("http client", ""), ("torrent client", ""), ("sync folder", ""),
    ]),
    ("磁盘与系统", [
        ("disk partition", ""), ("backup tool", ""), ("system monitor", ""),
        ("disk cleanup", ""), ("file manager", ""), ("duplicate file finder", ""),
    ]),
    ("命令行效率", [
        ("command line file search", ""), ("shell prompt", ""),
        ("process manager cli", ""), ("terminal emulator", ""),
        ("disk usage cli", ""), ("curl alternative", ""),
    ]),
    ("开发与运维", [
        ("api client", ""), ("http mocking", ""), ("load testing", ""),
        ("log viewer", ""), ("docker alternative", ""), ("ssh client", ""),
        ("diff tool", ""), ("regex tool", ""),
    ]),
    ("AI 与大模型", [
        ("local llm runtime", ""), ("llm inference", ""),
        ("vector database", ""), ("rag framework", ""),
        ("speech to text", ""), ("text to speech", ""),
        ("stable diffusion gui", ""), ("ollama alternative", ""),
    ]),
    ("数据与分析", [
        ("data analysis notebook", ""), ("sql client", ""),
        ("chart library", ""), ("spreadsheet", ""), ("json viewer", ""),
    ]),
    ("安全与隐私", [
        ("password manager", ""), ("encryption tool", ""),
        ("ad blocker", ""), ("firewall", ""), ("antivirus open source", ""),
        ("network monitor", ""), ("port scanner", ""),
    ]),
    ("效率与笔记", [
        ("todo app", ""), ("clipboard manager", ""), ("launcher app", ""),
        ("calendar app", ""), ("habit tracker", ""), ("read later", ""),
    ]),
]

# 语言维度的热门榜（补充 star 数维度，语言分布更均衡）
LANG_QUERIES = [
    ("Python", "language:python"), ("Go", "language:go"),
    ("Rust", "language:rust"), ("TypeScript", "language:typescript"),
    ("JavaScript", "language:javascript"), ("C++", "language:c++"),
    ("C#", "language:c#"), ("Java", "language:java"),
    ("Shell", "language:shell"), ("Lua", "language:lua"),
]


def log(msg):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = "[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    with open(LOG_DIR / ("github-fetch-%s.log" % time.strftime("%Y%m")), "a",
              encoding="utf-8") as f:
        f.write(line + "\n")
    print(line, file=__import__("sys").stderr)


def api_get(url, timeout=40, retries=3):
    """带重试的 GET。

    GitHub search 返回体较大（约 500KB+），弱网下常出现 IncompleteRead。
    这里按指数退避重试，并在最终失败时降级为更小的分页。
    """
    last = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={
                "User-Agent": UA,
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            })
            token = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
            if token:
                req.add_header("Authorization", "Bearer %s" % token)
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw = r.read()
            return json.loads(raw.decode("utf-8", "replace"))
        except Exception as e:
            last = e
            if attempt < retries - 1:
                wait = 3 * (attempt + 1)
                log("    重试 %d/%d（%s），%d 秒后" % (attempt + 1, retries,
                                                   type(e).__name__, wait))
                time.sleep(wait)
    raise last


def search_repos(query, sort="stars", per_page=100, page=1):
    q = urllib.parse.quote(query)
    url = "%s/search/repositories?q=%s&sort=%s&order=desc&per_page=%d&page=%d" % (
        API, q, sort, per_page, page)
    try:
        d = api_get(url)
    except urllib.error.HTTPError as e:
        if e.code in (403, 429):
            log("  ! 触发限流 (%s)，等待 65 秒" % e.code)
            time.sleep(65)
            try:
                d = api_get(url)
            except Exception as e2:
                log("  ! 限流后重试仍失败: %r" % (e2,))
                return []
        else:
            log("  ! HTTP %s" % e.code)
            return []
    except Exception as e:
        # api_get 内部已重试过 3 次
        log("  ! 请求失败（已重试）: %r" % (e,))
        return []
    return d.get("items", []) or []


def normalize(item, category):
    lic = (item.get("license") or {}) or {}
    topics = item.get("topics") or []
    return {
        "full_name": item.get("full_name"),
        "name": item.get("name"),
        "owner": (item.get("owner") or {}).get("login"),
        "category": category,
        "url": item.get("html_url"),
        "homepage": item.get("homepage") or "",
        "description": (item.get("description") or "").strip(),
        "stars": item.get("stargazers_count", 0),
        "forks": item.get("forks_count", 0),
        "open_issues": item.get("open_issues_count", 0),
        "watchers": item.get("watchers_count", 0),
        "language": item.get("language") or "",
        "license": lic.get("spdx_id") or "",
        "license_name": lic.get("name") or "",
        "topics": topics[:12],
        "archived": item.get("archived", False),
        "created_at": (item.get("created_at") or "")[:10],
        "pushed_at": (item.get("pushed_at") or "")[:10],
        "updated_at": (item.get("updated_at") or "")[:10],
        "default_branch": item.get("default_branch") or "main",
        "size_kb": item.get("size", 0),
        "doc_url": item.get("html_url") + "#readme",
    }


def _sleep_cancel(seconds, cancel):
    """可被取消打断的等待。"""
    end = time.time() + seconds
    while time.time() < end:
        if cancel is not None and cancel.is_set():
            return True
        time.sleep(0.25)
    return False


def cmd_fetch(args):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    store = {}
    seen_names = set()

    fresh = bool(getattr(args, "fresh", False))
    limit = int(getattr(args, "limit", 600))
    cats = getattr(args, "cats", None)          # None/空 = 全部分类
    star_min = int(getattr(args, "star_min", 800))
    lang_star = int(getattr(args, "lang_star_min", 3000))
    lang_round = bool(getattr(args, "lang_round", True))
    cancel = HOOK.get("cancel")
    progress = HOOK.get("progress")

    # 载入历史数据（增量合并）
    if REPOS_JSON.exists() and not fresh:
        try:
            old = json.loads(REPOS_JSON.read_text(encoding="utf-8"))
            for r in old.get("repos", []):
                key = r.get("full_name")
                if key:
                    store[key] = r
                    seen_names.add(key)
            log("载入历史 %d 条" % len(store))
        except Exception as e:
            log("历史数据读取失败，将重建: %r" % (e,))

    requests_made = 0
    total_target = limit

    # 组装本轮要跑的查询步骤（便于界面显示进度）
    steps = []
    for cat, queries in CATEGORIES:
        if cats and cat not in cats:
            continue
        for kw, extra in queries:
            steps.append((cat, kw, extra, star_min, "分类"))
    if lang_round:
        for lang, filt in LANG_QUERIES:
            steps.append((lang, filt, "", lang_star, "语言"))
    total_steps = len(steps)
    if progress:
        progress(0, total_steps, "准备开始…")

    stopped = False
    for idx, (tag, kw, extra, smin, kind) in enumerate(steps, 1):
        if len(store) >= total_target:
            break
        if cancel is not None and cancel.is_set():
            stopped = True
            log("已手动停止抓取")
            break
        if progress:
            progress(idx - 1, total_steps, "%s[%s] %s" % (kind, tag, kw))
        q = ("%s %s stars:>%d" % (kw, extra, smin)).replace("  ", " ")
        if kind == "分类":
            log("分类[%s] 查询: %s" % (tag, kw))
        else:
            log("语言维度查询: %s" % tag)
        items = search_repos(q, per_page=100)
        requests_made += 1
        for it in items:
            r = normalize(it, tag)
            key = r["full_name"]
            if not key or key in seen_names:
                continue
            seen_names.add(key)
            store[key] = r
        if idx < total_steps and len(store) < total_target:
            if _sleep_cancel(6.2, cancel):   # search 端点 10 次/分钟，留余量
                stopped = True
                log("已手动停止抓取")
                break

    if progress:
        progress(total_steps, total_steps, "写入数据文件…")

    repos = sorted(store.values(), key=lambda r: -r.get("stars", 0))
    REPOS_JSON.write_text(
        json.dumps({"updated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "count": len(repos), "requests": requests_made,
                    "repos": repos}, ensure_ascii=False, indent=1),
        encoding="utf-8")

    # 生成轻量检索索引：一行一条，gitup 可直接全文索引
    lines = []
    for r in repos:
        lines.append(
            "%s | 分类:%s | 语言:%s | 许可:%s | ★%d | 更新:%s | %s | %s" % (
                r["full_name"], r["category"], r["language"],
                r["license_name"] or "未声明", r["stars"], r["pushed_at"],
                r["description"][:180], r["url"]))
    INDEX_JSON.write_text("\n".join(lines), encoding="utf-8")

    if stopped:
        log("抓取已停止：现有 %d 个仓库，%d 次 API 请求（已保存）" % (len(repos), requests_made))
    else:
        log("抓取完成：共 %d 个仓库，%d 次 API 请求" % (len(repos), requests_made))
    log("落盘 %s (%.1f KB)" % (REPOS_JSON, REPOS_JSON.stat().st_size / 1024))
    print(json.dumps({"count": len(repos), "requests": requests_made,
                      "stopped": stopped,
                      "index_file": str(INDEX_JSON)}, ensure_ascii=False))
    return 0


def cmd_show(args):
    if not REPOS_JSON.exists():
        print("尚未抓取，先运行: python fetch_github.py fetch")
        return 1
    d = json.loads(REPOS_JSON.read_text(encoding="utf-8"))
    repos = d.get("repos", [])
    print("更新时间: %s" % d.get("updated_at"))
    print("仓库总数: %d   API 请求: %d" % (len(repos), d.get("requests", 0)))
    print("\n分类分布:")
    cats = {}
    for r in repos:
        cats[r["category"]] = cats.get(r["category"], 0) + 1
    for c, n in sorted(cats.items(), key=lambda x: -x[1]):
        print("  %-16s %4d" % (c, n))
    print("\nTop 20:")
    for r in repos[:20]:
        print("  ★%-7d %-42s %s" % (r["stars"], r["full_name"],
                                    (r["description"] or "")[:48]))
    return 0


def cmd_query(args):
    if not REPOS_JSON.exists():
        print("尚未抓取")
        return 1
    d = json.loads(REPOS_JSON.read_text(encoding="utf-8"))
    kw = args.keyword.lower()
    hits = []
    for r in d.get("repos", []):
        hay = ("%s %s %s %s %s" % (r["full_name"], r.get("description", ""),
                                   r.get("category", ""), r.get("language", ""),
                                   " ".join(r.get("topics", [])))).lower()
        if kw in hay:
            hits.append(r)
    hits.sort(key=lambda r: -r["stars"])
    print("命中 %d 条（关键词: %s）\n" % (len(hits), args.keyword))
    for r in hits[:args.limit]:
        print("★%-7d %s" % (r["stars"], r["full_name"]))
        print("        %s" % (r.get("description") or "")[:100])
        print("        %s | %s | %s\n" % (r["url"], r.get("license_name") or "-",
                                         r.get("language") or "-"))
    return 0


def main():
    ap = argparse.ArgumentParser(description="GitHub 热门开源软件抓取器")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("fetch")
    p.add_argument("--limit", type=int, default=600)
    p.add_argument("--fresh", action="store_true", help="忽略历史数据重建")
    p.add_argument("--cats", default="", help="只抓指定分类，逗号分隔；留空=全部")
    p.add_argument("--star-min", type=int, default=800, help="分类查询的星标门槛")
    p.add_argument("--lang-star-min", type=int, default=3000, help="语言维度补齐的星标门槛")
    p.add_argument("--no-lang", action="store_true", help="不做语言维度补齐")

    sub.add_parser("show")

    p = sub.add_parser("query")
    p.add_argument("keyword")
    p.add_argument("--limit", type=int, default=20)

    args = ap.parse_args()
    if not args.cmd:
        ap.print_help()
        return 1
    if args.cmd == "fetch":
        args.cats = [c.strip() for c in args.cats.split(",") if c.strip()] or None
        args.lang_round = not args.no_lang
        return cmd_fetch(args)
    if args.cmd == "show":
        return cmd_show(args)
    if args.cmd == "query":
        return cmd_query(args)
    return 0


if __name__ == "__main__":
    import sys
    try:
        sys.exit(main())
    except Exception as e:
        log("致命错误: %r" % (e,))
        sys.exit(1)
