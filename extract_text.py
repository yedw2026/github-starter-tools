#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""零第三方依赖的文档正文提取（供 gitup 全文索引调用）。

支持：
  - 纯文本：txt / md / csv / json / log / ini / cfg / py / js / css / xml / …（多编码解码）
  - html / htm：去标签留文字
  - docx：zip + word/document.xml（w:t / w:p）
  - xlsx：zip + sharedStrings.xml + worksheets/sheet*.xml
  - pptx：zip + ppt/slides/slide*.xml（a:t）
  - odt：zip + content.xml（text:p / text:h）
  - pdf：标准库 zlib 解压 FlateDecode 流，提取 Tj / TJ 文本，尽力解析 ToUnicode CMap

说明：
  - 扫描件（图片型）PDF、老版二进制 .doc/.xls、加密文档无法提取正文，
    返回空串并给出状态，索引仍记录路径（不报错、不中断）。
  - 本模块只依赖 Python 标准库：re / zlib / zipfile / xml.etree.ElementTree。
"""
import re
import zlib
import zipfile
from pathlib import Path
import xml.etree.ElementTree as ET

# 纯文本扩展名（直接按编码解码）
PLAIN_EXT = {
    ".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl", ".log",
    ".ini", ".cfg", ".conf", ".toml", ".yaml", ".yml", ".xml", ".rst",
    ".py", ".js", ".ts", ".css", ".html", ".htm", ".sql", ".sh", ".bat",
    ".ps1", ".c", ".h", ".cpp", ".java", ".go", ".rs", ".php", ".rb",
    ".asm", ".s", ".v", ".sv", ".tex", ".bib", ".srt", ".vtt", ".properties",
}
# 可提取正文的办公/文档格式
DOC_EXT = {".docx", ".xlsx", ".pptx", ".odt", ".pdf"}
# 已知但本模块无法提取正文的二进制格式
KNOWN_BINARY = {".doc", ".xls", ".ppt", ".rtf", ".odp", ".ods", ".epub", ".mobi"}

MAX_TEXT = 8 * 1024 * 1024  # 单文件正文上限 8MB


def decode_bytes(data):
    """按多种编码尝试解码，兼容 GBK/GB18030 的中文旧文件。"""
    for enc in ("utf-8-sig", "utf-8", "gb18030", "big5", "latin-1"):
        try:
            return data.decode(enc)
        except Exception:
            continue
    return data.decode("utf-8", "replace")


def _html_text(s):
    s = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", s)
    s = re.sub(r"(?s)<[^>]+>", " ", s)
    for a, b in (("&nbsp;", " "), ("&lt;", "<"), ("&gt;", ">"),
                 ("&amp;", "&"), ("&quot;", '"'), ("&#39;", "'")):
        s = s.replace(a, b)
    s = re.sub(r"&#(\d+);", lambda m: chr(int(m.group(1))), s)
    return re.sub(r"[ \t]+", " ", s)


def _zip_xml(z, name):
    try:
        return ET.fromstring(z.read(name))
    except Exception:
        return None


def _docx(z):
    root = _zip_xml(z, "word/document.xml")
    if root is None:
        return ""
    ns = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"
    out = []
    for p in root.iter(ns + "p"):
        texts = [t.text or "" for t in p.iter(ns + "t")]
        line = "".join(texts).strip()
        if line:
            out.append(line)
    return "\n".join(out)


def _xlsx(z):
    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    strings = []
    ss = _zip_xml(z, "xl/sharedStrings.xml")
    if ss is not None:
        for si in ss.iter(ns + "si"):
            strings.append("".join(t.text or "" for t in si.iter(ns + "t")))
    out = []
    for name in sorted(z.namelist()):
        if not re.match(r"xl/worksheets/sheet\d+\.xml$", name):
            continue
        root = _zip_xml(z, name)
        if root is None:
            continue
        for row in root.iter(ns + "row"):
            cells = []
            for c in row.iter(ns + "c"):
                t = c.get("t")
                v = next((x.text or "" for x in c.iter(ns + "v")), "")
                if t == "s" and v.isdigit():
                    idx = int(v)
                    v = strings[idx] if idx < len(strings) else ""
                elif t == "inlineStr":
                    v = "".join(x.text or "" for x in c.iter(ns + "t"))
                if v:
                    cells.append(v)
            if cells:
                out.append(" | ".join(cells))
    return "\n".join(out)


def _pptx(z):
    ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
    out = []
    for name in sorted(z.namelist()):
        if not re.match(r"ppt/slides/slide\d+\.xml$", name):
            continue
        root = _zip_xml(z, name)
        if root is None:
            continue
        for p in root.iter(ns + "p"):
            line = "".join(t.text or "" for t in p.iter(ns + "t")).strip()
            if line:
                out.append(line)
    return "\n".join(out)


def _odt(z):
    ns = "{urn:oasis:names:tc:opendocument:xmlns:text:1.0}"
    root = _zip_xml(z, "content.xml")
    if root is None:
        return ""
    out = []
    for tag in (ns + "p", ns + "h"):
        for el in root.iter(tag):
            line = "".join(el.itertext()).strip()
            if line:
                out.append(line)
    return "\n".join(out)


def _pdf_tounicode(font_streams):
    """尽力解析 ToUnicode CMap，返回 {字码: unicode}。"""
    cmap = {}
    for data in font_streams:
        if b"beginbfchar" not in data and b"beginbfrange" not in data:
            continue
        s = data.decode("latin-1")
        for blk in re.findall(r"beginbfchar(.*?)endbfchar", s, re.S):
            for src, dst in re.findall(r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", blk):
                try:
                    cmap[int(src, 16)] = bytes.fromhex(dst).decode("utf-16-be", "ignore")
                except Exception:
                    pass
        for blk in re.findall(r"beginbfrange(.*?)endbfrange", s, re.S):
            for a, b, dst in re.findall(
                    r"<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>\s*<([0-9A-Fa-f]+)>", blk):
                try:
                    start, end = int(a, 16), int(b, 16)
                    base = int(dst, 16)
                    for i in range(start, min(end + 1, start + 4096)):
                        cmap[i] = chr(base + (i - start))
                except Exception:
                    pass
    return cmap


def _pdf_text(data):
    """纯标准库 PDF 正文提取：解压流 + 解析 Tj/TJ + 可选 ToUnicode。"""
    streams = []
    for m in re.finditer(rb"stream\r?\n(.*?)\r?\nendstream", data, re.S):
        raw = m.group(1)
        if raw.startswith(b"flate") or raw.startswith(b"x\x9c") or raw.startswith(b"x\xda"):
            try:
                raw = zlib.decompress(raw)
            except Exception:
                try:
                    raw = zlib.decompressobj().decompress(raw)
                except Exception:
                    continue
        streams.append(raw)

    # 收集可能的 ToUnicode CMap
    cmap = _pdf_tounicode([s for s in streams if b"beginbfchar" in s or b"beginbfrange" in s])

    out = []
    for s in streams:
        if b"Tj" not in s and b"TJ" not in s and b"BT" not in s:
            continue
        txt = s.decode("latin-1")
        # 解析 (...) 字面串，含转义
        pieces = []
        for m in re.finditer(r"\((?:\\.|[^\\()])*\)|<([0-9A-Fa-f\s]+)>", txt):
            tok = m.group(0)
            if tok.startswith("("):
                body = tok[1:-1]
                body = re.sub(r"\\([nrtbf()\\])",
                              lambda x: {"n": "\n", "r": "\r", "t": "\t",
                                         "b": "\b", "f": "\f"}.get(x.group(1), x.group(1)),
                              body)
                body = re.sub(r"\\([0-7]{1,3})", lambda x: chr(int(x.group(1), 8)), body)
                if cmap:
                    body = "".join(cmap.get(ord(ch), ch) for ch in body)
                pieces.append(body)
            elif m.group(1):
                hx = re.sub(r"\s+", "", m.group(1))
                if cmap and len(hx) % 4 == 0:
                    pieces.append("".join(
                        cmap.get(int(hx[i:i + 4], 16), "")
                        for i in range(0, len(hx), 4)))
                else:
                    try:
                        pieces.append(bytes.fromhex(hx).decode("utf-16-be", "ignore"))
                    except Exception:
                        pass
        line = "".join(pieces).strip()
        if line:
            out.append(line)
    return "\n".join(out)


def extract(path, data=None):
    """提取文件正文。

    返回 (text, status)：
      status ∈ {text, html, docx, xlsx, pptx, odt, pdf, binary, error, empty}
    """
    p = Path(path)
    ext = p.suffix.lower()
    try:
        if data is None:
            if ext in KNOWN_BINARY or ext in DOC_EXT:
                data = p.read_bytes()[: MAX_TEXT * 3]  # 压缩文件留足余量
            else:
                raw = p.read_bytes()[:MAX_TEXT]
                if ext not in PLAIN_EXT and ext not in (".html", ".htm") and b"\x00" in raw[:4096]:
                    return "", "binary"
                text = decode_bytes(raw)
                return (_html_text(text), "html") if ext in (".html", ".htm") else (text, "text")
        else:
            sample = data[:MAX_TEXT]

        if ext in (".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".jsonl",
                   ".log", ".ini", ".cfg", ".conf", ".toml", ".yaml", ".yml",
                   ".xml", ".rst", ".py", ".js", ".ts", ".css", ".sql", ".sh",
                   ".bat", ".ps1", ".c", ".h", ".cpp", ".java", ".go", ".rs",
                   ".php", ".rb", ".asm", ".s", ".tex", ".bib", ".srt", ".vtt",
                   ".properties"):
            return decode_bytes(sample), "text"
        if ext in (".html", ".htm"):
            return _html_text(decode_bytes(sample)), "html"
        if ext in KNOWN_BINARY:
            return "", "binary"
        if ext == ".pdf":
            txt = _pdf_text(data if data is not None else p.read_bytes())
            return txt, "pdf" if txt.strip() else "empty"
        if ext in (".docx", ".xlsx", ".pptx", ".odt"):
            with zipfile.ZipFile(
                    p if data is None else __import__("io").BytesIO(data)) as z:
                if ext == ".docx":
                    return _docx(z), "docx"
                if ext == ".xlsx":
                    return _xlsx(z), "xlsx"
                if ext == ".pptx":
                    return _pptx(z), "pptx"
                if ext == ".odt":
                    return _odt(z), "odt"
        if ext not in PLAIN_EXT:
            # 未知扩展名：含 NUL 字节视为二进制，跳过正文
            if b"\x00" in sample[:4096]:
                return "", "binary"
            return decode_bytes(sample), "text"
        return decode_bytes(sample), "text"
    except zipfile.BadZipFile:
        return "", "binary"
    except Exception as e:  # noqa: BLE001
        return "", "error:" + type(e).__name__
    return "", "empty"


SUPPORTED = sorted(PLAIN_EXT | DOC_EXT)
