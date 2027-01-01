import os
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
os.environ.setdefault("MOJUAN_DATA", tempfile.mkdtemp(prefix="mojuan-test-"))

import app  # noqa: E402


class TestTextTools(unittest.TestCase):
    def test_decode_gb18030(self):
        self.assertEqual(app.decode_text("墨卷".encode("gb18030")), "墨卷")

    def test_decode_utf8_bom(self):
        self.assertEqual(app.decode_text("墨卷".encode("utf-8-sig")), "墨卷")

    def test_clean_text(self):
        self.assertEqual(app.clean_text("a\r\n\r\n\r\nb  \n"), "a\n\nb")

    def test_split_chapters_by_heading(self):
        text = "第一章 开始\n内容一\n\n第二章 继续\n内容二"
        chapters = app.split_chapters(text)
        self.assertEqual([c["title"] for c in chapters], ["第一章 开始", "第二章 继续"])
        self.assertIn("内容一", chapters[0]["text"])

    def test_split_chapters_markdown(self):
        chapters = app.split_chapters("# 标题一\n正文\n\n# 标题二\n正文二")
        self.assertEqual(len(chapters), 2)

    def test_split_chapters_no_heading(self):
        chapters = app.split_chapters("只有一段正文。")
        self.assertEqual(len(chapters), 1)
        self.assertIn("正文", chapters[0]["text"])

    def test_html_extractor_skips_script(self):
        ex = app._HTMLTextExtractor()
        ex.feed("<title>题</title><p>正文</p><script>evil()</script>")
        self.assertEqual(ex.page_title(), "题")
        self.assertIn("正文", ex.text())
        self.assertNotIn("evil", ex.text())


class TestParseBook(unittest.TestCase):
    def test_parse_txt(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "book.txt"
            p.write_text("我的书\n第一章 开始\n内容\n第二章 继续\n内容二", encoding="utf-8")
            title, author, chapters = app.parse_book(p)
            self.assertEqual(title, "我的书")
            self.assertGreaterEqual(len(chapters), 2)

    def test_parse_epub(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "book.epub"
            with zipfile.ZipFile(p, "w") as zf:
                zf.writestr(
                    "META-INF/container.xml",
                    '<?xml version="1.0"?><container><rootfiles>'
                    '<rootfile full-path="OEBPS/content.opf"/></rootfiles></container>',
                )
                zf.writestr(
                    "OEBPS/content.opf",
                    "<package><metadata><dc:title>测试书</dc:title>"
                    "<dc:creator>作者</dc:creator></metadata>"
                    '<manifest><item id="c1" href="c1.xhtml" media-type="application/xhtml+xml"/></manifest>'
                    '<spine><itemref idref="c1"/></spine></package>',
                )
                zf.writestr("OEBPS/c1.xhtml", "<html><head><title>第一章</title></head><body><p>正文内容</p></body></html>")
            title, author, chapters = app.parse_book(p)
            self.assertEqual(title, "测试书")
            self.assertEqual(author, "作者")
            self.assertIn("正文内容", chapters[0]["text"])


class TestSearchAndBackup(unittest.TestCase):
    def test_search_chapters(self):
        chapters = [
            {"title": "第一章", "text": "春江花月夜，江流宛转绕芳甸。"},
            {"title": "第二章", "text": "无关内容"},
        ]
        hits = app.search_chapters(chapters, "花月")
        self.assertEqual(len(hits), 1)
        self.assertEqual(hits[0]["chapter"], 0)
        self.assertIn("花月", hits[0]["snippet"])
        self.assertEqual(app.search_chapters(chapters, ""), [])
        self.assertEqual(app.search_chapters(chapters, "不存在"), [])

    def _memory_conn(self):
        conn = sqlite3.connect(":memory:")
        conn.row_factory = sqlite3.Row
        conn.executescript(app.SCHEMA)
        for k, v in app.DEFAULT_SETTINGS.items():
            conn.execute("INSERT INTO settings(key,value) VALUES(?,?)", (k, v))
        return conn

    def test_backup_roundtrip(self):
        src = self._memory_conn()
        src.execute(
            "INSERT INTO books(title,author,path,fingerprint,fmt,size,total_chars,chapter_count,chapters_json,added_at)"
            " VALUES(?,?,?,?,?,?,?,?,?,?)",
            ("书", "作者", "/tmp/b.txt", "fp1", "txt", 10, 4, 1,
             '[{"title":"第一章","text":"正文"}]', app.now_str()),
        )
        src.execute(
            "INSERT INTO notes(book_id,chapter,quote,thought,created_at) VALUES(?,?,?,?,?)",
            (1, 0, "正文", "想法", app.now_str()),
        )
        src.commit()
        data = app.export_backup(conn=src)
        self.assertEqual(data["app"], "mojuan")
        self.assertEqual(len(data["books"]), 1)

        dst = self._memory_conn()
        self.assertEqual(app.import_backup(data, conn=dst), 1)
        # 再次导入同指纹书籍应跳过
        self.assertEqual(app.import_backup(data, conn=dst), 0)
        row = dst.execute("SELECT title FROM books").fetchone()
        self.assertEqual(row["title"], "书")
        self.assertEqual(dst.execute("SELECT COUNT(*) FROM notes").fetchone()[0], 2)

    def test_import_backup_rejects_foreign(self):
        with self.assertRaises(ValueError):
            app.import_backup({"app": "other"}, conn=self._memory_conn())


if __name__ == "__main__":
    unittest.main()
