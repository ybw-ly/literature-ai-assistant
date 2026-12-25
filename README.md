# litlib —— 学术文献库的本地 AI 层

配套 **Zotero 10**（本机装在 `<DRIVE>\Zotero\app`，数据库 `<DRIVE>\Zotero\data`）。

Zotero 负责「收藏、整理、引用」；litlib 负责 Zotero 不做的三件事：
**全书全文检索（带页码）**、**整本摘要/研究缺口**、**把已有 PDF 批量推进 Zotero**。

---

## 命令

```bash
# 看库里有什么
C:/py/python.exe litlib.py status

# 索引（默认扫 Zotero storage + 学术论文与资料 + 数学）
C:/py/python.exe litlib.py index
C:/py/python.exe litlib.py index --dir "<DRIVE>/papers" --rebuild

# 全文检索（跨所有书/论文，返回页码）
C:/py/python.exe litlib.py search "Riemannian metric" -n 5

# 看某本书某几页的原文
C:/py/python.exe litlib.py show 42 --pages 3-5

# AI 摘要（note / method / critique / gap）
C:/py/python.exe litlib.py summarize 42 --style note
C:/py/python.exe litlib.py summarize 42 --style gap --max-chars 30000

# 找文献（arXiv 按相关性 + OpenAlex 按相关性，带被引数）
C:/py/python.exe litlib.py find "Riemannian manifold curvature" -n 10
C:/py/python.exe litlib.py find "sheaf cohomology" -n 10 --add 2 5   # 把第 2、5 条写成 RIS

# 新文献入库（DOI / arXiv）
C:/py/python.exe litlib.py add doi:10.1007/978-1-4612-4186-2
C:/py/python.exe litlib.py add arxiv:2401.12345

# 把摘要 Markdown 转成织的笔记（.weave.json）
C:/py/python.exe litlib.py toweave notes/xxx_note.md

# 把索引里的书连同 PDF/EPUB 推进 Zotero（Zotero 必须开着）
C:/py/python.exe litlib.py push --batch 8

# BibTeX 导出
C:/py/python.exe litlib.py bib --out library.bib
```

`summarize` 的 AI 后端按顺序自动选：`config.json` → **本地 Lumina**（`127.0.0.1:31821`，
无需凭证）→ **DeepSeek**（key 复用译书那条）。DeepSeek 会带 `reasoning_effort=none`
关掉思考链，否则成本涨约 80 倍。产物写到 `notes/`。

> ⚠️ **2026-11-23 实测：两条 DeepSeek key 都返回 401 失效**，本地 Lumina 未启动
> → `summarize` 当前不可用。启动 Lumina（桌面快捷方式）或换一条有效 key 即可恢复。
> 换 key 只需改 `deepseek_key.py` 里那一行，或写 `config.json`（见 `config.example.json`）。

## 设计约束（改之前先看）

| 约束 | 原因 |
|---|---|
| **绝不写 `zotero.sqlite`** | Zotero 运行时持有 WAL 锁，直写会损坏库。读的时候先复制到临时目录。 |
| 只用 Zotero 的 **connector 本地 API**（`127.0.0.1:23119`）写入 | 这是官方给浏览器插件用的通道，不会破坏数据库 |
| `X-Metadata` 头必须 `ensure_ascii=True` | HTTP 头只能装 latin-1，中文路径不转义会 `UnicodeEncodeError` |
| FTS5 用 **trigram** 分词 | 中英混排都能子串匹配；代价是查询至少 3 字符 |
| **默认目录不含 `<DRIVE>\Zotero\data\storage`** | 那里是 Zotero 的导入副本，和 G: 原文件是同一本书；一起索引会造成整库重复（2026-11-23 踩过，删了 160 条重复） |
| 扫描件（无文本层）单独标记 `no_text` | 这类书要先用 contact_sheet + 视觉读，别指望检索 |

## 已知局限

- 扫描版 PDF（本库 18 本，含 Rudin / Kreyszig / Needham / Evans）没有文本层，
  检索不到，`summarize` 会拒绝执行 —— 这是源文件问题，不是索引 bug。
- `push` 只在**条目入库成功**时记账，附件失败不会重推条目（避免重复），
  但该条也**不会**自动补附件；要补就手动把文件拖到该条目上。
- 不处理 Zotero 的笔记/标签同步，那些在 Zotero 里做。
