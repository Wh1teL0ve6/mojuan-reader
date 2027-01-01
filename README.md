# 墨卷 · MoJuan

> 本地电子书阅读器 —— 导入、管理、阅读你电脑里的 TXT / Markdown / EPUB 书籍。
> 纯 Python 标准库 + 内置网页界面，**零第三方依赖**，数据全部留在本机。

---

## ✨ 这是什么

一个跑在你自己电脑上的电子书阅读器：启动后在浏览器中打开本地页面即可阅读（不是桌面封装应用，无需安装）。

- **书架**：导入书籍或扫描本机目录批量收录；按书名、作者即时检索
- **全文搜索**：在书架输入关键词回车，跨全部书籍定位命中章节，点击直达
- **阅读**：章节目录导航、上一章 / 下一章、专注模式
- **排版**：四种纸色（宣纸 / 墨夜 / 青瓷 / 羊皮）、字号、行距可调
- **进度**：阅读位置自动保存，下次打开接着读
- **划线笔记与书签**：选中正文即可划线、记想法；书签按章节记录
- **阅读打卡**：累计阅读天数与时长统计
- **数据备份**：一键导出书架、进度、笔记、书签与设置为 JSON，换电脑可导入恢复

界面走宣纸书房路线，正文居中、留白宽裕，长时间阅读不累眼。

---

## 🚀 快速开始

**要求**：Python 3.8+（无需 pip 安装任何包）

```bash
# macOS / Linux
./start.sh

# Windows：双击 start.bat，或在命令行运行
python app.py
```

启动后会自动打开浏览器访问 `http://127.0.0.1:8765/`。

也可以直接运行并指定参数：

```bash
python3 app.py --port 8765 --library ~/Books   # 启动时扫描导入该目录
python3 app.py --no-browser                     # 不自动打开浏览器
```

### 首次使用

1. 点击 **导入书籍** 选择 TXT / Markdown / EPUB 文件，或 **扫描导入目录** 输入本机目录批量收录
2. 点击任意书卡进入阅读
3. 阅读进度、划线笔记与书签会自动保存在本机数据目录

---

## 📦 支持格式

| 格式 | 扩展名 | 解析能力 |
| --- | --- | --- |
| EPUB | `.epub` | OPF 元数据（书名 / 作者）、spine 章节正文抽取 |
| TXT | `.txt` | 编码自动识别（UTF-8 / GB18030 / Big5 等）、按章节标题智能分章 |
| Markdown | `.md` `.markdown` | 同 TXT，支持 `#` 标题分章 |

> 暂不支持 MOBI / AZW3 / PDF，如需阅读请先转换为 EPUB 或 TXT。

---

## 🗂 项目结构

```
mojuan-reader/
├── app.py                    # 全部逻辑：解析、数据库、HTTP 服务与内置网页界面
├── start.sh                  # macOS / Linux 启动脚本
├── start.bat                 # Windows 一键启动
├── tests/
│   └── test_app.py           # 标准库 unittest 自动化测试
├── .github/workflows/
│   └── test.yml              # GitHub Actions：push / PR 时自动跑测试
├── LICENSE
└── README.md
```

运行期数据默认写入 `~/.mojuan/`（可用环境变量 `MOJUAN_DATA` 修改）：

- `mojuan.db` —— SQLite 数据库（书架、章节、进度、笔记、书签、设置、打卡）
- `imported/` —— 通过网页导入的书籍文件副本

---

## 🔌 API 一览

| 方法 | 路径 | 作用 |
| --- | --- | --- |
| `GET` | `/api/books` | 书架列表 |
| `GET` | `/api/books/<id>/content` | 书籍信息与章节目录 |
| `GET` | `/api/books/<id>/chapter/<n>` | 章节正文 |
| `GET` | `/api/search?q=<关键词>` | 全文搜索（可加 `book_id` 限定单本） |
| `GET` | `/api/backup/export` | 导出全部数据为 JSON 备份 |
| `POST` | `/api/backup/import` | 导入 JSON 备份恢复 |
| `POST` | `/api/import` | 上传导入书籍 |
| `POST` | `/api/scan` | 扫描本机目录导入 |
| `POST` | `/api/books/<id>/progress` | 保存阅读进度 |
| `GET`/`POST` | `/api/books/<id>/notes` | 划线笔记 |
| `GET`/`POST` | `/api/books/<id>/bookmarks` | 书签 |
| `DELETE` | `/api/books/<id>` | 移出书架（不删除原始文件） |
| `GET`/`POST` | `/api/settings` | 读取 / 保存排版设置 |
| `GET` | `/api/stats` | 阅读统计 |

---

## 🧪 测试

```bash
python3 -m unittest discover -s tests -v
```

---

## 🛡 隐私

- 服务默认只监听 `127.0.0.1`，不对外网暴露
- 不联网、不上传、不采集任何数据
- 书籍内容与阅读记录全部保存在本地数据目录

---

## 📄 License

MIT
