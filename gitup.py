#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
gitup —— 本地离线全文索引引擎
=================================================
用途：为本地代码库 / 文档库 / 素材库建立可离线全文检索的索引，
      让"查找"变成一次本地 SQL 查询，而不是 Agent 反复 Grep + Read
      （后者每轮都在烧 token）。

设计要点
--------
1. 零第三方依赖。本机没有 jieba / watchdog / numpy / pandas，
   全部用标准库实现（sqlite3 FTS5 + re + ctypes）。
2. 中文分词：CJK 二元组（bigram）切分 + ASCII 词小写化。
   实测 FTS5 自带 trigram 分词器对 2 字中文词直接失效
   （"索引" 查不到），故必须自建分词层。
3. 三种索引模式：
     full —— 索引正文内容（代码 / 文档 / TXT）
     path —— 只索引文件路径（文件多但内容价值低的目录）
     dir  —— 只建立目录目录册（超大素材库，避免 FTS 膨胀到 GB 级）
4. 增量索引：按 (mtime, size) 比对，未变更文件不重复读取。
5. 闲时运行：ctypes 调 GetLastInputInfo 判断用户空闲，
   活跃时直接退出，不抢资源。

命令行
------
  python gitup.py index              # 全量/增量索引
  python gitup.py index --idle 10    # 仅当空闲 >=10 分钟才索引
  python gitup.py search "离线索引"   # 检索
  python gitup.py search "qwerty" --json --limit 10
  python gitup.py status             # 索引统计
  python gitup.py rebuild            # 推倒重建
  python gitup.py dirs "学生姓名"     # 目录目录册检索（素材库）

数据落地
--------
  C:\\gitup\\index.db      SQLite 索引库
  C:\\gitup\\config.json   索引范围配置
  C:\\gitup\\logs\\        运行日志（追加，不覆盖）
