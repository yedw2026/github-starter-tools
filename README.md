# GitHub 软件管家 · 图形版

> **离线 GitHub 开源软件目录检索工具** · 一次抓取，本地秒查，断网也能用，避开网络高峰。
> An offline, zero-dependency desktop tool to fetch and search GitHub repository metadata — browse popular open-source projects without repeated network calls.

![界面预览](docs/preview.png)

配套公众号「GitHub 实战入门系列」第一篇《建立源码库》。由 AI 按需求生成，**纯 Python 标准库、零第三方依赖**，Windows / macOS / Linux 通用。抓的是软件目录与元数据（名称、star、许可、语言、简介），**不是**整套源码；界面只监听本机 `127.0.0.1`，不联网搜索、不上传。

## 三步上手 · Quick Start

1. **启动**：Windows 双击 `启动GitHub管家.bat`（自动查找 Python，无需配 PATH）；或命令行 `python app.py`。
2. **抓取 / 检索**：在「抓取」页勾选分类、点「开始抓取」，把目录存到本地；之后在「搜索」页输关键词，本地秒查。
3. **省心设置**：在「更新与时段」页限定联网时段、开启空闲自动更新，避开网络高峰。

```bash
# 也可单独使用命令行引擎
python fetch_github.py fetch
python fetch_github.py query "视频压缩"
python gitup.py search "离线索引"
python gitup.py status
```

## 核心功能 · Features

| 功能 | 说明 |
|---|---|
| 选分类抓取 | 12 类关键词 + star 阈值，6.2 秒限速与 403/429 退避，进度条 + 实时日志 + 随时停止 |
| 离线全文检索 | SQLite FTS5 + 中文二元组分词，full / path / dir 三模式，增量索引 |
| 正文提取 | 零依赖提取 txt / md / html / docx / xlsx / pptx / odt / 文本型 PDF 正文 |
| 分面统计 | 分类 / 语言 / 许可命中分布，文件类型与索引模式统计，点选即筛选 |
| 存放与迁移 | 数据目录可改到任意盘、可整体拷走备份 |
| 上网时段 | 每日定时、限定联网窗口（含跨夜）、空闲检测、联网前检测、可选 Token / 代理 |

## 运行环境 · Requirements

- **Python 3.8+**，仅标准库，无需 `pip install`。
- **Windows**：双击 `启动GitHub管家.bat`，启动器依次在 PATH、常见安装目录、用户目录自动查找 `pythonw.exe`；找不到时安装 Python 并勾选「Add Python to PATH」。
- **界面窗口**：Windows 优先用 Microsoft Edge 无边框应用窗口，找不到 Edge 自动退回默认浏览器。
- **macOS / Linux**：`python3 app.py`，用默认浏览器打开提示的本机地址。

## 文件一览 · Files

| 文件 | 作用 |
|---|---|
| `app.py` | 本地界面服务、任务调度、目录浏览、分面统计 |
| `ui.html` | 六标签页界面（搜索 / 抓取 / 本地文档 / 存放设置 / 更新与时段 / 日志） |
| `fetch_github.py` | GitHub 元数据抓取引擎 |
| `gitup.py` | SQLite FTS5 离线全文索引引擎 |
| `extract_text.py` | 零依赖文档正文提取 |
| `启动GitHub管家.bat` / `调试启动.bat` | 一键启动 / 带控制台排错 |
| `使用说明.txt` | 六个标签页的详细操作说明 |

## 关键词 · Keywords

offline GitHub search, GitHub repository metadata, offline full-text search, SQLite FTS5, Chinese tokenizer, local index, zero dependency, Python desktop GUI, document text extraction, PDF/DOCX extraction, facet search, 离线索引, 本地全文检索, 开源软件目录, 图形界面, 免登录

## 说明 · Notes

- 抓取的是公开元数据（名称、star、许可、语言、描述、更新日期），不下载仓库源码；`GITHUB_TOKEN` 可选，不设置受未认证配额限制。
- 扫描件 PDF、老版二进制 .doc/.xls、加密文档无法提取正文，仍可按文件名命中，不报错。
- 索引数据、日志、配置不入库，见 `.gitignore`；源码已脱敏，不含任何本机路径或账户信息。

## 许可 · License

MIT —— 详见 [LICENSE](LICENSE)。个人学习交流使用，转载请注明出处。
