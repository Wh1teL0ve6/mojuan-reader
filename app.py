#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
墨卷 · 本地电子书阅读器

零第三方依赖，仅使用 Python 3.8+ 标准库；数据全部保存在本机。
支持 TXT / Markdown / EPUB，含书架、章节目录、四种纸色、字号行距、
阅读进度记忆、划线笔记、书签与阅读打卡。

启动：python3 app.py [--port 8765] [--library ~/Books] [--no-browser]
"""

import argparse
import hashlib
import html
import json
import os
import re
import sqlite3
import sys
import threading
import time
import webbrowser
import zipfile
from datetime import date, datetime
from html.parser import HTMLParser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlparse

APP_NAME = "墨卷"
DATA_DIR = Path(os.environ.get("MOJUAN_DATA", Path.home() / ".mojuan"))
DB_PATH = DATA_DIR / "mojuan.db"
SUPPORTED_EXTS = {".txt", ".md", ".markdown", ".epub"}
DEFAULT_PORT = 8765

SCHEMA = """
CREATE TABLE IF NOT EXISTS books (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    author TEXT DEFAULT '',
    path TEXT NOT NULL,
    fingerprint TEXT UNIQUE NOT NULL,
    fmt TEXT NOT NULL,
    size INTEGER DEFAULT 0,
    total_chars INTEGER DEFAULT 0,
    chapter_count INTEGER DEFAULT 0,
    chapters_json TEXT NOT NULL,
    last_chapter INTEGER DEFAULT 0,
    last_scroll REAL DEFAULT 0,
    progress REAL DEFAULT 0,
    last_read TEXT DEFAULT '',
    added_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS notes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id INTEGER NOT NULL,
    chapter INTEGER NOT NULL,
    quote TEXT NOT NULL,
    thought TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS bookmarks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    book_id INTEGER NOT NULL,
    chapter INTEGER NOT NULL,
    scroll REAL DEFAULT 0,
    label TEXT DEFAULT '',
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS checkins (
    day TEXT PRIMARY KEY,
    seconds INTEGER DEFAULT 0,
    last_date TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""

DEFAULT_SETTINGS = {
    "theme": "xuan",
    "font_size": "19",
    "line_height": "2.0",
    "page_width": "720",
    "font_family": "serif",
}


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def today_str():
    return date.today().isoformat()


def connect_db():
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(DB_PATH))
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def init_db():
    with connect_db() as conn:
        conn.executescript(SCHEMA)
        for key, value in DEFAULT_SETTINGS.items():
            conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES(?, ?)", (key, value))


def decode_text(raw):
    for enc in ("utf-8-sig", "utf-8", "gb18030", "big5", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def clean_text(text):
    text = text.replace("\r\n", "\n").replace("\r", "\n").replace("\u3000", "  ")
    text = re.sub(r"[ \t]+\n", "\n", text)
    text = re.sub(r"\n{3,}", "\n\n", text)
    return text.strip()


class _HTMLTextExtractor(HTMLParser):
    SKIP = {"script", "style", "noscript"}

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.skip_depth = 0
        self.title_parts = []
        self.in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in self.SKIP:
            self.skip_depth += 1
        elif tag == "title":
            self.in_title = True
        elif tag in ("p", "div", "br", "h1", "h2", "h3", "h4", "li", "tr", "blockquote"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in self.SKIP and self.skip_depth:
            self.skip_depth -= 1
        elif tag == "title":
            self.in_title = False
        elif tag in ("p", "div", "h1", "h2", "h3", "h4", "li", "blockquote"):
            self.parts.append("\n")

    def handle_data(self, data):
        if self.skip_depth:
            return
        if self.in_title:
            self.title_parts.append(data)
            return
        self.parts.append(data)

    def text(self):
        return clean_text("".join(self.parts))

    def page_title(self):
        return "".join(self.title_parts).strip()


# ---------------------------------------------------------------------------
# 解析：TXT / Markdown / EPUB
# ---------------------------------------------------------------------------

def split_chapters(text, chunk_size=4000):
    """按章节标题切分；无标题时按段落边界近似分章。"""
    lines = text.split("\n")
    headings = []
    for idx, line in enumerate(lines):
        s = line.strip()
        if not s or len(s) > 60:
            continue
        if re.match(r"^第[零一二三四五六七八九十百千万两0-9]+[章节回卷篇集部]", s) or re.match(
            r"^(?:Chapter|CHAPTER)\s+\d+", s
        ):
            headings.append((idx, s))
        elif re.match(r"^#{1,3}\s+\S", s):
            headings.append((idx, re.sub(r"^#{1,3}\s*", "", s)))

    if len(headings) >= 2:
        chapters = []
        if headings[0][0] > 0:
            prologue = clean_text("\n".join(lines[: headings[0][0]]))
            if prologue:
                chapters.append({"title": "序", "text": prologue})
        for i, (start, title) in enumerate(headings):
            end = headings[i + 1][0] if i + 1 < len(headings) else len(lines)
            body = clean_text("\n".join(lines[start + 1 : end]))
            chapters.append({"title": title, "text": body})
        return [c for c in chapters if c["text"] or c["title"] != "序"] or [
            {"title": "正文", "text": text}
        ]

    # 无章节标题：按字数切分，尽量落在段落边界
    chapters = []
    paragraphs = re.split(r"\n\s*\n", text)
    buf, length = [], 0
    for para in paragraphs:
        buf.append(para)
        length += len(para)
        if length >= chunk_size:
            chapters.append({"title": f"第 {len(chapters) + 1} 节", "text": clean_text("\n\n".join(buf))})
            buf, length = [], 0
    if buf:
        chapters.append({"title": f"第 {len(chapters) + 1} 节", "text": clean_text("\n\n".join(buf))})
    return chapters or [{"title": "正文", "text": text}]


def _opf_path(zf):
    try:
        container = zf.read("META-INF/container.xml").decode("utf-8", errors="replace")
    except KeyError:
        return None
    m = re.search(r'full-path=["\']([^"\']+)["\']', container)
    return m.group(1) if m else None


def parse_epub(path):
    """用标准库 zipfile + HTMLParser 解析 EPUB 正文。"""
    with zipfile.ZipFile(str(path)) as zf:
        opf = _opf_path(zf)
        if not opf:
            raise ValueError("无法定位 EPUB 目录文件 (container.xml)")
        base = str(Path(opf).parent)
        root = zf.read(opf).decode("utf-8", errors="replace")

        manifest = {}
        for m in re.finditer(r"<item\b([^>]*)/?>", root, re.I):
            attrs = dict(re.findall(r'([\w:-]+)\s*=\s*["\']([^"\']*)["\']', m.group(1)))
            if attrs.get("id"):
                manifest[attrs["id"]] = attrs

        title_m = re.search(r"<dc:title[^>]*>(.*?)</dc:title>", root, re.I | re.S)
        author_m = re.search(r"<dc:creator[^>]*>(.*?)</dc:creator>", root, re.I | re.S)
        title = html.unescape(re.sub(r"<[^>]+>", "", title_m.group(1))).strip() if title_m else ""
        author = html.unescape(re.sub(r"<[^>]+>", "", author_m.group(1))).strip() if author_m else ""

        spine = re.search(r"<spine\b[^>]*>(.*?)</spine>", root, re.I | re.S)
        ids = re.findall(r'<itemref\b[^>]*idref=["\']([^"\']+)["\']', spine.group(1) if spine else "", re.I)

        chapters = []
        for item_id in ids:
            item = manifest.get(item_id, {})
            href = item.get("href", "")
            if not href:
                continue
            if "html" not in item.get("media-type", "") and not href.lower().endswith((".html", ".xhtml", ".htm")):
                continue
            full = str((Path(base) / href).as_posix()) if base not in (".", "") else href
            full = os.path.normpath(full)
            try:
                raw = zf.read(full)
            except KeyError:
                continue
            extractor = _HTMLTextExtractor()
            extractor.feed(decode_text(raw))
            body = extractor.text()
            if not body:
                continue
            heading = extractor.page_title() or Path(href).stem
            chapters.append({"title": heading[:60], "text": body})
        if not chapters:
            raise ValueError("EPUB 中未找到可阅读的正文")
        return title, author, chapters


def parse_book(path):
    ext = Path(path).suffix.lower()
    if ext == ".epub":
        title, author, chapters = parse_epub(path)
        return title, author, chapters
    text = clean_text(decode_text(Path(path).read_bytes()))
    if not text:
        raise ValueError("文件内容为空")
    first_line = text.split("\n", 1)[0].strip()
    title = re.sub(r"^#+\s*", "", first_line)[:60] if first_line else Path(path).stem
    return title, "", split_chapters(text)


def fingerprint_of(path):
    st = Path(path).stat()
    h = hashlib.sha256()
    h.update(str(Path(path).resolve()).encode("utf-8"))
    h.update(str(st.st_size).encode("utf-8"))
    h.update(str(int(st.st_mtime)).encode("utf-8"))
    return h.hexdigest()


def import_file(path, conn=None, quiet=False):
    path = Path(path).expanduser().resolve()
    if not path.is_file() or path.suffix.lower() not in SUPPORTED_EXTS:
        return None
    fp = fingerprint_of(path)
    own = conn is None
    conn = conn or connect_db()
    try:
        if conn.execute("SELECT id FROM books WHERE fingerprint=?", (fp,)).fetchone():
            return None
        title, author, chapters = parse_book(path)
        total_chars = sum(len(c["text"]) for c in chapters)
        cur = conn.execute(
            """INSERT INTO books
               (title, author, path, fingerprint, fmt, size, total_chars, chapter_count,
                chapters_json, added_at)
               VALUES(?,?,?,?,?,?,?,?,?,?)""",
            (
                title or path.stem,
                author,
                str(path),
                fp,
                path.suffix.lower().lstrip("."),
                path.stat().st_size,
                total_chars,
                len(chapters),
                json.dumps(chapters, ensure_ascii=False),
                now_str(),
            ),
        )
        if not quiet:
            print(f"[墨卷] 已收录：{title}（{len(chapters)} 章，{total_chars} 字）")
        return cur.lastrowid
    finally:
        if own:
            conn.close()


def scan_library(directory, quiet=False):
    directory = Path(directory).expanduser().resolve()
    if not directory.is_dir():
        print(f"[墨卷] 目录不存在：{directory}", file=sys.stderr)
        return 0
    count = 0
    with connect_db() as conn:
        for path in sorted(directory.rglob("*")):
            if path.is_file() and path.suffix.lower() in SUPPORTED_EXTS:
                if import_file(path, conn=conn, quiet=quiet):
                    count += 1
    return count


def book_to_summary(row):
    return {
        "id": row["id"],
        "title": row["title"],
        "author": row["author"],
        "fmt": row["fmt"],
        "size": row["size"],
        "total_chars": row["total_chars"],
        "chapter_count": row["chapter_count"],
        "last_chapter": row["last_chapter"],
        "last_scroll": row["last_scroll"],
        "progress": round(row["progress"] * 100, 1),
        "last_read": row["last_read"],
        "added_at": row["added_at"],
    }


def search_chapters(chapters, keyword, limit=50):
    """在章节列表中全文搜索关键词，返回命中章节与上下文片段。"""
    keyword = (keyword or "").strip()
    if not keyword:
        return []
    results = []
    low = keyword.lower()
    for idx, chapter in enumerate(chapters):
        text = chapter.get("text", "")
        pos = text.lower().find(low)
        if pos < 0:
            continue
        start = max(0, pos - 40)
        end = min(len(text), pos + len(keyword) + 40)
        snippet = ("…" if start else "") + text[start:end].replace("\n", " ") + ("…" if end < len(text) else "")
        results.append({"chapter": idx, "title": chapter.get("title", ""), "snippet": snippet})
        if len(results) >= limit:
            break
    return results


def export_backup(conn=None):
    """导出书架、进度、笔记、书签、设置与打卡为可移植的 dict。"""
    own = conn is None
    conn = conn or connect_db()
    try:
        books = []
        for row in conn.execute("SELECT * FROM books ORDER BY id"):
            item = dict(row)
            item["chapters"] = json.loads(item.pop("chapters_json"))
            books.append(item)
        return {
            "app": "mojuan",
            "version": 1,
            "exported_at": now_str(),
            "books": books,
            "notes": [dict(r) for r in conn.execute("SELECT * FROM notes ORDER BY id")],
            "bookmarks": [dict(r) for r in conn.execute("SELECT * FROM bookmarks ORDER BY id")],
            "settings": {r["key"]: r["value"] for r in conn.execute("SELECT * FROM settings")},
            "checkins": [dict(r) for r in conn.execute("SELECT * FROM checkins ORDER BY day")],
        }
    finally:
        if own:
            conn.close()


def import_backup(data, conn=None):
    """从 export_backup 的 dict 恢复数据；同指纹书籍跳过，返回新增书数。"""
    if not isinstance(data, dict) or data.get("app") != "mojuan":
        raise ValueError("不是墨卷备份文件")
    own = conn is None
    conn = conn or connect_db()
    added = 0
    id_map = {}
    try:
        for book in data.get("books", []):
            existing = conn.execute(
                "SELECT id FROM books WHERE fingerprint=?", (book.get("fingerprint", ""),)
            ).fetchone()
            if existing:
                id_map[book.get("id")] = existing["id"]
                continue
            chapters = book.get("chapters") or []
            cur = conn.execute(
                """INSERT INTO books
                   (title, author, path, fingerprint, fmt, size, total_chars, chapter_count,
                    chapters_json, last_chapter, last_scroll, progress, last_read, added_at)
                   VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    book.get("title", "未命名"), book.get("author", ""), book.get("path", ""),
                    book.get("fingerprint", ""), book.get("fmt", "txt"), book.get("size", 0),
                    book.get("total_chars", 0), len(chapters),
                    json.dumps(chapters, ensure_ascii=False),
                    book.get("last_chapter", 0), book.get("last_scroll", 0),
                    book.get("progress", 0), book.get("last_read", ""),
                    book.get("added_at") or now_str(),
                ),
            )
            id_map[book.get("id")] = cur.lastrowid
            added += 1
        for note in data.get("notes", []):
            if note.get("book_id") in id_map:
                conn.execute(
                    "INSERT INTO notes(book_id,chapter,quote,thought,created_at) VALUES(?,?,?,?,?)",
                    (id_map[note["book_id"]], note.get("chapter", 0), note.get("quote", ""),
                     note.get("thought", ""), note.get("created_at") or now_str()),
                )
        for bm in data.get("bookmarks", []):
            if bm.get("book_id") in id_map:
                conn.execute(
                    "INSERT INTO bookmarks(book_id,chapter,scroll,label,created_at) VALUES(?,?,?,?,?)",
                    (id_map[bm["book_id"]], bm.get("chapter", 0), bm.get("scroll", 0),
                     bm.get("label", ""), bm.get("created_at") or now_str()),
                )
        for key, value in (data.get("settings") or {}).items():
            if key in DEFAULT_SETTINGS:
                conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (key, str(value)))
        for item in data.get("checkins", []):
            conn.execute(
                "INSERT OR IGNORE INTO checkins(day,seconds,last_date) VALUES(?,?,?)",
                (item.get("day"), item.get("seconds", 0), item.get("last_date", "")),
            )
        conn.commit()
        return added
    finally:
        if own:
            conn.close()


# ---------------------------------------------------------------------------
# 内置网页
# ---------------------------------------------------------------------------

PAGE_HTML = r"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>墨卷 · 本地电子书阅读器</title>
<style>
:root{
  --bg:#f6f1e7; --paper:#fbf8f1; --ink:#2b2620; --muted:#8a7f70;
  --line:#e2d9c8; --accent:#8c3b2b; --accent-soft:#f0e0d8; --shadow:0 6px 24px rgba(60,45,30,.07);
}
body[data-theme="ink"]{
  --bg:#1b1d20; --paper:#23262b; --ink:#ddd7cc; --muted:#8b8a85;
  --line:#33373d; --accent:#c8956d; --accent-soft:#3a3029; --shadow:0 6px 24px rgba(0,0,0,.3);
}
body[data-theme="celadon"]{
  --bg:#eef3ee; --paper:#f7faf6; --ink:#26332c; --muted:#78897f;
  --line:#d5e0d6; --accent:#3d6b56; --accent-soft:#dceae0; --shadow:0 6px 24px rgba(40,70,55,.07);
}
body[data-theme="parchment"]{
  --bg:#efe3ce; --paper:#f7edda; --ink:#3b2d1e; --muted:#907b5e;
  --line:#decba9; --accent:#8b5a2b; --accent-soft:#ead8ba; --shadow:0 6px 24px rgba(80,55,25,.08);
}
*{box-sizing:border-box}
html,body{margin:0;padding:0;background:var(--bg);color:var(--ink);
  font-family:"Noto Serif SC","Songti SC","STSong","SimSun",Georgia,serif;
  transition:background .25s,color .25s}
button,input,select,textarea{font-family:inherit;color:inherit}
button{cursor:pointer}
a{color:inherit;text-decoration:none}
.topbar{position:sticky;top:0;z-index:20;display:flex;align-items:center;gap:14px;
  padding:14px 26px;background:var(--bg);border-bottom:1px solid var(--line)}
.brand{font-size:22px;font-weight:700;letter-spacing:.22em;color:var(--accent)}
.brand small{font-size:11px;letter-spacing:.1em;color:var(--muted);font-weight:400;margin-left:8px}
.spacer{flex:1}
.btn{border:1px solid var(--line);background:var(--paper);padding:7px 14px;border-radius:6px;font-size:13px}
.btn:hover{border-color:var(--accent)}
.btn.primary{background:var(--accent);color:var(--bg);border-color:var(--accent)}
.btn.ghost{border-color:transparent;background:transparent;color:var(--muted)}
.btn.ghost:hover{color:var(--ink)}
.wrap{max-width:1120px;margin:0 auto;padding:26px}
.stats{display:flex;gap:16px;flex-wrap:wrap;margin-bottom:26px}
.stat{background:var(--paper);border:1px solid var(--line);border-radius:10px;padding:14px 22px;min-width:140px;box-shadow:var(--shadow)}
.stat b{display:block;font-size:24px;color:var(--accent);line-height:1.3}
.stat span{font-size:12px;color:var(--muted);letter-spacing:.08em}
.tools{display:flex;gap:10px;align-items:center;margin-bottom:20px;flex-wrap:wrap}
.search{border:1px solid var(--line);background:var(--paper);border-radius:6px;padding:8px 12px;font-size:13px;min-width:220px}
.shelf{display:grid;grid-template-columns:repeat(auto-fill,minmax(240px,1fr));gap:18px}
.book{background:var(--paper);border:1px solid var(--line);border-radius:10px;padding:20px;
  box-shadow:var(--shadow);display:flex;flex-direction:column;gap:10px;position:relative;transition:transform .15s}
.book:hover{transform:translateY(-2px);border-color:var(--accent)}
.book h3{margin:0;font-size:17px;line-height:1.5;letter-spacing:.03em}
.book .meta{font-size:12px;color:var(--muted)}
.bar{height:4px;background:var(--line);border-radius:3px;overflow:hidden}
.bar i{display:block;height:100%;background:var(--accent)}
.book .foot{display:flex;align-items:center;justify-content:space-between;font-size:12px;color:var(--muted)}
.book .del{opacity:.45;font-size:12px;padding:2px 6px}
.book .del:hover{opacity:1;color:var(--accent)}
.empty{text-align:center;color:var(--muted);padding:80px 20px;line-height:2}
.empty h2{color:var(--ink);font-weight:500}
/* 阅读器 */
.reader{display:none}
.reader.on{display:block}
.reader .topbar{background:var(--bg)}
.reader-main{display:flex;justify-content:center;gap:24px;max-width:1240px;margin:0 auto;padding:26px 20px 80px}
.toc{width:240px;flex:0 0 240px;background:var(--paper);border:1px solid var(--line);
  border-radius:10px;padding:14px;max-height:calc(100vh - 120px);position:sticky;top:88px;overflow:auto}
.toc h4{margin:0 0 10px;font-size:13px;color:var(--muted);letter-spacing:.12em;font-weight:500}
.toc ol{list-style:none;margin:0;padding:0}
.toc li{padding:7px 8px;border-radius:5px;font-size:13px;cursor:pointer;color:var(--muted);
  white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.toc li:hover,.toc li.active{background:var(--accent-soft);color:var(--accent)}
.paper{background:var(--paper);border:1px solid var(--line);border-radius:10px;box-shadow:var(--shadow);
  padding:48px 56px 72px;min-height:70vh;flex:1;max-width:920px}
.paper h1{text-align:center;font-size:25px;font-weight:600;letter-spacing:.1em;margin:0 0 36px;color:var(--accent)}
.chapter-body{white-space:pre-wrap;word-break:break-word;font-size:var(--fs,19px);line-height:var(--lh,2.0);
  max-width:var(--pw,720px);margin:0 auto;text-align:justify}
.chapter-body mark{background:var(--accent-soft);color:var(--ink);border-bottom:1px solid var(--accent);padding:1px 0}
.paper-foot{display:flex;justify-content:space-between;align-items:center;margin-top:44px;padding-top:20px;
  border-top:1px solid var(--line);font-size:13px;color:var(--muted)}
.controls{display:flex;gap:8px;align-items:center;flex-wrap:wrap}
.control{display:flex;align-items:center;gap:6px;font-size:12px;color:var(--muted);
  border:1px solid var(--line);border-radius:6px;padding:4px 8px;background:var(--paper)}
.control select,.control input{border:0;background:transparent;outline:none;font-size:12px}
.swatches{display:flex;gap:5px}
.swatch{width:18px;height:18px;border-radius:50%;border:1px solid var(--line);padding:0}
.swatch.active{outline:2px solid var(--accent);outline-offset:2px}
body.focus .toc,body.focus .reader .topbar .brand,body.focus .reader .topbar .controls{display:none}
#selbar{position:fixed;z-index:50;display:none;gap:6px;background:var(--paper);
  border:1px solid var(--line);border-radius:6px;box-shadow:var(--shadow);padding:5px}
#selbar button{border:0;background:transparent;padding:5px 9px;font-size:12px;border-radius:4px}
#selbar button:hover{background:var(--accent-soft);color:var(--accent)}
#panel{position:fixed;right:0;top:0;bottom:0;width:320px;max-width:90vw;z-index:40;
  background:var(--paper);border-left:1px solid var(--line);box-shadow:var(--shadow);padding:20px;
  transform:translateX(105%);transition:transform .2s;overflow:auto}
#panel.open{transform:translateX(0)}
#panel h3{margin:0 0 14px;font-size:15px;letter-spacing:.1em}
#panel .item{border-bottom:1px solid var(--line);padding:10px 0;font-size:13px}
#panel .item blockquote{margin:0 0 6px;padding-left:10px;border-left:2px solid var(--accent);color:var(--muted)}
#panel .item .meta{font-size:11px;color:var(--muted);margin-top:6px;display:flex;justify-content:space-between}
#panel textarea{width:100%;min-height:56px;border:1px solid var(--line);border-radius:5px;
  background:var(--bg);padding:6px;font-size:12px;margin-top:6px}
#toast{position:fixed;bottom:24px;left:50%;transform:translateX(-50%);z-index:60;background:var(--ink);
  color:var(--bg);padding:8px 18px;border-radius:6px;font-size:13px;display:none}
@media(max-width:900px){.toc{display:none}.paper{padding:28px 22px 50px}.wrap{padding:16px}}
</style>
</head>
<body data-theme="xuan">
<div id="shelf-view">
  <header class="topbar">
    <div class="brand">墨卷<small>本地电子书阅读器</small></div>
    <div class="spacer"></div>
    <button class="btn" id="btn-scan">扫描导入目录</button>
    <button class="btn" id="btn-export">导出备份</button>
    <button class="btn" id="btn-import-backup">导入备份</button>
    <input type="file" id="backup-input" accept=".json,application/json" hidden>
    <button class="btn primary" id="btn-upload">导入书籍</button>
    <input type="file" id="file-input" accept=".txt,.md,.markdown,.epub" multiple hidden>
  </header>
  <main class="wrap">
    <div class="stats" id="stats"></div>
    <div class="tools">
      <input class="search" id="search" placeholder="搜索书名、作者…">
      <input class="search" id="fulltext" placeholder="全文搜索关键词，回车定位章节">
      <span class="meta" id="shelf-count" style="font-size:12px;color:var(--muted)"></span>
    </div>
    <div id="search-results" style="margin-bottom:20px"></div>
    <div class="shelf" id="shelf"></div>
    <div class="empty" id="empty" style="display:none">
      <h2>书架空空</h2>
      <div>点击右上角「导入书籍」选择 TXT / Markdown / EPUB，<br>或用「扫描导入目录」一次性收录本机书库。</div>
    </div>
  </main>
</div>

<div id="reader-view" class="reader">
  <header class="topbar">
    <button class="btn ghost" id="btn-back">← 书架</button>
    <div class="brand" id="reader-title" style="font-size:16px;letter-spacing:.08em"></div>
    <div class="spacer"></div>
    <div class="controls">
      <div class="swatches" id="swatches"></div>
      <label class="control">字号 <button class="btn ghost" id="fs-minus">−</button><span id="fs-val">19</span><button class="btn ghost" id="fs-plus">+</button></label>
      <label class="control">行距 <select id="lh-select"><option value="1.6">疏朗</option><option value="2.0">适中</option><option value="2.4">宽松</option></select></label>
      <button class="btn" id="btn-toc">目录</button>
      <button class="btn" id="btn-notes">笔记</button>
      <button class="btn" id="btn-focus">专注</button>
    </div>
  </header>
  <div class="reader-main">
    <aside class="toc" id="toc"><h4>章节目录</h4><ol id="toc-list"></ol></aside>
    <article class="paper" id="paper">
      <h1 id="chapter-title"></h1>
      <div class="chapter-body" id="chapter-body"></div>
      <div class="paper-foot">
        <button class="btn" id="btn-prev">上一章</button>
        <span id="chapter-index"></span>
        <button class="btn" id="btn-next">下一章</button>
      </div>
    </article>
  </div>
</div>

<div id="selbar"><button id="act-highlight">划线</button><button id="act-note">划线并记想法</button></div>
<aside id="panel"><h3 id="panel-title">书箧</h3><div id="panel-body"></div></aside>
<div id="toast"></div>

<script>
const $ = s => document.querySelector(s);
let books = [], settings = {}, current = null, chapter = 0, selectionText = '';
const THEMES = {xuan:'#f6f1e7', ink:'#1b1d20', celadon:'#eef3ee', parchment:'#efe3ce'};
const THEME_NAMES = {xuan:'宣纸', ink:'墨夜', celadon:'青瓷', parchment:'羊皮'};

async function api(path, opts={}){
  const r = await fetch(path, opts);
  const data = await r.json();
  if(!r.ok) throw new Error(data.error || '请求失败');
  return data;
}
function toast(msg){
  const t = $('#toast'); t.textContent = msg; t.style.display = 'block';
  clearTimeout(toast._t); toast._t = setTimeout(()=>t.style.display='none', 2200);
}
function esc(s){ return (s||'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c])); }

function applySettings(){
  document.body.dataset.theme = settings.theme || 'xuan';
  document.documentElement.style.setProperty('--fs', (settings.font_size||19)+'px');
  document.documentElement.style.setProperty('--lh', settings.line_height||2.0);
  document.documentElement.style.setProperty('--pw', (settings.page_width||720)+'px');
  $('#fs-val').textContent = settings.font_size || 19;
  $('#lh-select').value = settings.line_height || '2.0';
  $('#swatches').innerHTML = Object.keys(THEMES).map(k=>
    `<button class="swatch ${settings.theme===k?'active':''}" data-theme="${k}" title="${THEME_NAMES[k]}" style="background:${THEMES[k]}"></button>`).join('');
  document.querySelectorAll('.swatch').forEach(el=>el.onclick=async()=>{
    settings.theme = el.dataset.theme;
    await api('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(settings)});
    applySettings();
  });
}

async function loadShelf(){
  const [b, s, st] = await Promise.all([api('/api/books'), api('/api/settings'), api('/api/stats')]);
  books = b.books; settings = s;
  applySettings();
  $('#stats').innerHTML = `
    <div class="stat"><b>${books.length}</b><span>藏书</span></div>
    <div class="stat"><b>${(st.total_chars/10000).toFixed(1)} 万</b><span>总字数</span></div>
    <div class="stat"><b>${st.read_days}</b><span>阅读天数</span></div>
    <div class="stat"><b>${Math.floor(st.read_seconds/60)} 分</b><span>累计阅读</span></div>`;
  renderShelf();
}
function renderShelf(){
  const q = ($('#search').value||'').trim().toLowerCase();
  const list = books.filter(b=>(b.title+b.author).toLowerCase().includes(q));
  $('#shelf-count').textContent = `共 ${list.length} 本`;
  $('#empty').style.display = list.length ? 'none' : 'block';
  $('#shelf').innerHTML = list.map(b=>`
    <div class="book" data-id="${b.id}">
      <h3>${esc(b.title)}</h3>
      <div class="meta">${esc(b.author||'未署名')} · ${b.fmt.toUpperCase()} · ${(b.total_chars/10000).toFixed(1)} 万字 · ${b.chapter_count} 章</div>
      <div class="bar"><i style="width:${b.progress}%"></i></div>
      <div class="foot"><span>已读 ${b.progress}%${b.last_read?' · '+b.last_read.slice(5,16):''}</span>
        <span><button class="btn ghost" onclick="event.stopPropagation();delBook(${b.id})">移除</button></span></div>
    </div>`).join('');
  document.querySelectorAll('.book').forEach(el=>el.onclick=()=>openBook(+el.dataset.id));
}
async function delBook(id){
  if(!confirm('仅从书架移除记录，不会删除本机文件。确定吗？')) return;
  await api('/api/books/'+id,{method:'DELETE'});
  await loadShelf(); toast('已移出书架');
}

async function openBook(id, targetChapter){
  const data = await api('/api/books/'+id+'/content');
  current = data.book;
  chapter = targetChapter !== undefined ? targetChapter : (data.book.last_chapter || 0);
  $('#reader-title').textContent = data.book.title;
  $('#toc-list').innerHTML = data.chapters.map((c,i)=>
    `<li data-i="${i}" class="${i===chapter?'active':''}">${esc(c.title)}</li>`).join('');
  document.querySelectorAll('#toc-list li').forEach(li=>li.onclick=()=>gotoChapter(+li.dataset.i));
  $('#shelf-view').style.display='none';
  $('#reader-view').classList.add('on');
  await renderChapter();
  if(targetChapter===undefined && data.book.last_scroll){
    setTimeout(()=>window.scrollTo(0, data.book.last_scroll), 60);
  }
}
async function renderChapter(){
  const data = await api(`/api/books/${current.id}/chapter/${chapter}`);
  const notes = await api(`/api/books/${current.id}/notes`);
  let text = esc(data.text);
  const marks = (notes.notes||[]).filter(n=>n.chapter===chapter && n.quote);
  marks.sort((a,b)=>b.quote.length-a.quote.length);
  for(const n of marks){
    const q = esc(n.quote);
    if(q.length >= 2) text = text.split(q).join(`<mark title="${esc(n.thought||'划线')}">${q}</mark>`);
  }
  $('#chapter-title').textContent = data.title;
  $('#chapter-body').innerHTML = text;
  $('#chapter-index').textContent = `${chapter+1} / ${current.chapter_count}`;
  $('#btn-prev').disabled = chapter<=0;
  $('#btn-next').disabled = chapter>=current.chapter_count-1;
  document.querySelectorAll('#toc-list li').forEach((li,i)=>li.classList.toggle('active', i===chapter));
  await api(`/api/books/${current.id}/progress`,{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({chapter, scroll:0, progress:chapter/Math.max(1,current.chapter_count)})});
}
async function gotoChapter(i){
  if(i<0 || i>=current.chapter_count) return;
  chapter = i; window.scrollTo(0,0); await renderChapter();
}
function saveProgress(){
  if(!current) return;
  const frac = (chapter + Math.min(1, window.scrollY/Math.max(1, document.body.scrollHeight-innerHeight))) / current.chapter_count;
  api(`/api/books/${current.id}/progress`,{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({chapter, scroll:window.scrollY, progress:frac})}).catch(()=>{});
  api('/api/checkin',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({seconds:15})}).catch(()=>{});
}

$('#search').oninput = renderShelf;
$('#fulltext').onkeydown = async e=>{
  if(e.key !== 'Enter') return;
  const q = e.target.value.trim();
  if(!q){ $('#search-results').innerHTML=''; return; }
  const d = await api('/api/search?q='+encodeURIComponent(q));
  $('#search-results').innerHTML = d.results.length ? d.results.map(r=>`
    <div class="book" style="margin-bottom:10px;cursor:pointer" onclick="openBook(${r.book_id}, ${r.chapter})">
      <div class="meta">${esc(r.book_title)} · ${esc(r.title)}</div>
      <div>${esc(r.snippet)}</div>
    </div>`).join('') : '<div class="meta">全文没有找到该关键词。</div>';
};
$('#btn-export').onclick = async()=>{
  const d = await api('/api/backup/export');
  const blob = new Blob([JSON.stringify(d, null, 2)], {type:'application/json'});
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'mojuan-backup.json';
  a.click();
  URL.revokeObjectURL(a.href);
  toast('备份已导出');
};
$('#btn-import-backup').onclick = ()=>$('#backup-input').click();
$('#backup-input').onchange = async e=>{
  const f = e.target.files[0];
  if(!f) return;
  try{
    const data = JSON.parse(await f.text());
    const r = await api('/api/backup/import',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(data)});
    await loadShelf(); toast(`备份导入完成，新增 ${r.added} 本`);
  }catch(err){ toast('导入失败：'+err.message); }
  e.target.value='';
};
$('#btn-upload').onclick = ()=>$('#file-input').click();
$('#file-input').onchange = async e=>{
  const files = [...e.target.files];
  for(const f of files){
    const fd = new FormData(); fd.append('file', f);
    const r = await fetch('/api/import',{method:'POST',body:fd});
    const d = await r.json();
    toast(d.ok ? `已收录《${d.title}》` : (d.error||'未导入'));
  }
  e.target.value=''; await loadShelf();
};
$('#btn-scan').onclick = async()=>{
  const dir = prompt('输入要扫描的书本目录（本机绝对路径）：', '');
  if(!dir) return;
  const r = await api('/api/scan',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({dir})});
  await loadShelf(); toast(`扫描完成，新增 ${r.added} 本`);
};
$('#btn-back').onclick = async()=>{ saveProgress(); current=null; document.body.classList.remove('focus');
  $('#reader-view').classList.remove('on'); $('#shelf-view').style.display='block'; await loadShelf(); };
$('#btn-prev').onclick = ()=>gotoChapter(chapter-1);
$('#btn-next').onclick = ()=>gotoChapter(chapter+1);
$('#btn-toc').onclick = ()=>$('#toc').style.display = $('#toc').style.display==='none'?'block':'none';
$('#btn-focus').onclick = ()=>document.body.classList.toggle('focus');
$('#fs-minus').onclick = async()=>{ settings.font_size=Math.max(14,(+settings.font_size||19)-1); await saveSetting(); };
$('#fs-plus').onclick = async()=>{ settings.font_size=Math.min(30,(+settings.font_size||19)+1); await saveSetting(); };
$('#lh-select').onchange = async e=>{ settings.line_height=e.target.value; await saveSetting(); };
async function saveSetting(){
  await api('/api/settings',{method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(settings)});
  applySettings();
}

// 划线与笔记
document.addEventListener('mouseup', e=>{
  if(!current || !$('#chapter-body').contains(e.target)) return;
  const sel = window.getSelection();
  selectionText = sel ? sel.toString().trim() : '';
  if(selectionText.length < 2){ $('#selbar').style.display='none'; return; }
  $('#selbar').style.left = Math.min(e.clientX, innerWidth-160)+'px';
  $('#selbar').style.top = Math.max(8, e.clientY-44)+'px';
  $('#selbar').style.display = 'flex';
});
async function addNote(askThought){
  $('#selbar').style.display='none';
  if(!selectionText) return;
  let thought = '';
  if(askThought) thought = prompt('记下一点想法（可留空）：','') || '';
  await api(`/api/books/${current.id}/notes`,{method:'POST',headers:{'Content-Type':'application/json'},
    body:JSON.stringify({chapter, quote:selectionText, thought})});
  window.getSelection().removeAllRanges();
  await renderChapter(); toast('已收入书箧');
}
$('#act-highlight').onclick = ()=>addNote(false);
$('#act-note').onclick = ()=>addNote(true);

async function loadPanel(kind){
  $('#panel-title').textContent = kind==='notes' ? '划线与想法' : '书签';
  if(!current) return;
  if(kind==='notes'){
    const d = await api(`/api/books/${current.id}/notes`);
    $('#panel-body').innerHTML = d.notes.length ? d.notes.map(n=>`
      <div class="item"><blockquote>${esc(n.quote)}</blockquote>
      ${n.thought?`<div>${esc(n.thought)}</div>`:''}
      <div class="meta"><span>第 ${n.chapter+1} 章 · ${n.created_at.slice(5,16)}</span>
      <button class="btn ghost" onclick="delNote(${n.id},'notes')">删除</button></div></div>`).join('')
      : '<div class="meta">还没有划线，选中正文即可划线或记想法。</div>';
  } else {
    const d = await api(`/api/books/${current.id}/bookmarks`);
    $('#panel-body').innerHTML = d.bookmarks.length ? d.bookmarks.map(b=>`
      <div class="item"><div>${esc(b.label||'书签')}</div>
      <div class="meta"><span>第 ${b.chapter+1} 章 · ${b.created_at.slice(5,16)}</span>
      <span><button class="btn ghost" onclick="gotoChapter(${b.chapter});$('#panel').classList.remove('open')">跳转</button>
      <button class="btn ghost" onclick="delNote(${b.id},'bookmarks')">删除</button></span></div></div>`).join('')
      : '<div class="meta">还没有书签。</div>';
    const add = document.createElement('button');
    add.className='btn primary'; add.textContent='+ 在当前位置加书签'; add.style.marginTop='14px';
    add.onclick = async()=>{
      await api(`/api/books/${current.id}/bookmarks`,{method:'POST',headers:{'Content-Type':'application/json'},
        body:JSON.stringify({chapter, scroll:window.scrollY, label:prompt('书签名称（可留空）：','')||''})});
      await loadPanel('bookmarks'); toast('已加书签');
    };
    $('#panel-body').appendChild(add);
  }
}
async function showPanel(kind){
  const p = $('#panel');
  if(p.classList.contains('open') && p.dataset.kind===kind){ p.classList.remove('open'); return; }
  p.dataset.kind = kind; p.classList.add('open');
  await loadPanel(kind);
}
window.delNote = async function(id, kind){
  await api(`/api/${kind}/${id}`,{method:'DELETE'});
  if(current) await renderChapter();
  await loadPanel(kind);
};
$('#btn-notes').onclick = ()=>showPanel('notes');
window.addEventListener('scroll', ()=>{ if(current) saveProgress(); }, {passive:true});
window.addEventListener('beforeunload', saveProgress);
setInterval(()=>{ if(current && !document.hidden) api('/api/checkin',{method:'POST',
  headers:{'Content-Type':'application/json'},body:JSON.stringify({seconds:15})}).catch(()=>{}); }, 15000);
loadShelf();
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# HTTP 服务
# ---------------------------------------------------------------------------

class Handler(BaseHTTPRequestHandler):
    server_version = "Mojuan/1.0"

    def log_message(self, fmt, *args):
        if getattr(self.server, "verbose", False):
            super().log_message(fmt, *args)

    def _send(self, code, body, content_type="application/json; charset=utf-8"):
        if isinstance(body, (dict, list)):
            body = json.dumps(body, ensure_ascii=False).encode("utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _body_json(self):
        length = int(self.headers.get("Content-Length", 0))
        return json.loads(self.rfile.read(length).decode("utf-8") or "{}") if length else {}

    def _error(self, code, msg):
        self._send(code, {"error": msg})

    def do_GET(self):
        path = urlparse(self.path).path
        try:
            if path in ("/", "/index.html"):
                return self._send(200, PAGE_HTML, "text/html; charset=utf-8")
            if path == "/api/settings":
                with connect_db() as conn:
                    return self._send(200, {r["key"]: r["value"] for r in conn.execute("SELECT * FROM settings")})
            if path == "/api/stats":
                with connect_db() as conn:
                    rows = conn.execute("SELECT * FROM checkins").fetchall()
                    total = sum(r["seconds"] for r in rows)
                    days = sum(1 for r in rows if r["seconds"] > 0)
                    chars = conn.execute("SELECT COALESCE(SUM(total_chars),0) FROM books").fetchone()[0]
                return self._send(200, {"total_chars": chars, "read_seconds": total, "read_days": days})
            if path == "/api/books":
                with connect_db() as conn:
                    rows = conn.execute("SELECT * FROM books ORDER BY last_read DESC, added_at DESC").fetchall()
                return self._send(200, {"books": [book_to_summary(r) for r in rows]})
            if path == "/api/backup/export":
                return self._send(200, export_backup())
            if path == "/api/search":
                query = parse_qs(urlparse(self.path).query)
                keyword = (query.get("q") or [""])[0].strip()
                if not keyword:
                    return self._error(400, "请输入搜索关键词")
                book_id = (query.get("book_id") or [None])[0]
                results = []
                with connect_db() as conn:
                    if book_id:
                        rows = conn.execute("SELECT * FROM books WHERE id=?", (book_id,)).fetchall()
                    else:
                        rows = conn.execute("SELECT * FROM books ORDER BY id").fetchall()
                for row in rows:
                    for hit in search_chapters(json.loads(row["chapters_json"]), keyword):
                        results.append({"book_id": row["id"], "book_title": row["title"], **hit})
                        if len(results) >= 50:
                            break
                return self._send(200, {"keyword": keyword, "results": results})

            m = re.fullmatch(r"/api/books/(\d+)/content", path)
            if m:
                with connect_db() as conn:
                    row = conn.execute("SELECT * FROM books WHERE id=?", (m.group(1),)).fetchone()
                if not row:
                    return self._error(404, "书籍不存在")
                chapters = json.loads(row["chapters_json"])
                return self._send(200, {
                    "book": book_to_summary(row),
                    "chapters": [{"title": c["title"], "length": len(c["text"])} for c in chapters],
                })

            m = re.fullmatch(r"/api/books/(\d+)/chapter/(\d+)", path)
            if m:
                with connect_db() as conn:
                    row = conn.execute("SELECT * FROM books WHERE id=?", (m.group(1),)).fetchone()
                if not row:
                    return self._error(404, "书籍不存在")
                chapters = json.loads(row["chapters_json"])
                idx = int(m.group(2))
                if idx < 0 or idx >= len(chapters):
                    return self._error(404, "章节不存在")
                return self._send(200, {"title": chapters[idx]["title"], "text": chapters[idx]["text"]})

            m = re.fullmatch(r"/api/books/(\d+)/(notes|bookmarks)", path)
            if m:
                with connect_db() as conn:
                    rows = conn.execute(f"SELECT * FROM {m.group(2)} WHERE book_id=? ORDER BY id DESC", (m.group(1),)).fetchall()
                return self._send(200, {m.group(2): [dict(r) for r in rows]})

            return self._error(404, "未找到接口")
        except Exception as exc:
            return self._error(500, str(exc))

    def do_POST(self):
        path = urlparse(self.path).path
        try:
            if path == "/api/settings":
                data = self._body_json()
                allowed = set(DEFAULT_SETTINGS)
                with connect_db() as conn:
                    for k, v in data.items():
                        if k in allowed:
                            conn.execute("INSERT OR REPLACE INTO settings(key,value) VALUES(?,?)", (k, str(v)))
                return self._send(200, {"ok": True})

            if path == "/api/checkin":
                data = self._body_json()
                seconds = max(0, min(300, int(data.get("seconds", 0))))
                today = today_str()
                with connect_db() as conn:
                    conn.execute(
                        "INSERT INTO checkins(day,seconds,last_date) VALUES(?,?,?) "
                        "ON CONFLICT(day) DO UPDATE SET seconds=seconds+excluded.seconds",
                        (today, seconds, today),
                    )
                return self._send(200, {"ok": True})

            if path == "/api/backup/import":
                added = import_backup(self._body_json())
                return self._send(200, {"ok": True, "added": added})

            if path == "/api/scan":
                data = self._body_json()
                added = scan_library(data.get("dir", ""), quiet=True)
                return self._send(200, {"ok": True, "added": added})

            if path == "/api/import":
                length = int(self.headers.get("Content-Length", 0))
                raw = self.rfile.read(length)
                boundary_m = re.search(rb"boundary=([^;]+)", self.headers.get("Content-Type", "").encode())
                if not boundary_m:
                    return self._error(400, "缺少上传表单")
                boundary = boundary_m.group(1).strip()
                name_m = re.search(rb'filename="([^"]+)"', raw)
                if not name_m:
                    return self._error(400, "未找到文件名")
                filename = Path(unquote(name_m.group(1).decode("utf-8", errors="replace"))).name
                if Path(filename).suffix.lower() not in SUPPORTED_EXTS:
                    return self._error(400, "仅支持 TXT / Markdown / EPUB")
                start = raw.find(b"\r\n\r\n", name_m.end()) + 4
                end = raw.rfind(b"\r\n--" + boundary)
                payload = raw[start:end]
                DATA_DIR.mkdir(parents=True, exist_ok=True)
                target = DATA_DIR / "imported" / filename
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(payload)
                with connect_db() as conn:
                    book_id = import_file(target, conn=conn, quiet=True)
                    title = conn.execute("SELECT title FROM books WHERE id=?", (book_id,)).fetchone()["title"] if book_id else ""
                return self._send(200, {"ok": bool(book_id), "title": title})

            m = re.fullmatch(r"/api/books/(\d+)/progress", path)
            if m:
                data = self._body_json()
                with connect_db() as conn:
                    row = conn.execute("SELECT chapter_count FROM books WHERE id=?", (m.group(1),)).fetchone()
                    if not row:
                        return self._error(404, "书籍不存在")
                    chapter = max(0, min(row["chapter_count"] - 1, int(data.get("chapter", 0))))
                    scroll = max(0, float(data.get("scroll", 0)))
                    progress = data.get("progress")
                    if progress is None:
                        progress = (chapter + 1) / max(1, row["chapter_count"])
                    progress = max(0.0, min(1.0, float(progress)))
                    conn.execute(
                        "UPDATE books SET last_chapter=?, last_scroll=?, progress=?, last_read=? WHERE id=?",
                        (chapter, scroll, progress, now_str(), m.group(1)),
                    )
                return self._send(200, {"ok": True})

            m = re.fullmatch(r"/api/books/(\d+)/(notes|bookmarks)", path)
            if m:
                data = self._body_json()
                table = m.group(2)
                if table == "notes":
                    quote = str(data.get("quote", "")).strip()
                    if len(quote) < 2:
                        return self._error(400, "划线内容过短")
                    with connect_db() as conn:
                        conn.execute(
                            "INSERT INTO notes(book_id,chapter,quote,thought,created_at) VALUES(?,?,?,?,?)",
                            (m.group(1), int(data.get("chapter", 0)), quote[:2000],
                             str(data.get("thought", ""))[:2000], now_str()),
                        )
                else:
                    with connect_db() as conn:
                        conn.execute(
                            "INSERT INTO bookmarks(book_id,chapter,scroll,label,created_at) VALUES(?,?,?,?,?)",
                            (m.group(1), int(data.get("chapter", 0)), float(data.get("scroll", 0)),
                             str(data.get("label", ""))[:100], now_str()),
                        )
                return self._send(200, {"ok": True})

            return self._error(404, "未找到接口")
        except Exception as exc:
            return self._error(500, str(exc))

    def do_DELETE(self):
        path = urlparse(self.path).path
        m = re.fullmatch(r"/api/books/(\d+)", path)
        if m:
            with connect_db() as conn:
                conn.execute("DELETE FROM notes WHERE book_id=?", (m.group(1),))
                conn.execute("DELETE FROM bookmarks WHERE book_id=?", (m.group(1),))
                conn.execute("DELETE FROM books WHERE id=?", (m.group(1),))
            return self._send(200, {"ok": True})
        m = re.fullmatch(r"/api/(notes|bookmarks)/(\d+)", path)
        if m:
            with connect_db() as conn:
                conn.execute(f"DELETE FROM {m.group(1)} WHERE id=?", (m.group(2),))
            return self._send(200, {"ok": True})
        return self._error(404, "未找到接口")


def main():
    parser = argparse.ArgumentParser(description=f"{APP_NAME} · 本地电子书阅读器")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机）")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"端口（默认 {DEFAULT_PORT}）")
    parser.add_argument("--library", default="", help="启动时自动扫描导入的书本目录")
    parser.add_argument("--no-browser", action="store_true", help="不自动打开浏览器")
    parser.add_argument("--verbose", action="store_true", help="输出访问日志")
    args = parser.parse_args()

    init_db()
    if args.library:
        count = scan_library(args.library)
        print(f"[墨卷] 目录扫描完成，新增 {count} 本")
    elif len(sys.argv) == 1:
        recent = DATA_DIR / "imported"
        if recent.is_dir():
            count = scan_library(recent, quiet=True)
            if count:
                print(f"[墨卷] 自动收录 {count} 本")

    server = ThreadingHTTPServer((args.host, args.port), Handler)
    server.verbose = args.verbose
    url = f"http://{args.host}:{args.port}/"
    print(f"[墨卷] 已启动：{url}")
    print(f"[墨卷] 数据存储：{DATA_DIR}   (Ctrl+C 退出)")
    if not args.no_browser:
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\n[墨卷] 已退出")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
