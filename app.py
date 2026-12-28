#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
GitHub 软件管家 · 图形版（本地界面程序，纯 Python 标准库，零第三方依赖）
==========================================================================
- 启动后在本机 127.0.0.1 起一个只对本机开放的界面服务；
- 用 Edge 的无边框「应用窗口」打开界面（找不到 Edge 则退回默认浏览器）；
- 界面功能：搜索软件目录、选择分类抓取、本地文档索引、存放目录设置、
  自动更新与上网时段、运行日志；
- 完全离线运行，只有「抓取」时才访问 api.github.com。

命令行：
  python app.py            正常启动（已有实例则只打开窗口）
  python app.py --no-window  只起服务，不开窗口（调试用）
"""
import argparse
import contextlib
import csv
import ctypes
import io
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections import Counter
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

APP_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(APP_DIR))

import fetch_github as fg   # noqa: E402
import gitup as gu          # noqa: E402

VERSION = "1.0"
APP_ID = "github-steward"
HOST = "127.0.0.1"
DEFAULT_PORT = 8765

CONFIG_PATH = APP_DIR / "配置.json"
STATE_PATH = APP_DIR / "状态.json"
UI_PATH = APP_DIR / "ui.html"

ALL_CATS = [c for c, _ in fg.CATEGORIES]
CAT_QUERIES = {c: len(q) for c, q in fg.CATEGORIES}

DEFAULT_CFG = {
    "data_dir": str(APP_DIR / "数据"),
    "categories": ALL_CATS[:],
    "limit": 600,
    "star_min": 800,
    "lang_star_min": 3000,
    "lang_round": True,
    "update": {
        "auto": False,
        "time": "03:30",
        "window_start": "01:00",
        "window_end": "06:00",
        "only_idle": True,
        "idle_minutes": 10,
        "check_online": True,
    },
    "proxy": "",
    "token": "",
}

# 中文 -> 英文检索词扩展（描述多为英文，中文搜索靠它命中）
CN_EN = {
    "视频": "video", "音频": "audio", "压缩": "compress", "截图": "screenshot",
    "图像": "image", "图片": "image", "照片": "photo", "播放器": "player",
    "剪辑": "editor", "字幕": "subtitle", "录屏": "record", "转码": "transcod",
    "文档": "document", "办公": "office", "笔记": "note", "电子书": "ebook",
    "阅读": "reader", "下载": "download", "传输": "transfer", "同步": "sync",
    "备份": "backup", "磁盘": "disk", "分区": "partition", "清理": "cleanup",
    "终端": "terminal", "命令行": "cli", "运维": "devops", "数据库": "database",
    "表格": "spreadsheet", "图表": "chart", "大模型": "llm", "模型": "model",
    "语音": "speech", "识别": "recognize", "绘图": "drawing", "密码": "password",
    "加密": "encrypt", "防火墙": "firewall", "监控": "monitor", "扫描": "scan",
    "待办": "todo", "剪贴板": "clipboard", "启动器": "launcher", "日历": "calendar",
    "安全": "security", "隐私": "privacy", "代理": "proxy", "面试": "interview",
    "游戏": "game", "效率": "efficiency",
}

LOCK = threading.RLock()
JOB = {
    "running": False, "kind": None, "progress": 0, "total": 0, "label": "",
    "started": None, "ended": None, "ok": None, "error": None, "logs": [],
    "cancel": None,
}


# ---------------------------------------------------------------- 配置与状态

def load_config():
    cfg = json.loads(json.dumps(DEFAULT_CFG, ensure_ascii=False))
    if CONFIG_PATH.exists():
        try:
            disk = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
            for k, v in disk.items():
                if isinstance(v, dict) and isinstance(cfg.get(k), dict):
                    cfg[k].update(v)
                else:
                    cfg[k] = v
        except Exception:
            pass
    return cfg


def save_config(cfg):
    CONFIG_PATH.write_text(json.dumps(cfg, ensure_ascii=False, indent=2),
                           encoding="utf-8")


def load_state():
    if STATE_PATH.exists():
        try:
            return json.loads(STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {}


def save_state(st):
    STATE_PATH.write_text(json.dumps(st, ensure_ascii=False, indent=2),
                          encoding="utf-8")


def apply_paths(cfg=None):
    """按配置初始化数据目录，并把路径注入两个引擎。"""
    cfg = cfg or load_config()
    data = Path(cfg["data_dir"])
    data.mkdir(parents=True, exist_ok=True)
    fg.set_paths(data)
    gu.set_paths(data / "本地索引", data / "日志")
    return data


def apply_env(cfg=None):
    """把 Token / 代理写入进程环境，供抓取引擎读取。"""
    cfg = cfg or load_config()
    tok = (cfg.get("token") or "").strip()
    if tok:
        os.environ["GITHUB_TOKEN"] = tok
    else:
        os.environ.pop("GITHUB_TOKEN", None)
        os.environ.pop("GH_TOKEN", None)
    proxy = (cfg.get("proxy") or "").strip()
    if proxy:
        os.environ["HTTPS_PROXY"] = proxy
        os.environ["HTTP_PROXY"] = proxy
    else:
        os.environ.pop("HTTPS_PROXY", None)
        os.environ.pop("HTTP_PROXY", None)


# ---------------------------------------------------------------- 日志

def job_log(line):
    ts = time.strftime("%H:%M:%S")
    with LOCK:
        JOB["logs"].append("[%s] %s" % (ts, line))
        if len(JOB["logs"]) > 800:
            del JOB["logs"][:-800]


def event_log(msg):
    """管家自身事件，写进 日志/管家-YYYYMM.log。"""
    try:
        fg.LOG_DIR.mkdir(parents=True, exist_ok=True)
        line = "[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
        with open(fg.LOG_DIR / ("管家-%s.log" % time.strftime("%Y%m")), "a",
                  encoding="utf-8") as f:
            f.write(line)
    except Exception:
        pass


class _JobWriter(io.TextIOBase):
    """把 print 输出按行转进任务日志。"""

    def __init__(self):
        self.buf = ""

    def write(self, s):
        if not s:
            return 0
        self.buf += s.replace("\r", "")
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            if line.strip():
                job_log(line.rstrip())
        return len(s)

    def flush(self):
        if self.buf.strip():
            job_log(self.buf.rstrip())
            self.buf = ""

    def isatty(self):
        return False


# ---------------------------------------------------------------- 抓取任务

def _job_progress(idx, total, label):
    with LOCK:
        JOB["progress"] = idx
        JOB["total"] = total
        JOB["label"] = label


def start_fetch(params=None, auto=False):
    """启动抓取任务；params 为空表示完全用配置里的设置。"""
    cfg = load_config()
    params = params or {}
    with LOCK:
        if JOB["running"]:
            return False, "已有任务在运行，请等它结束或先停止"
        cats = params.get("cats", cfg["categories"])
        cats = [c for c in cats if c in ALL_CATS]
        if not cats:
            return False, "至少选择一个分类"
        try:
            limit = max(50, int(params.get("limit", cfg["limit"])))
            star_min = max(0, int(params.get("star_min", cfg["star_min"])))
            lang_star = max(0, int(params.get("lang_star_min", cfg["lang_star_min"])))
        except Exception:
            return False, "参数不是数字"
        lang_round = bool(params.get("lang_round", cfg.get("lang_round", True)))
        if limit < len(cats) * 50 and not auto:
            # 太小会白跑一圈；不阻断，只提示
            pass

        args = argparse.Namespace(
            limit=limit, fresh=False, cats=cats, star_min=star_min,
            lang_star_min=lang_star, lang_round=lang_round)

        cancel = threading.Event()
        JOB.update(running=True, kind="fetch", progress=0, total=0,
                   label="准备中…", started=time.time(), ended=None,
                   ok=None, error=None, logs=[], cancel=cancel)

        def worker():
            ok, err = False, ""
            try:
                apply_paths(cfg)
                apply_env(cfg)
                fg.HOOK["progress"] = _job_progress
                fg.HOOK["cancel"] = cancel
                writer = _JobWriter()
                with contextlib.redirect_stdout(writer), \
                        contextlib.redirect_stderr(writer):
                    rc = fg.cmd_fetch(args)
                    ok = (rc == 0)
                writer.flush()
            except Exception as e:  # noqa: BLE001
                err = repr(e)
                job_log("抓取异常: %s" % err)
            finally:
                fg.HOOK["progress"] = None
                fg.HOOK["cancel"] = None
                with LOCK:
                    JOB["running"] = False
                    JOB["ended"] = time.time()
                    JOB["ok"] = ok
                    JOB["error"] = err
                    JOB["label"] = "完成" if ok else "失败"
                if auto:
                    event_log("自动更新结束：%s" % ("成功" if ok else "失败 " + err))

        threading.Thread(target=worker, daemon=True).start()
        event_log("开始抓取：分类 %d 个，上限 %d，星标门槛 %d%s" % (
            len(cats), limit, star_min, "（自动）" if auto else ""))
        return True, ""


def stop_fetch():
    with LOCK:
        if not JOB["running"]:
            return False, "没有正在运行的任务"
        if JOB.get("cancel"):
            JOB["cancel"].set()
        return True, ""


# ---------------------------------------------------------------- 本地文档索引任务

def start_index(rebuild=False):
    with LOCK:
        if JOB["running"]:
            return False, "已有任务在运行，请等它结束或先停止"
        cfg = load_config()
        gcfg = gitup_cfg_load()
        if not gcfg.get("roots"):
            return False, "先在「本地文档」页添加至少一个文件夹"
        JOB.update(running=True, kind="index", progress=0, total=0,
                   label="重建索引中…" if rebuild else "更新索引中…",
                   started=time.time(), ended=None, ok=None, error=None,
                   logs=[], cancel=None)

        def worker():
            ok, err = False, ""
            try:
                apply_paths(cfg)
                sync_gitup_cfg()
                writer = _JobWriter()
                with contextlib.redirect_stdout(writer), \
                        contextlib.redirect_stderr(writer):
                    if rebuild:
                        rc = gu.cmd_rebuild(argparse.Namespace())
                    else:
                        rc = gu.cmd_index(argparse.Namespace(idle=None))
                    ok = (rc == 0)
                writer.flush()
            except Exception as e:  # noqa: BLE001
                err = repr(e)
                job_log("索引异常: %s" % err)
            finally:
                with LOCK:
                    JOB["running"] = False
                    JOB["ended"] = time.time()
                    JOB["ok"] = ok
                    JOB["error"] = err
                    JOB["label"] = "完成" if ok else "失败"

        threading.Thread(target=worker, daemon=True).start()
        return True, ""


# ---------------------------------------------------------------- gitup 配置

ROOT_INCLUDE = [
    "*.py", "*.md", "*.txt", "*.json", "*.csv", "*.html", "*.js", "*.css",
    "*.pdf", "*.docx", "*.xlsx", "*.pptx", "*.odt",
    "*.xml", "*.yaml", "*.yml", "*.sql", "*.log", "*.ini", "*.conf",
]
ROOT_EXCLUDE = ["__pycache__", "node_modules", ".git", "*.log", "*.pyc"]


def gitup_cfg_load():
    p = gu.CONFIG_PATH
    if p.exists():
        try:
            return json.loads(p.read_text(encoding="utf-8"))
        except Exception:
            pass
    return {"db": str(gu.DB_PATH), "roots": []}


def gitup_cfg_save(c):
    c["db"] = str(gu.DB_PATH)
    gu.CONFIG_PATH.write_text(json.dumps(c, ensure_ascii=False, indent=2),
                              encoding="utf-8")


def sync_gitup_cfg():
    c = gitup_cfg_load()
    c["db"] = str(gu.DB_PATH)
    gitup_cfg_save(c)


# ---------------------------------------------------------------- 抓取数据检索

def load_repos_file():
    if not fg.REPOS_JSON.exists():
        return {}
    try:
        return json.loads(fg.REPOS_JSON.read_text(encoding="utf-8"))
    except Exception:
        return {}


def _hay(r):
    return ("%s %s %s %s %s" % (
        r.get("full_name", ""), r.get("description", ""),
        r.get("category", ""), r.get("language", ""),
        " ".join(r.get("topics", []) or []))).lower()


def _tokens_ok(tokens, hay):
    """每个输入词都要命中；中文词允许借用英文关键词表。"""
    for t in tokens:
        if t in hay:
            continue
        if re.search(r"[\u4e00-\u9fff]", t):
            ex = [v for k, v in CN_EN.items() if k in t or t in k]
            if ex and any(v in hay for v in ex):
                continue
        return False
    return True


def search_repos(q="", cat="", lang="", sort="stars", limit=100):
    data = load_repos_file()
    repos = data.get("repos", [])
    tokens = [t for t in (q or "").lower().split() if t]
    out = []
    facet_cat = Counter()
    facet_lang = Counter()
    facet_lic = Counter()
    kw_total = 0
    for r in repos:
        hay = _hay(r)
        if tokens and not _tokens_ok(tokens, hay):
            continue
        kw_total += 1
        # 分面基于「关键词命中且已应用分类/语言筛选」前的集合，便于点选切换
        facet_cat[r.get("category") or "未分类"] += 1
        facet_lang[r.get("language") or "未标注"] += 1
        facet_lic[r.get("license_name") or "未声明"] += 1
        if cat and r.get("category") != cat:
            continue
        if lang and (r.get("language") or "") != lang:
            continue
        score = 0
        name = (r.get("full_name") or "").lower()
        desc = (r.get("description") or "").lower()
        for t in tokens:
            if t in name:
                score += 5
            if t in desc:
                score += 2
            if t in (r.get("category") or "").lower():
                score += 3
        out.append((score, r))
    if sort == "stars":
        out.sort(key=lambda x: -(x[1].get("stars") or 0))
    elif sort == "updated":
        out.sort(key=lambda x: x[1].get("pushed_at") or "", reverse=True)
    elif sort == "name":
        out.sort(key=lambda x: (x[1].get("full_name") or "").lower())
    else:  # relevance
        out.sort(key=lambda x: (-x[0], -(x[1].get("stars") or 0)))
    items = []
    for sc, r in out[:limit]:
        items.append({
            "full_name": r.get("full_name"), "url": r.get("url"),
            "stars": r.get("stars", 0), "language": r.get("language") or "",
            "license": r.get("license_name") or "未声明",
            "category": r.get("category") or "",
            "pushed_at": r.get("pushed_at") or "",
            "description": r.get("description") or "",
            "score": sc,
        })
    return {
        "total": len(out), "items": items,
        "updated_at": data.get("updated_at"), "count": len(repos),
        "kw_total": kw_total,
        "facets": {
            "cat": facet_cat.most_common(),
            "lang": facet_lang.most_common(),
            "license": facet_lic.most_common(),
        },
    }


# ---------------------------------------------------------------- 状态汇总

def build_state():
    cfg = load_config()
    data = load_repos_file()
    repos = data.get("repos", [])
    cat_counts = Counter(r.get("category") for r in repos)
    langs = sorted({r.get("language") for r in repos if r.get("language")})
    up = cfg["update"]
    in_win = in_window(datetime.now(), up["window_start"], up["window_end"])
    st = load_state()

    def size_of(p):
        try:
            return os.path.getsize(p)
        except Exception:
            return 0

    public_cfg = {k: v for k, v in cfg.items() if k != "token"}
    return {
        "app": APP_ID, "version": VERSION,
        "config": public_cfg,
        "token_set": bool((cfg.get("token") or "").strip()),
        "categories_info": [
            {"name": c, "queries": CAT_QUERIES[c],
             "enabled": c in cfg["categories"]} for c in ALL_CATS],
        "stats": {
            "count": len(repos),
            "updated_at": data.get("updated_at") or "",
            "requests": data.get("requests", 0),
            "repos_kb": round(size_of(fg.REPOS_JSON) / 1024, 1),
            "index_kb": round(size_of(fg.INDEX_JSON) / 1024, 1),
            "db_kb": round(size_of(gu.DB_PATH) / 1024, 1),
            "cat_counts": dict(cat_counts),
        },
        "languages": langs,
        "job": job_public(),
        "sched": {
            "auto": bool(up.get("auto")),
            "in_window": in_win,
            "window": "%s - %s" % (up["window_start"], up["window_end"]),
            "last_auto": st.get("last_auto") or "",
        },
        "paths": {
            "data_dir": str(Path(cfg["data_dir"])),
            "repos": str(fg.REPOS_JSON),
            "index_json": str(fg.INDEX_JSON),
            "log_dir": str(fg.LOG_DIR),
            "db": str(gu.DB_PATH),
        },
    }


def job_public():
    with LOCK:
        return {
            "running": JOB["running"], "kind": JOB["kind"],
            "progress": JOB["progress"], "total": JOB["total"],
            "label": JOB["label"], "started": JOB["started"],
            "ended": JOB["ended"], "ok": JOB["ok"], "error": JOB["error"],
            "logs": JOB["logs"][-120:],
            "elapsed": (time.time() - JOB["started"]) if JOB["started"] else 0,
        }


# ---------------------------------------------------------------- 时段 / 空闲 / 联网

def _hm(s):
    try:
        h, m = str(s).split(":")
        return int(h) % 24 * 60 + int(m) % 60
    except Exception:
        return 0


def in_window(now, start, end):
    """是否在上网时段内；start==end 视为全天；跨夜（如 23:00-06:00）支持。"""
    s, e = _hm(start), _hm(end)
    if s == e:
        return True
    m = now.hour * 60 + now.minute
    if s < e:
        return s <= m < e
    return m >= s or m < e


def idle_seconds():
    try:
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_ulong)]
        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return 0.0
        return (ctypes.windll.kernel32.GetTickCount() - lii.dwTime) / 1000.0
    except Exception:
        return 0.0


def online_check():
    try:
        s = socket.create_connection(("api.github.com", 443), timeout=3)
        s.close()
        return True
    except Exception:
        return False


def check_schedule():
    """由后台线程每 15 秒调用一次：满足全部条件才自动抓取。"""
    if JOB["running"]:
        return
    cfg = load_config()
    up = cfg["update"]
    if not up.get("auto"):
        return
    now = datetime.now()
    if not in_window(now, up["window_start"], up["window_end"]):
        return
    if now.hour * 60 + now.minute < _hm(up.get("time", "03:30")):
        return
    st = load_state()
    today = now.strftime("%Y-%m-%d")
    if st.get("last_auto") == today:
        return
    if up.get("only_idle"):
        need = max(0, int(up.get("idle_minutes", 10))) * 60
        if idle_seconds() < need:
            return
    if up.get("check_online") and not online_check():
        event_log("自动更新跳过：网络检测未通过")
        return
    ok, msg = start_fetch(None, auto=True)
    if ok:
        st["last_auto"] = today
        save_state(st)
    else:
        event_log("自动更新未启动：%s" % msg)


def scheduler_loop():
    while True:
        try:
            check_schedule()
        except Exception as e:  # noqa: BLE001
            event_log("调度异常: %r" % (e,))
        time.sleep(15)


# ---------------------------------------------------------------- 目录浏览

def browse_dir(path=""):
    drives = ["%s:\\" % d for d in "CDEFGHIJKLMNOPQRSTUVWXYZ"
              if os.path.exists("%s:\\" % d)]
    if not path:
        return {"path": "", "parent": "", "dirs": [
            {"name": d, "path": d} for d in drives], "drives": drives}
    p = Path(path)
    try:
        if p.is_file():
            p = p.parent
        if not p.exists():
            return {"path": str(p), "parent": "", "dirs": [], "drives": drives}
        dirs = []
        for c in sorted(p.iterdir(), key=lambda x: x.name.lower()):
            try:
                if c.is_dir():
                    dirs.append({"name": c.name, "path": str(c)})
            except OSError:
                continue
        parent = str(p.parent)
        if p.parent == p:
            parent = ""
        return {"path": str(p), "parent": parent, "dirs": dirs,
                "drives": drives}
    except PermissionError:
        return {"path": str(p), "parent": "", "dirs": [], "drives": drives,
                "error": "没有权限访问这个文件夹"}


# ---------------------------------------------------------------- 本地文档索引查询

def index_status():
    try:
        c = gitup_cfg_load()
        con = gu.connect(c)
        cur = con.cursor()
        nf = cur.execute("SELECT COUNT(*) FROM files").fetchone()[0]
        nb = cur.execute("SELECT SUM(size) FROM files").fetchone()[0] or 0
        nd = cur.execute("SELECT COUNT(*) FROM dirs").fetchone()[0]
        # 按文件类型分面统计
        by_ext = Counter()
        by_mode = Counter()
        for path, mode in cur.execute("SELECT path, mode FROM files"):
            ext = os.path.splitext(path or "")[1].lower() or "(无扩展名)"
            by_ext[ext] += 1
            by_mode[mode or "full"] += 1
        con.close()
        db_size = 0
        try:
            db_size = os.path.getsize(c.get("db") or str(gu.DB_PATH))
        except Exception:
            pass
        try:
            import extract_text as etxt
            supported = etxt.SUPPORTED
        except Exception:  # noqa: BLE001
            supported = []
        return {
            "files": nf, "bytes": nb, "human": _human(nb), "dirs": nd,
            "db_kb": round(db_size / 1024, 1),
            "roots": c.get("roots", []),
            "facets": {
                "ext": by_ext.most_common(12),
                "mode": by_mode.most_common(),
            },
            "supported_ext": supported,
        }
    except Exception as e:  # noqa: BLE001
        return {"files": 0, "bytes": 0, "human": "0B", "dirs": 0,
                "db_kb": 0, "roots": [], "facets": {"ext": [], "mode": []},
                "supported_ext": [], "error": str(e)}


def _human(n):
    n = float(n or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d%s" % (n, unit)) if unit == "B" else ("%.1f%s" % (n, unit))
        n /= 1024.0
    return "%.1fGB" % n


def docs_search(q, limit=12):
    try:
        sync_gitup_cfg()
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            gu.cmd_search(argparse.Namespace(query=q, limit=limit, json=True))
        data = json.loads(buf.getvalue() or "{}")
        hits = []
        for h in data.get("hits", [])[:limit]:
            hits.append({
                "path": h.get("path"), "root": h.get("root"),
                "lines": h.get("lines"), "dir": bool(h.get("dir")),
                "hits": h.get("hits", [])[:4],
            })
        return {"query": q, "hits": hits, "modes": data.get("modes", [])}
    except Exception as e:  # noqa: BLE001
        return {"query": q, "hits": [], "error": str(e)}


# ---------------------------------------------------------------- HTTP 服务

class Handler(BaseHTTPRequestHandler):
    server_version = "GitHubSteward/" + VERSION

    def log_message(self, *a):  # 静默，不刷控制台
        pass

    # ---- 工具
    def _send(self, code, body, ctype="application/json; charset=utf-8",
              extra=None):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, obj, code=200):
        self._send(code, json.dumps(obj, ensure_ascii=False))

    def _body(self):
        try:
            n = int(self.headers.get("Content-Length") or 0)
            if n <= 0:
                return {}
            return json.loads(self.rfile.read(n).decode("utf-8") or "{}")
        except Exception:
            return {}

    # ---- GET
    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        path = u.path

        def one(k, d=""):
            return (qs.get(k) or [d])[0]

        if path in ("/", "/index.html"):
            if UI_PATH.exists():
                self._send(200, UI_PATH.read_bytes(), "text/html; charset=utf-8")
            else:
                self._send(500, "ui.html 不存在", "text/plain; charset=utf-8")
            return
        if path == "/api/ping":
            self._json({"app": APP_ID, "version": VERSION})
            return
        if path == "/api/state":
            self._json(build_state())
            return
        if path == "/api/job":
            self._json(job_public())
            return
        if path == "/api/search":
            r = search_repos(one("q"), one("cat"), one("lang"),
                             one("sort", "stars"), int(one("limit", "100") or 100))
            self._json(r)
            return
        if path == "/api/export":
            self._export_csv(one("q"), one("cat"), one("lang"))
            return
        if path == "/api/browse":
            self._json(browse_dir(one("path")))
            return
        if path == "/api/index/status":
            self._json(index_status())
            return
        if path == "/api/docs":
            self._json(docs_search(one("q"), int(one("limit", "12") or 12)))
            return
        if path == "/api/logs":
            self._json(self._read_logs(int(one("lines", "260") or 260)))
            return
        self._send(404, "not found", "text/plain; charset=utf-8")

    # ---- POST
    def do_POST(self):
        u = urlparse(self.path)
        path = u.path
        b = self._body()

        if path == "/api/config":
            self._api_config(b)
            return
        if path == "/api/fetch":
            self._api_fetch(b)
            return
        if path == "/api/fetch/stop":
            ok, msg = stop_fetch()
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/index/run":
            ok, msg = start_index(bool(b.get("rebuild")))
            self._json({"ok": ok, "msg": msg})
            return
        if path == "/api/index/roots":
            self._api_roots(b)
            return
        if path == "/api/open":
            target = (b.get("path") or "").strip()
            try:
                if target and Path(target).exists():
                    os.startfile(target)  # noqa: S606
                    self._json({"ok": True})
                else:
                    self._json({"ok": False, "msg": "路径不存在"})
            except Exception as e:  # noqa: BLE001
                self._json({"ok": False, "msg": str(e)})
            return
        if path == "/api/quit":
            self._json({"ok": True})
            threading.Thread(target=lambda: (time.sleep(0.4), os._exit(0)),
                             daemon=True).start()
            return
        self._json({"ok": False, "msg": "unknown"}, 404)

    # ---- 业务处理
    def _api_config(self, b):
        cfg = load_config()
        old_data = cfg.get("data_dir")
        move = bool(b.get("move_data"))
        try:
            if "categories" in b and isinstance(b["categories"], list):
                cfg["categories"] = [c for c in b["categories"] if c in ALL_CATS]
            for k in ("limit", "star_min", "lang_star_min", "idle_minutes"):
                if k in b:
                    cfg[k] = int(b[k])
            for k in ("lang_round",):
                if k in b:
                    cfg[k] = bool(b[k])
            if "proxy" in b:
                cfg["proxy"] = str(b["proxy"] or "").strip()
            if "token" in b and b["token"] is not None:
                t = str(b["token"]).strip()
                if t:
                    cfg["token"] = t
                elif b.get("clear_token"):
                    cfg["token"] = ""
            if isinstance(b.get("update"), dict):
                up = cfg["update"]
                for k in ("auto", "only_idle", "check_online"):
                    if k in b["update"]:
                        up[k] = bool(b["update"][k])
                for k in ("time", "window_start", "window_end"):
                    if k in b["update"] and self._valid_hm(b["update"][k]):
                        up[k] = b["update"][k]
                if "idle_minutes" in b["update"]:
                    up["idle_minutes"] = max(1, int(b["update"]["idle_minutes"]))
            if "data_dir" in b and str(b["data_dir"]).strip():
                new_dir = str(b["data_dir"]).strip()
                if new_dir != old_data:
                    np_ = Path(new_dir)
                    np_.mkdir(parents=True, exist_ok=True)
                    if move and Path(old_data).exists():
                        if not any(np_.iterdir()):
                            import shutil
                            for child in Path(old_data).iterdir():
                                dest = np_ / child.name
                                if not dest.exists():
                                    shutil.move(str(child), str(dest))
                    cfg["data_dir"] = new_dir
        except Exception as e:  # noqa: BLE001
            self._json({"ok": False, "msg": "保存失败：%s" % e})
            return
        save_config(cfg)
        apply_paths(cfg)
        apply_env(cfg)
        self._json({"ok": True, "msg": "已保存"})

    def _api_fetch(self, b):
        cfg = load_config()
        up = cfg["update"]
        force = bool(b.get("force"))
        now = datetime.now()
        if not in_window(now, up["window_start"], up["window_end"]) and not force:
            self._json({"ok": False, "need_confirm": True,
                        "msg": "当前不在上网时段（%s - %s）。" % (
                            up["window_start"], up["window_end"])})
            return
        ok, msg = start_fetch(b, auto=False)
        self._json({"ok": ok, "msg": msg})

    def _api_roots(self, b):
        action = b.get("action")
        c = gitup_cfg_load()
        roots = c.get("roots", [])
        if action == "add":
            p = (b.get("path") or "").strip()
            if not p or not Path(p).exists() or not Path(p).is_dir():
                self._json({"ok": False, "msg": "文件夹不存在"})
                return
            if any(r.get("path") == p for r in roots):
                self._json({"ok": False, "msg": "这个文件夹已经在列表里"})
                return
            mode = b.get("mode", "full")
            entry = {"path": p, "mode": mode, "max_mb": int(b.get("max_mb", 3))}
            if mode == "dir":
                entry.update({"include": [], "exclude": []})
            else:
                entry.update({"include": ROOT_INCLUDE[:],
                              "exclude": ROOT_EXCLUDE[:]})
            roots.append(entry)
            c["roots"] = roots
            gitup_cfg_save(c)
            self._json({"ok": True})
            return
        if action == "remove":
            p = (b.get("path") or "").strip()
            c["roots"] = [r for r in roots if r.get("path") != p]
            gitup_cfg_save(c)
            self._json({"ok": True})
            return
        if action == "update":
            p = (b.get("path") or "").strip()
            for r in roots:
                if r.get("path") == p:
                    if "mode" in b:
                        r["mode"] = b["mode"]
                        if b["mode"] == "dir":
                            r["include"] = []
                            r["exclude"] = []
                    if "max_mb" in b:
                        r["max_mb"] = int(b["max_mb"])
            c["roots"] = roots
            gitup_cfg_save(c)
            self._json({"ok": True})
            return
        self._json({"ok": False, "msg": "未知操作"})

    def _export_csv(self, q="", cat="", lang=""):
        r = search_repos(q, cat, lang, "stars", 5000)
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["仓库", "星标", "语言", "许可", "分类", "最近更新", "网址", "简介"])
        for it in r["items"]:
            w.writerow([it["full_name"], it["stars"], it["language"],
                        it["license"], it["category"], it["pushed_at"],
                        it["url"], it["description"].replace("\n", " ")])
        body = ("\ufeff" + buf.getvalue()).encode("utf-8")
        self._send(200, body, "text/csv; charset=utf-8", {
            "Content-Disposition": "attachment; filename=github-catalog.csv"})

    def _read_logs(self, lines=260):
        try:
            ld = fg.LOG_DIR
            if not ld.exists():
                return {"file": "", "lines": []}
            files = sorted(ld.glob("*.log"), key=lambda p: p.stat().st_mtime,
                           reverse=True)
            if not files:
                return {"file": "", "lines": []}
            f = files[0]
            txt = f.read_text(encoding="utf-8", errors="ignore").splitlines()
            return {"file": f.name, "lines": txt[-lines:]}
        except Exception as e:  # noqa: BLE001
            return {"file": "", "lines": [], "error": str(e)}

    @staticmethod
    def _valid_hm(s):
        return bool(re.match(r"^([01]?\d|2[0-3]):[0-5]\d$", str(s or "")))


# ---------------------------------------------------------------- 启动

def open_window(url):
    """优先用 Edge 的应用模式（无边框窗口）；否则用默认浏览器。"""
    edge_cands = [
        r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
    ]
    for c in edge_cands:
        if Path(c).exists():
            try:
                subprocess.Popen([c, "--app=%s" % url,
                                  "--window-size=1200,840"])
                return
            except Exception:
                pass
    webbrowser.open(url)


def is_our_server(port):
    try:
        import urllib.request
        with urllib.request.urlopen(
                "http://127.0.0.1:%d/api/ping" % port, timeout=0.8) as r:
            return json.loads(r.read().decode("utf-8")).get("app") == APP_ID
    except Exception:
        return False


class _ExclusiveServer(ThreadingHTTPServer):
    """Windows 下关闭 SO_REUSEADDR，避免占用别的程序已在用的端口。"""
    allow_reuse_address = False
    daemon_threads = True


def main():
    ap = argparse.ArgumentParser(description="GitHub 软件管家 · 图形版")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT)
    ap.add_argument("--no-window", action="store_true")
    opt = ap.parse_args()

    # 若已有实例在跑：只打开窗口，不重复起服务
    if is_our_server(opt.port):
        url = "http://127.0.0.1:%d/" % opt.port
        if not opt.no_window:
            open_window(url)
        print("已有实例在运行，已打开窗口:", url, flush=True)
        return 0

    # 兼容 pythonw：stdout/stderr 可能为 None
    class _Null(io.TextIOBase):
        def write(self, s):
            return len(s)

        def isatty(self):
            return False

    if sys.stdout is None:
        sys.stdout = _Null()
    if sys.stderr is None:
        sys.stderr = _Null()

    cfg = load_config()
    apply_paths(cfg)
    apply_env(cfg)
    event_log("图形管家启动 v%s" % VERSION)

    server = None
    port = opt.port
    for p in range(opt.port, opt.port + 12):
        try:
            server = _ExclusiveServer((HOST, p), Handler)
            port = p
            break
        except OSError:
            continue
    if server is None:
        print("端口被占用，启动失败", flush=True)
        return 1

    threading.Thread(target=server.serve_forever, daemon=True).start()
    threading.Thread(target=scheduler_loop, daemon=True).start()

    url = "http://127.0.0.1:%d/" % port
    print("GitHub 软件管家已启动:", url, flush=True)
    if not opt.no_window:
        open_window(url)
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    sys.exit(main())