"""

import argparse
import ctypes
import json
import os
import re
import sqlite3
import sys
import time
from pathlib import Path

try:
    import extract_text as etxt
except Exception:  # noqa: BLE001
    etxt = None

HOME = Path(__file__).resolve().parent
DB_PATH = HOME / "index.db"
CONFIG_PATH = HOME / "config.json"
LOG_DIR = Path(os.environ.get("GITUP_LOG_DIR") or (HOME.parent / "日志"))


def set_paths(base_dir, log_dir=None):
    """图形界面调用：重设索引库、配置与日志目录。"""
    global HOME, DB_PATH, CONFIG_PATH, LOG_DIR
    HOME = Path(base_dir)
    HOME.mkdir(parents=True, exist_ok=True)
    DB_PATH = HOME / "index.db"
    CONFIG_PATH = HOME / "config.json"
    LOG_DIR = Path(log_dir) if log_dir else (HOME / "日志")
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    if "DEFAULT_CONFIG" in globals():
        DEFAULT_CONFIG["db"] = str(DB_PATH)

# ---------------------------------------------------------------- 分词层

CJK_RE = re.compile(r'[\u4e00-\u9fff]+')
TOKEN_RE = re.compile(r'[\u4e00-\u9fff]+|[A-Za-z_][A-Za-z0-9_]*|\d+')
ASCII_WORD_RE = re.compile(r'[A-Za-z_][A-Za-z0-9_]{2,}|\d{3,}')


def tokenize(text):
    """中文 bigram + ASCII 词 -> 空格分隔的 token 串。

    中文按二元组切分，保证任意 >=2 字子串都可被检索到：
    "离线索引" -> 分词 / 结果 / 示例
    """
    out = []
    for m in TOKEN_RE.finditer(text):
        s = m.group()
        if CJK_RE.match(s):
            if len(s) == 1:
                out.append(s)
            else:
                out.extend(s[i:i + 2] for i in range(len(s) - 1))
        else:
            out.append(s.lower())
    return out


def encode_query(tokens):
    """把 token 列表转成 FTS5 MATCH 表达式（全部加引号，避免语法注入）。"""
    safe = []
    for t in tokens:
        t = t.replace('"', '')
        if t:
            safe.append('"%s"' % t)
    return " OR ".join(safe)


def encode_phrase(tokens):
    """把连续 token 组成 FTS5 短语查询：'"离线 索引 示例"'。

    因为建索引时 bigram 是连续写入的，短语查询等价于"原文连续子串"，
    精度远高于逐词 OR。
    """
    toks = [t.replace('"', '') for t in tokens if t]
    if not toks:
        return ""
    return '"%s"' % " ".join(toks)


# ---------------------------------------------------------------- 工具

def read_bytes(path):
    try:
        return Path(path).read_bytes()
    except Exception:
        return b""


def read_text(path, max_bytes):
    """按多种编码尝试解码，兼容 GBK/GB18030 的 TXT 文集。"""
    try:
        data = Path(path).read_bytes()[:max_bytes]
    except Exception:
        return ""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "big5", "latin-1"):
        try:
            return data.decode(enc)
        except Exception:
            continue
    return data.decode("utf-8", "replace")


def sample_body(data, limit_kb):
    """对超大文件做采样：取头部 + 尾部 + 等距中段。

    全文索引 735MB 的 TXT 文集会把倒排索引撑到 GB 级，而倒排索引体积
    与 token 总数成正比。这里按固定字节预算取样，覆盖面广但体积可控。
    """
    limit = limit_kb * 1024
    if len(data) <= limit:
        return data
    head = int(limit * 0.45)
    tail = int(limit * 0.15)
    mid_budget = limit - head - tail
    mid_span = len(data) - head - tail
    if mid_span <= 0:
        return data[:head] + data[-tail:]
    chunks = 12
    step = max(mid_span // chunks, 1)
    per = max(mid_budget // chunks, 1)
    parts = [data[:head]]
    for i in range(chunks):
        off = head + i * step
        if off >= len(data):
            break
        parts.append(data[off:off + per])
    parts.append(data[-tail:])
    return b"\n".join(parts)


def human(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024:
            return "%.1f%s" % (n, unit)
        n /= 1024.0
    return "%.1fTB" % n


def is_idle(minutes):
    """用 GetLastInputInfo 判断用户空闲时长（分钟）。失败则视为不空闲。"""
    try:
        class LASTINPUTINFO(ctypes.Structure):
            _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_ulong)]

        lii = LASTINPUTINFO()
        lii.cbSize = ctypes.sizeof(LASTINPUTINFO)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(lii)):
            return False
        idle_ms = ctypes.windll.kernel32.GetTickCount() - lii.dwTime
        return (idle_ms / 60000.0) >= minutes
    except Exception:
        return False


def log(msg):
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    line = "[%s] %s\n" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg)
    with open(LOG_DIR / ("gitup-%s.log" % time.strftime("%Y%m")), "a", encoding="utf-8") as f:
        f.write(line)
    print(line, end="", file=sys.stderr)


# ---------------------------------------------------------------- 配置

DEFAULT_CONFIG = {
    "db": str(DB_PATH),
    "roots": [
        {
            "path": r"D:\你的数据目录",
            "mode": "full",
            "include": ["*.py", "*.json", "*.md", "*.txt", "*.csv", "*.html"],
            "exclude": ["__pycache__", "*.bak-*", "*.log"],
            "max_mb": 3,
        },
        {
            "path": r"D:\你的工作目录",
            "mode": "full",
            "include": ["*.md", "*.txt", "*.py", "*.csv", "*.html"],
            "exclude": ["node_modules", "__pycache__", ".git", "tool-results", "logs"],
            "max_mb": 2,
        },
        {
            "path": r"D:\你的技能目录",
            "mode": "full",
            "include": ["*.md", "*.txt", "*.py", "*.json"],
            "exclude": [],
            "max_mb": 2,
        },
        {
            "path": r"D:\你的文集目录",
            "mode": "full",
            "include": ["*.txt", "*.md"],
            "exclude": ["_原编码备份"],
            "max_mb": 6,
        },
        {
            "path": r"D:\你的照片目录",
            "mode": "dir",
            "include": [],
            "exclude": [],
            "max_mb": 0,
        },
    ],
}


def load_config():
    if CONFIG_PATH.exists():
        try:
            return json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        except Exception:
            pass
    return DEFAULT_CONFIG


def save_config(cfg):
    CONFIG_PATH.write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def match_name(name, patterns):
    import fnmatch
    for p in patterns:
        if fnmatch.fnmatch(name, p):
            return True
    return False


# ---------------------------------------------------------------- 数据库

def connect(cfg):
    db = cfg.get("db") or str(DB_PATH)
    Path(db).parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(db, timeout=30)
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("PRAGMA synchronous=NORMAL")
    con.execute(
        """CREATE TABLE IF NOT EXISTS files(
             id INTEGER PRIMARY KEY,
             path TEXT UNIQUE,
             root TEXT,
             mode TEXT,
             size INTEGER,
             mtime REAL,
             lines INTEGER,
             indexed_at REAL
           )"""
    )
    con.execute("CREATE INDEX IF NOT EXISTS idx_files_root ON files(root)")
    con.execute(
        """CREATE VIRTUAL TABLE IF NOT EXISTS fts USING fts5(
             path_tok, body_tok, content='', contentless_delete=1,
             tokenize='unicode61'
           )"""
    )
    con.execute(
        """CREATE TABLE IF NOT EXISTS dirs(
             path TEXT PRIMARY KEY,
             parent TEXT,
             nfiles INTEGER,
             bytes INTEGER,
             indexed_at REAL
           )"""
    )
    con.execute("CREATE INDEX IF NOT EXISTS idx_dirs_parent ON dirs(parent)")
    return con


# ---------------------------------------------------------------- 索引

def walk_files(root_cfg):
    root = Path(root_cfg["path"])
    if not root.exists():
        return
    inc = root_cfg.get("include") or []
    exc = root_cfg.get("exclude") or []
    skip_dirs = {"node_modules", "__pycache__", ".git", ".svn", "tool-results", "logs"}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in skip_dirs]
        for fn in filenames:
            if inc and not match_name(fn, inc):
                continue
            if exc and match_name(fn, exc):
                continue
            yield Path(dirpath) / fn


def cmd_index(args):
    cfg = load_config()
    if args.idle is not None:
        if not is_idle(args.idle):
            log("用户处于活跃状态，跳过本次索引（idle>=%s 分钟才运行）" % args.idle)
            return 0
        log("检测到空闲 >= %s 分钟，开始索引" % args.idle)

    con = connect(cfg)
    cur = con.cursor()
    cur.execute("SELECT path, mtime, size FROM files")
    known = {r[0]: (r[1], r[2]) for r in cur.fetchall()}

    stats = {"scanned": 0, "indexed": 0, "skipped": 0, "removed": 0, "dirs": 0}
    seen = set()

    for root_cfg in cfg.get("roots", []):
        root = root_cfg["path"]
        mode = root_cfg.get("mode", "full")
        max_bytes = int(root_cfg.get("max_mb", 3)) * 1024 * 1024

        if mode == "dir":
            n = 0
            for dirpath, dirnames, filenames in os.walk(root):
                try:
                    b = sum((Path(dirpath) / f).stat().st_size for f in filenames[:2000])
                except Exception:
                    b = 0
                cur.execute(
                    "INSERT OR REPLACE INTO dirs(path,parent,nfiles,bytes,indexed_at) "
                    "VALUES(?,?,?,?,?)",
                    (dirpath, os.path.dirname(dirpath), len(filenames), b, time.time()),
                )
                n += 1
                stats["dirs"] += 1
            log("目录册 %s：%d 个目录" % (root, n))
            continue

        for fp in walk_files(root_cfg):
            stats["scanned"] += 1
            sp = str(fp)
            seen.add(sp)
            try:
                st = fp.stat()
            except Exception:
                continue
            if mode == "path":
                prev = known.get(sp)
                if prev and abs(prev[0] - st.st_mtime) < 1e-6 and prev[1] == st.st_size:
                    stats["skipped"] += 1
                    continue
                body = ""
                lines = 0
            else:
                prev = known.get(sp)
                if prev and abs(prev[0] - st.st_mtime) < 1e-6 and prev[1] == st.st_size:
                    stats["skipped"] += 1
                    continue
                limit_kb = int(root_cfg.get("sample_kb", max_bytes // 1024))
                raw = read_bytes(fp)
                if len(raw) > max_bytes * 4 and etxt is None:
                    stats["skipped"] += 1
                    continue
                if etxt is not None:
                    # 零依赖提取：纯文本多编码解码 + docx/xlsx/pptx/odt/pdf 正文
                    ext = fp.suffix.lower()
                    doclike = ext in (".docx", ".xlsx", ".pptx", ".odt", ".pdf")
                    if not doclike and len(raw) > max_bytes:
                        stats["skipped"] += 1
                        continue
                    body, status = etxt.extract(fp, raw)
                    if status.startswith("error") or status == "binary":
                        stats.setdefault("binary", 0)
                        stats["binary"] += 1
                    elif doclike and status in ("docx", "xlsx", "pptx", "odt", "pdf"):
                        stats.setdefault("docs", 0)
                        stats["docs"] += 1
                    body = sample_body(body.encode("utf-8", "replace"), limit_kb).decode("utf-8", "replace")
                else:
                    if len(raw) > max_bytes:
                        stats["skipped"] += 1
                        continue
                    body = sample_body(raw, limit_kb).decode("utf-8", "replace")
                lines = body.count("\n") + 1

            cur.execute("DELETE FROM fts WHERE rowid = (SELECT id FROM files WHERE path=?)", (sp,))
            cur.execute("DELETE FROM files WHERE path=?", (sp,))
            cur.execute(
                "INSERT INTO files(path,root,mode,size,mtime,lines,indexed_at) "
                "VALUES(?,?,?,?,?,?,?)",
                (sp, root, mode, st.st_size, st.st_mtime, lines, time.time()),
            )
            fid = cur.lastrowid
            ptok = " ".join(tokenize(fp.name + " " + str(fp.parent)))
            btok = " ".join(tokenize(body))
            cur.execute(
                "INSERT INTO fts(rowid, path_tok, body_tok) VALUES(?,?,?)", (fid, ptok, btok)
            )
            stats["indexed"] += 1

    # 清理已删除的文件
    for sp in list(known.keys()):
        if sp not in seen:
            cur.execute("DELETE FROM fts WHERE rowid=(SELECT id FROM files WHERE path=?)", (sp,))
            cur.execute("DELETE FROM files WHERE path=?", (sp,))
            stats["removed"] += 1

    con.commit()
    con.close()
    log(
        "索引完成：扫描 %(scanned)d 新增/更新 %(indexed)d 跳过 %(skipped)d "
        "清理 %(removed)d 目录 %(dirs)d" % stats
    )
    print(json.dumps(stats, ensure_ascii=False))
    return 0


# ---------------------------------------------------------------- 检索

def query_terms(text):
    """从自然语言中抽出有检索价值的词。

    先切出 CJK 连续段与 ASCII 词，再用停用词表过滤掉无意义的
    高频词；剩余部分作为检索词。
    """
    STOP = set(
        "的 了 是 在 我 有 和 就 不 人 都 一 一个 上 也 很 到 说 要 去 你 会 着 没有 "
        "看 好 自己 这 那 什么 怎么 如何 可以 需要 我们 你们 他们 帮 帮我 请 一下 "
        "然后 因为 所以 但是 如果 这个 那个 已经 现在 还是 或者 以及 一些 出来 "
        "文件 目录 路径 读取 写入 修改 删除 创建 检查 确认 添加 添加个 做个 做一".split()
    )
    terms = []
    for m in ASCII_WORD_RE.finditer(text):
        terms.append(m.group().lower())
    for m in re.finditer(r'[\u4e00-\u9fff]{2,}', text):
        seg = m.group()
        i = 0
        while i < len(seg):
            for size in (4, 3, 2):
                piece = seg[i:i + size]
                if len(piece) == size and piece not in STOP:
                    terms.append(piece)
                    break
            i += 1
    return [t for t in dict.fromkeys(terms) if t not in STOP]


# 中文里最具辨识度的专有名词往往是 2-4 字连续片段。
# 先尝试"整段短语"匹配（高精度），失败再逐级降级到 AND / OR。
PHRASE_STOP = set(
    "的 了 是 在 我 有 和 就 不 人 都 一 个 上 也 很 到 说 要 去 你 会 着 没 看 好 "
    "自己 这 那 什么 怎么 如何 可以 需要 我们 你们 他们 帮 请 一下 然后 因为 所以 "
    "但是 如果 这个 那个 已经 现在 还是 或者 以及 一些 出来 之前 帮我 请问 麻烦 "
    "找 查找 搜索 看看 有没有 是不是 在哪 哪里 什么 哪些 文件 目录 路径 代码 "
    "脚本 地方 记得 一下 写的 写过的 那个 这个 帮 我 的 一下 试试".split()
)


def extract_phrases(text):
    """从自然语言里抽出候选短语，按信息量从高到低排序。

    "本地离线全文索引的配置方法"
      -> ['本地离线全文索引的配置', '离线全文索引的配置', ..., '方法']
    长 CJK 连续段用滑窗切 n-gram（3~8 字），因为语料里的术语
    （"离线全文索引"）往往嵌在长句中间，不设滑窗就会被整段丢弃。
    """
    phrases = []
    for m in re.finditer(r'[\u4e00-\u9fff]{2,}', text):
        seg = m.group()
        parts = re.split(r'[%s]' % "|".join(map(re.escape, PHRASE_STOP)), seg)
        for p in parts:
            p = p.strip()
            if not p:
                continue
            if 2 <= len(p) <= 8:
                phrases.append(p)
            elif len(p) > 8:
                # 滑窗 n-gram：长片段往往内含真正的术语
                for size in (8, 7, 6, 5, 4):
                    for i in range(len(p) - size + 1):
                        phrases.append(p[i:i + size])
        if 2 <= len(seg) <= 12:
            phrases.append(seg)
    for m in ASCII_WORD_RE.finditer(text):
        phrases.append(m.group().lower())
    seen = set()
    out = []
    for p in phrases:
        if p and p not in seen:
            seen.add(p)
            out.append(p)
    # 通用词降权到末尾；其余按长度降序（长短语区分度高）
    generic = set("公式 文件 脚本 代码 目录 路径 地方 哪里 哪些 东西 资料 内容 "
                  "结果 时候 问题 情况 东西 做法 方法 方式 东西".split())
    out.sort(key=lambda x: (1 if x in generic else 0, -len(x)))
    return out[:40]


def match_phrase(con, phrase, limit=30, strict=False):
    """三级降级检索：精确短语 -> AND 组合 -> OR 组合。

    strict=True 时只做精确短语匹配（原文连续子串），精度最高。
    返回 (rowid 列表, 命中方式)。
    """
    toks = tokenize(phrase)
    if not toks:
        return [], "none"

    # 1) 精确短语（连续 bigram，等价原文连续子串）
    q = encode_phrase(toks)
    try:
        rows = con.execute(
            "SELECT rowid, bm25(fts,1.0,3.0) s FROM fts WHERE fts MATCH ? "
            "ORDER BY s LIMIT ?", (q, limit)).fetchall()
        if rows:
            return [r[0] for r in rows], "phrase"
    except sqlite3.Error:
        pass

    if strict:
        return [], "none"

    # 2) AND 组合（所有 bigram 都要出现）
    if len(toks) > 1:
        q = " AND ".join('"%s"' % t.replace('"', '') for t in toks)
        try:
            rows = con.execute(
                "SELECT rowid, bm25(fts,1.0,3.0) s FROM fts WHERE fts MATCH ? "
                "ORDER BY s LIMIT ?", (q, limit)).fetchall()
            if rows:
                return [r[0] for r in rows], "and"
        except sqlite3.Error:
            pass

    # 3) OR 组合
    q = encode_query(toks)
    try:
        rows = con.execute(
            "SELECT rowid, bm25(fts,1.0,3.0) s FROM fts WHERE fts MATCH ? "
            "ORDER BY s LIMIT ?", (q, limit)).fetchall()
        return [r[0] for r in rows], "or"
    except sqlite3.Error:
        return [], "none"


def locate(path, terms, max_hits=3):
    """在文件里定位命中行，返回 [(行号, 摘要)]。"""
    try:
        p = Path(path)
        if p.stat().st_size > 8 * 1024 * 1024:
            return []
        text = read_text(p, 8 * 1024 * 1024)
    except Exception:
        return []
    hits = []
    for i, line in enumerate(text.splitlines(), 1):
        low = line.lower()
        score = 0
        for t in terms:
            if len(t) <= 3 and t in low:
                score += len(t)
            elif len(t) > 3 and t[:3] in low:
                score += 1
        if score:
            snippet = line.strip()
            if len(snippet) > 160:
                snippet = snippet[:160] + "..."
            hits.append((i, snippet, score))
            if len(hits) >= max_hits:
                break
    return hits


def cmd_search(args):
    cfg = load_config()
    con = connect(cfg)
    cur = con.cursor()
    q = args.query.strip()
    phrases = extract_phrases(q)
    if not phrases:
        phrases = [q]
    terms = query_terms(q) or tokenize(q)

    hits = []
    seen = set()
    modes = []
    # 第一阶段：所有短语先跑严格短语匹配（原文连续子串），精度最高
    strict_hits = []
    for ph in phrases:
        ids, mode = match_phrase(con, ph, limit=max(args.limit * 3, 20), strict=True)
        if not ids:
            continue
        modes.append("%s:%s" % (ph, mode))
        for rid in ids:
            if rid not in seen:
                seen.add(rid)
                strict_hits.append((rid, ph))
        if len(strict_hits) >= args.limit:
            break

    # 第二阶段：严格匹配不够时才降级（AND / OR）
    used = strict_hits
    if len(strict_hits) < args.limit:
        for ph in phrases:
            if len(used) >= args.limit:
                break
            ids, mode = match_phrase(con, ph, limit=max(args.limit * 2, 10), strict=False)
            if not ids:
                continue
            modes.append("%s:%s(降级)" % (ph, mode))
            for rid in ids:
                if rid not in seen:
                    seen.add(rid)
                    used.append((rid, ph))
            if len(used) >= args.limit:
                break

    for rid, ph in used[: args.limit]:
        row = cur.execute(
            "SELECT path, root, lines FROM files WHERE id=?", (rid,)).fetchone()
        if not row:
            continue
        path, root, lines = row
        loc = locate(path, terms or [ph])
        hits.append({
            "path": path,
            "root": root,
            "lines": lines,
            "hits": [{"line": n, "text": t} for n, t, _ in loc],
        })

    # 目录目录册命中（素材库）
    for r in cfg.get("roots", []):
        if r.get("mode") != "dir":
            continue
        for t in terms:
            if len(t) < 2:
                continue
            try:
                drows = cur.execute(
                    "SELECT path, nfiles, bytes FROM dirs WHERE path LIKE ? LIMIT 10",
                    ("%" + t + "%",),
                ).fetchall()
            except sqlite3.Error:
                drows = []
            for dp, nf, by in drows:
                hits.append({
                    "path": dp,
                    "root": r["path"],
                    "lines": nf,
                    "dir": True,
                    "hits": [{"line": 0, "text": "目录 %s 个文件 / %s" % (nf, human(by))}],
                })
            break
    con.close()

    if args.json:
        print(json.dumps({"query": q, "phrases": phrases, "modes": modes,
                          "hits": hits}, ensure_ascii=False, indent=2))
    else:
        print("查询: %s" % q)
        if modes:
            print("策略: %s" % " | ".join(modes))
        if not hits:
            print("  (无命中)")
        for h in hits[: args.limit]:
            tag = " [目录]" if h.get("dir") else ""
            print("\n%s%s" % (h["path"], tag))
            for hh in h["hits"]:
                if hh["line"]:
                    print("  L%-6d %s" % (hh["line"], hh["text"]))
                else:
                    print("  %s" % hh["text"])
    return 0


def cmd_dirs(args):
    cfg = load_config()
    con = connect(cfg)
    cur = con.cursor()
    rows = cur.execute(
        "SELECT path, nfiles, bytes FROM dirs WHERE path LIKE ? ORDER BY nfiles DESC LIMIT 100",
        ("%" + args.query + "%",),
    ).fetchall()
    con.close()
    print("目录匹配 %r：%d 条" % (args.query, len(rows)))
    for p, nf, by in rows:
        print("  %-70s %6d 文件  %s" % (p, nf, human(by)))
    return 0


def cmd_status(args):
    cfg = load_config()
    con = connect(cfg)
    cur = con.cursor()
    nf = cur.execute("SELECT COUNT(*) FROM files").fetchone()[0]
    nb = cur.execute("SELECT SUM(size) FROM files").fetchone()[0] or 0
    nd = cur.execute("SELECT COUNT(*) FROM dirs").fetchone()[0]
    print("索引库 : %s" % cfg.get("db"))
    print("文件数 : %d" % nf)
    print("原大小 : %s" % human(nb))
    print("目录数 : %d" % nd)
    try:
        dbm = os.path.getsize(cfg.get("db"))
        print("索引体积: %s" % human(dbm))
    except Exception:
        pass
    print("\n按根目录:")
    for r in cur.execute("SELECT root, mode, COUNT(*) FROM files GROUP BY root, mode").fetchall():
        print("  %-55s %-6s %6d" % (r[0], r[1], r[2]))
    con.close()
    return 0


def cmd_rebuild(args):
    cfg = load_config()
    db = cfg.get("db") or str(DB_PATH)
    for suffix in ("", "-wal", "-shm"):
        p = Path(db + suffix)
        if p.exists():
            p.unlink()
    log("索引库已清空，开始重建")
    return cmd_index(argparse.Namespace(idle=None, config=None))


# ---------------------------------------------------------------- hook 支撑

def hook_context(prompt, limit=5, budget_chars=1600):
    """给 UserPromptSubmit hook 用：返回可直接注入的紧凑文本。

    只返回路径 + 行号 + 一行摘要，避免把大段文件内容塞进上下文。
    """
    phrases = extract_phrases(prompt)
    if not phrases:
        return ""
    cfg = load_config()
    try:
        con = connect(cfg)
    except Exception:
        return ""
    cur = con.cursor()
    out = []
    seen = set()
    # 严格短语优先，不够再降级
    for strict in (True, False):
        for ph in phrases:
            if len(out) >= limit:
                break
            ids, mode = match_phrase(con, ph, limit=6, strict=strict)
            if not ids:
                continue
            for rid in ids:
                if len(out) >= limit:
                    break
                if rid in seen:
                    continue
                row = cur.execute(
                    "SELECT path, lines FROM files WHERE id=?", (rid,)).fetchone()
                if not row:
                    continue
                seen.add(rid)
                path, lines = row
                loc = locate(path, [ph], max_hits=2)
                snippets = "; ".join("L%d %s" % (n, x[:80]) for n, x, _ in loc)
                out.append((path, lines or 0, snippets))
        if len(out) >= limit:
            break
    con.close()
    if not out:
        return ""
    lines_out = ["[本地索引 gitup] 命中 %d 处相关文件（离线索引，已标注行号，可直接跳转读取）：" % len(out)]
    for path, nlines, snip in out:
        lines_out.append("- %s  (%d 行)  %s" % (path, nlines, snip))
    text = "\n".join(lines_out)
    if len(text) > budget_chars:
        text = text[:budget_chars] + " …(截断)"
    return text


def hook_github(prompt, limit=6, budget_chars=1400):
    """识别"找开源软件"类意图，直接从 GitHub 本地元数据里查。

    命中时返回精简的软件清单（名称/星标/许可/简介/链接），
    省掉联网搜索与读网页的 token 消耗。

    关键难点：中文功能名词会被切碎（"字幕编辑器" -> 字幕/辑器），
    单个碎片容易命中噪声。所以这里做两件事：
      1. 以"功能词 + 品类词"组合匹配（如 字幕 + 编辑器），要求共同出现；
      2. 用 top 相关项目的共现词反查，过滤掉只在单一碎片上偶然命中的噪声。
    """
    # 意图判定：必须出现"开源/替代/GitHub"类信号
    intent_markers = ("开源", "替代", "github", "免费软件", "有没有什么")
    low = prompt.lower()
    if not any(k in low for k in intent_markers):
        return ""

    gh_json = Path(os.environ.get("GITUP_GITHUB_JSON")
                   or (HOME.parent / "索引数据" / "github_repos.json"))
    if not gh_json.exists():
        return ""
    try:
        data = json.loads(gh_json.read_text(encoding="utf-8"))
    except Exception:
        return ""

    # 品类词表：出现这些词说明项目属于该品类
    CATEGORY_WORDS = [
        "字幕", "编辑器", "播放器", "压缩", "解压", "截图", "录屏",
        "转换", "转码", "剪辑", "下载", "传输", "同步", "备份", "分区",
        "笔记", "待办", "密码", "加密", "防火墙", "监控", "扫描",
        "数据库", "图表", "终端", "搜索", "pdf", "markdown",
        "大模型", "推理", "语音", "识别", "绘图", "ocr",
    ]
    # 功能修饰词：用户真正想找的东西（"字幕编辑器"里的"字幕"）
    # 注意：不要放"文件""软件""通用"这类过宽的词，会让任意项目都命中
    FEATURE_WORDS = [
        "字幕", "截图", "录屏", "视频", "音频", "图片", "图像", "照片",
        "音乐", "文档", "pdf", "压缩", "解压", "归档", "笔记", "待办",
        "密码", "加密", "防火墙", "监控", "扫描", "下载", "传输", "同步",
        "备份", "分区", "磁盘", "数据库", "图表", "终端", "命令行",
        "大模型", "推理", "语音", "识别", "绘图", "ocr", "播放器",
    ]

    # 提取中文功能词（2-6 字连续段，不切碎）
    raw_cn = re.findall(r'[\u4e00-\u9fff]{2,}', prompt)
    noise = set("开源 替代 有没有 什么 软件 工具 github 上 的 吗 呢 推荐 找 "
                "可以用 哪些 一个 时候 我 想 要 能 这 那 个 些 好 用 有 会".split())
    cn_terms = []
    for seg in raw_cn:
        for piece in re.split(r'[%s]' % "|".join(map(re.escape, noise)), seg):
            piece = piece.strip()
            if 2 <= len(piece) <= 6 and piece not in noise:
                cn_terms.append(piece)
    ascii_terms = [m.group().lower() for m in ASCII_WORD_RE.finditer(prompt)]

    # 功能词（用户在找什么）
    features = [w for w in FEATURE_WORDS if w in prompt]
    # 品类词（在什么类别里找）
    cats = [w for w in CATEGORY_WORDS if w in prompt]
    # 精确词组（用户原话里的完整功能名，如 "字幕编辑器"）
    exact = [t for t in cn_terms if t in prompt]

    if not (features or cats or ascii_terms):
        return ""

    repos = data.get("repos", [])
    scored = []
    for r in repos:
        name = (r.get("name") or "").lower()
        desc = (r.get("description") or "").lower()
        cat = (r.get("category") or "").lower()
        topics = " ".join(r.get("topics") or []).lower()
        hay = " ".join([name, desc, cat, topics])
        score = 0
        strong = 0

        # 1) 英文等价映射：中文功能词 -> 常见英文/形态关键词
        EN_EQUIV = {
            "字幕": ["subtitle", "srt", "vtt", "caption"],
            "截图": ["screenshot", "capture", "screengrab", "shot"],
            "录屏": ["screen record", "recorder", "screenrec"],
            "视频": ["video", "movie", "clip"],
            "音频": ["audio", "sound", "music"],
            "图片": ["image", "photo", "picture"],
            "图像": ["image", "photo", "picture", "opencv"],
            "照片": ["photo", "image", "gallery"],
            "压缩": ["compress", "compressor", "archive", "zip", "7z"],
            "解压": ["extract", "unrar", "archive", "decompress"],
            "归档": ["archive", "archiv"],
            "笔记": ["note", "memo", "notetaking", "journal"],
            "待办": ["todo", "task", "checklist"],
            "密码": ["password", "passwd", "vault", "credential"],
            "加密": ["encrypt", "cipher", "crypt"],
            "防火墙": ["firewall"],
            "监控": ["monitor", "sniff", "capture traffic"],
            "扫描": ["scanner", "scan"],
            "下载": ["download", "downloader", "aria2"],
            "传输": ["transfer", "file transfer", "localsend", "send files"],
            "同步": ["sync", "synchroniz", "syncthing"],
            "备份": ["backup", "restore"],
            "分区": ["partition", "disk"],
            "磁盘": ["disk", "partition"],
            "数据库": ["database", "sql", "db", "sqlite", "postgres"],
            "图表": ["chart", "graph", "plot", "visualiz"],
            "终端": ["terminal", "console", "shell", "pty"],
            "命令行": ["cli", "command line", "shell", "tui"],
            "大模型": ["llm", "gpt", "model", "llama", "mistral"],
            "推理": ["inference", "inferencing", "serve", "runtime"],
            "语音": ["speech", "voice", "tts", "stt"],
            "识别": ["recognition", "ocr", "asr", "detect"],
            "绘图": ["draw", "paint", "image gen", "diffusion"],
            "ocr": ["ocr"],
            "播放器": ["player", "playback"],
            "编辑器": ["editor", "edit"],
            "转换": ["convert", "converter", "transcode", "transform"],
            "转码": ["transcod", "encode"],
            "剪辑": ["edit", "editor", "cut"],
            "搜索": ["search", "find", "grep"],
            "pdf": ["pdf"],
            "markdown": ["markdown"],
        }

        def has_kw(words, target):
            """关键词匹配，严格按词边界。

            绝不能用裸子串判断：'sync' 是 'asynchronous' 的子串，
            用子串会把所有 async 项目误判成"同步"工具。
            """
            for k in EN_EQUIV.get(target, []):
                if re.search(r'\b%s' % re.escape(k), name + " " + desc[:100]):
                    return True
            return False

        # 2) 功能词与品类词的"共现"判定 —— 真正相关的项目两者通常同时出现
        f_zh = [w for w in features if w in prompt]
        cat_zh = [w for w in cats if w in prompt]
        for f in f_zh:
            # 邻近约束：功能词必须在项目名中，或在描述的前 100 字符内
            # （否则长描述里凑巧出现的泛词会让"词库/问答集"类仓库全面误命中）
            near = (f.lower() in name) or (f.lower() in desc[:100])
            en_hit = has_kw(None, f)
            if near:
                score += 4
                strong += 1
            elif en_hit:
                score += 3
                strong += 1
            elif f.lower() in topics:
                score += 1
        for c in cat_zh:
            zh_hit = c.lower() in hay
            en_hit = any(k in hay for k in EN_EQUIV.get(c, []))
            if zh_hit or en_hit:
                score += 1
        # 3) 品类词必须在项目名或描述里出现（不在 topics 里凑数）
        for c in cat_zh:
            # 品类词必须出现在项目名或描述"开头段"（前 60 字 = 项目真实主语位置）
            # topics 与描述中段的泛词容易让"词库/问答集"类仓库误命中
            if c.lower() in name or c.lower() in desc[:60]:
                score += 4
                strong += 1
            elif has_kw(None, c):
                score += 3
                strong += 1
        # 4) 精确词组命中（最强信号）—— 只认项目名/描述前段
        for t in exact:
            if t.lower() in name or t.lower() in desc[:100]:
                score += 8
                strong += 2
        # 5) 英文型号名命中
        for t in ascii_terms:
            if t in hay:
                score += 8
                strong += 2

        # 只有 1 个弱信号的项目基本是噪声
        if strong >= 2:
            score += 2
        # 描述为空/极短的仓库（多为泛用列表类）降权
        if len(desc) < 30:
            score -= 3
        # 硬排除：项目名 + 描述前段都不含任何功能/品类词的，
        # 说明它根本不是该品类的东西（长描述中段蹭词的一律不要）
        head = (name + " " + desc[:100]).lower()
        head_has = any(w.lower() in head for w in f_zh + cat_zh)
        if not head_has:
            for w in f_zh + cat_zh:
                if has_kw(None, w):
                    head_has = True
                    break
        if not head_has:
            continue
        if score > 0:
            scored.append((score, r.get("stars", 0), r))

    if not scored:
        return ""
    # star 只作次级排序权重：log 压缩，避免高星项目挤掉精准匹配
    scored.sort(key=lambda x: (-x[0], -x[1]))

    top_score = scored[0][0]
    if top_score < 6:
        return ""
    scored = [s for s in scored if s[0] >= max(6, top_score - 4)]

    lines = ["[GitHub 开源软件索引] 命中 %d 个相关项目（本地离线索引，无需联网搜索）："
             % min(len(scored), limit)]
    for _s, _st, r in scored[:limit]:
        lines.append(
            "- %s ★%s | %s | %s" % (
                r.get("full_name"), format(r.get("stars", 0), ","),
                r.get("license_name") or "许可未声明",
                (r.get("description") or "")[:88]))
        lines.append("  %s" % r.get("url", ""))
    text = "\n".join(lines)
    if len(text) > budget_chars:
        text = text[:budget_chars] + " …(截断)"
    return text


def main():
    ap = argparse.ArgumentParser(description="gitup 本地离线全文索引引擎")
    sub = ap.add_subparsers(dest="cmd")

    p = sub.add_parser("index", help="建立/更新索引")
    p.add_argument("--idle", type=int, default=None, help="仅当空闲 N 分钟才运行")

    p = sub.add_parser("search", help="全文检索")
    p.add_argument("query")
    p.add_argument("--limit", type=int, default=8)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("dirs", help="目录目录册检索")
    p.add_argument("query")

    sub.add_parser("status", help="索引统计")
    sub.add_parser("rebuild", help="推倒重建")
    p = sub.add_parser("hook", help="供 hook 调用：输出 additionalContext")
    p.add_argument("--stdin", action="store_true")

    args = ap.parse_args()
    if not args.cmd:
        ap.print_help()
        return 1

    if args.cmd == "index":
        return cmd_index(args)
    if args.cmd == "search":
        return cmd_search(args)
    if args.cmd == "dirs":
        return cmd_dirs(args)
    if args.cmd == "status":
        return cmd_status(args)
    if args.cmd == "rebuild":
        return cmd_rebuild(args)
    if args.cmd == "hook":
        payload = json.loads(sys.stdin.read() or "{}")
        prompt = payload.get("prompt", "")
        # GitHub 开源软件意图优先（更具体的场景先给出）
        ctx = hook_github(prompt)
        if not ctx:
            ctx = hook_context(prompt)
        print(json.dumps(
            {"continue": True,
             "hookSpecificOutput": {"hookEventName": "UserPromptSubmit",
                                    "additionalContext": ctx}},
            ensure_ascii=False))
        return 0
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as e:  # 永不因索引失败而阻断会话
        log("致命错误: %r" % (e,))
        sys.exit(0)
