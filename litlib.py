#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""litlib.py —— 学术文献库的本地 AI 层（Zotero 7 配套）

设计原则
--------
1. **Zotero 是唯一权威元数据库**，本工具只读它、绝不写 zotero.sqlite。
2. 本工具自己维护一份「全文索引 + 页码定位」，因为 Zotero 不做正文检索。
3. 所有 AI 调用都走 DeepSeek（key 复用译书那条），可关闭。

用法
----
    C:/py/python.exe litlib.py status
    C:/py/python.exe litlib.py index                       # 增量索引默认目录
    C:/py/python.exe litlib.py index --dir "<DRIVE>/papers" --rebuild
    C:/py/python.exe litlib.py search "cohomology sheaf" -n 10
    C:/py/python.exe litlib.py show 42 --pages 3-5
    C:/py/python.exe litlib.py summarize 42 --style note
    C:/py/python.exe litlib.py add doi:10.1007/978-1-4612-4186-2
    C:/py/python.exe litlib.py add arxiv:2401.12345
    C:/py/python.exe litlib.py sync                        # 从 Zotero 读元数据
    C:/py/python.exe litlib.py bib --out library.bib
"""

import argparse
import concurrent.futures as futures
import json
import os
import re
import shutil
import sqlite3
import sys
import tempfile
import time
import unicodedata
from pathlib import Path

sys.stdout.reconfigure(encoding="utf-8", errors="replace")
sys.stderr.reconfigure(encoding="utf-8", errors="replace")

# ---------------------------------------------------------------------------
# 路径常量
# ---------------------------------------------------------------------------
ROOT = Path(__file__).resolve().parent
DATA = ROOT / "data"
DB_PATH = DATA / "litlib.db"
INBOX = ROOT / "inbox"
NOTES = ROOT / "notes"

ZOTERO_DATA = Path(os.environ.get("LITLIB_ZOTERO_DATA", r"<DRIVE>\Zotero\data"))
ZOTERO_STORAGE = ZOTERO_DATA / "storage"
ZOTERO_SQLITE = ZOTERO_DATA / "zotero.sqlite"

# ⚠️ 不要把 ZOTERO_STORAGE 放进来：那里面是 Zotero 导入时复制的副本，
# 与 G: 的原文件是同一本书，一起索引会产生整库重复条目（2026-11-23 踩过）。
DEFAULT_DIRS = [
    Path(r"<DRIVE>\新建文件夹\电子书\学术论文与资料"),
    Path(r"<DRIVE>\新建文件夹\电子书\数学"),
]

KEY_SCRIPT = Path(r"<WORKSPACE>\agentworkplace2\skills\epub-translate-batch\scripts\deepseek_key.py")

BOOK_EXT = {".pdf", ".epub", ".djvu"}
MIN_TEXT_CHARS = 200          # 低于此数提示文本较少，非零仍可检索
CHUNK_CHARS = 6000            # 送给模型的单块字符数


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------
def norm(t: str) -> str:
    """压掉多余空白，保留段落边界。"""
    t = t.replace("\r\n", "\n").replace("\r", "\n")
    t = re.sub(r"[ \t\u00a0\u3000]+", " ", t)
    t = re.sub(r"\n{3,}", "\n\n", t)
    return t.strip()


def slugify(s: str, limit: int = 60) -> str:
    s = unicodedata.normalize("NFKC", s)
    s = re.sub(r"[\\/:*?\"<>|\n\r\t]+", "_", s)
    s = re.sub(r"\s+", " ", s).strip(" ._")
    return (s[:limit] or "untitled")


def human(n: int) -> str:
    for unit in ("", "K", "M", "G"):
        if n < 1000:
            return f"{n:.0f}{unit}"
        n /= 1000.0
    return f"{n:.0f}T"


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------
def connect() -> sqlite3.Connection:
    DATA.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript("""
        PRAGMA journal_mode=WAL;
        CREATE TABLE IF NOT EXISTS docs(
            id INTEGER PRIMARY KEY,
            path TEXT UNIQUE NOT NULL,
            kind TEXT,
            title TEXT, subtitle TEXT, authors TEXT, year TEXT,
            venue TEXT, doi TEXT, isbn TEXT, language TEXT,
            pages INTEGER, chars INTEGER, mtime REAL,
            indexed_at REAL, source TEXT, flags TEXT
        );
        CREATE TABLE IF NOT EXISTS pages(
            doc_id INTEGER, page INTEGER, text TEXT,
            PRIMARY KEY(doc_id, page)
        );
        CREATE VIRTUAL TABLE IF NOT EXISTS fulltext USING fts5(
            body, doc_id UNINDEXED, page UNINDEXED, tokenize='trigram'
        );
        CREATE INDEX IF NOT EXISTS idx_docs_doi ON docs(doi);
    """)
    return con


# ---------------------------------------------------------------------------
# 文本抽取
# ---------------------------------------------------------------------------
def extract_pdf(path: Path):
    try:
        import pymupdf as fitz          # PyMuPDF >= 1.24
    except ImportError:
        import fitz
    pages = []
    with fitz.open(path) as doc:
        meta = dict(doc.metadata or {})
        for p in doc:
            pages.append(norm(p.get_text("text")))
    return pages, meta


_TAG_RE = re.compile(r"<[^>]+>")
_SCRIPT_RE = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.S | re.I)


def extract_epub(path: Path):
    import zipfile
    from html import unescape
    pages = []
    meta = {}
    with zipfile.ZipFile(path) as z:
        names = z.namelist()
        opf = next((n for n in names if n.lower().endswith(".opf")), None)
        if not opf:
            raise ValueError("EPUB 缺少 OPF 元数据")
        if opf:
            raw = z.read(opf).decode("utf-8", "replace")
            m = re.search(r"<dc:title[^>]*>(.*?)</dc:title>", raw, re.S | re.I)
            if m:
                meta["title"] = unescape(m.group(1).strip())
            m = re.search(r"<dc:creator[^>]*>(.*?)</dc:creator>", raw, re.S | re.I)
            if m:
                meta["author"] = unescape(m.group(1).strip())
        docs = [n for n in names if n.lower().endswith((".xhtml", ".html", ".htm"))]
        if not docs:
            raise ValueError("EPUB 没有 HTML 正文页")
        docs.sort()
        for n in docs:
            if re.search(r"(toc|nav|cover|titlepage)\.", n, re.I):
                continue
            raw = z.read(n).decode("utf-8", "replace")
            raw = _SCRIPT_RE.sub(" ", raw)
            txt = unescape(_TAG_RE.sub(" ", raw))
            txt = norm(txt)
            if txt:
                pages.append(txt)
    return pages, meta


def extract(path: Path):
    ext = path.suffix.lower()
    if ext == ".pdf":
        return extract_pdf(path)
    if ext == ".epub":
        return extract_epub(path)
    raise ValueError(f"不支持的格式: {ext}")


# ---------------------------------------------------------------------------
# 元数据
# ---------------------------------------------------------------------------
DOI_RE = re.compile(r"\b10\.\d{4,9}/[-._;()/:A-Za-z0-9]+")
YEAR_RE = re.compile(r"\b(1[5-9]\d{2}|20\d{2})\b")


def find_doi(pages, meta) -> str:
    for key in ("doi", "DOI", "subject"):
        v = (meta.get(key) or "").strip()
        m = DOI_RE.search(v)
        if m:
            return m.group(0).rstrip(".,;)")
    head = "\n".join(pages[:2])
    m = DOI_RE.search(head)
    return m.group(0).rstrip(".,;)") if m else ""


_BY_RE = re.compile(r"^\(by\s+([^)]+)\)\s*(.+)$", re.I)
_ZLIB_RE = re.compile(r"\(?\s*z[\-\s]?lib[a-z.]*(?:\.org|\.site|\.com)?[^)]*\)?", re.I)


def clean_title(raw: str):
    """清掉下载站残留：'(by 作者) 书名 714289 (z Lib.org) ( 1)' → (书名, 作者)"""
    s = (raw or "").strip()
    hint = None
    m = _BY_RE.match(s)
    if m:
        hint, s = m.group(1).strip(), m.group(2)
    s = _ZLIB_RE.sub(" ", s)
    s = re.sub(r"\(\s*\)", " ", s)
    s = re.sub(r"\s*\(\s*\d+\s*\)\s*$", "", s)     # 尾部 ( 1)
    s = re.sub(r"\s+\d{5,}\s*$", "", s)            # 尾部下载站编号
    s = re.sub(r"\s+", " ", s).strip(" -–—:.")
    return s, hint


def clean_filename_title(path: Path) -> str:
    s = path.stem
    s = re.sub(r"^\s*(?:\d{1,3}|[sS]\d{1,2})\s*[-–—._]?\s+", "", s)
    s = re.sub(r"[_]+", " ", s)
    s = re.sub(r"\s*\(z-lib(?:rary)?\.\w+\)\s*", " ", s, flags=re.I)
    s = re.sub(r"\s*\((?:epub|pdf|azw3|mobi)\)\s*", " ", s, flags=re.I)
    return s.strip(" .-–—")


JUNK_AUTHORS = {
    "administrador", "administrator", "admin", "blodie", "someauthor", "alex",
    "bos", "yangzhishang", "user", "owner", "unknown", "author", "dell", "hp",
}


def is_junk_author(a: str) -> bool:
    a = (a or "").strip()
    if not a:
        return True
    if _ZLIB_RE.search(a) or re.search(r"\d{5,}", a):
        return True
    if re.fullmatch(r"[a-z0-9._\-]+", a):        # PDF 制作者用户名
        return True
    return a.lower() in JUNK_AUTHORS


def title_is_junk(t: str) -> bool:
    if not t:
        return True
    t2 = t.strip().lower()
    if t2 in {"untitled", "unknown", "microsoft word", "document", "no title"}:
        return True
    if re.fullmatch(r"[\W_]+", t2):
        return True
    if re.fullmatch(r"\d{9,13}(\.\w+)?", t2):      # 标题其实是 ISBN / 编号
        return True
    # 扫描/打印设备留下的元数据标题
    if re.search(r"full page fax|fax print|^\s*scan(ned)?\b|slide \d|"
                 r"microsoft (word|powerpoint)|adobe acrobat|^untitled|^print$|"
                 r"ssreader|\.(bmp|jpg|jpeg|png|tif|tiff)$|^title\.doc", t2):
        return True
    # LaTeX / 排版工具留下的内部文件名：book.dvi、main.tex、Z:\Books\...
    if re.search(r"\.(dvi|tex|aux|toc|tmp|out|log|ind)\b", t2):
        return True
    if re.match(r"^[a-z]:[\\/]", t2):
        return True
    if re.search(r"[\\/]", t):
        return True
    # 文件名式标题：全小写+下划线/连字符堆叠
    if "_" in t2 or (re.fullmatch(r"[a-z0-9\- ]{0,60}", t2) and t2.count(" ") < 1):
        return True
    return False


def crossref_lookup(doi: str, timeout: int = 25):
    import requests
    url = "https://api.crossref.org/works/" + doi.replace("/", "%2F")
    r = requests.get(url, timeout=timeout,
                     headers={"User-Agent": "litlib/1.0 (mailto:<EMAIL>)"})
    if r.status_code != 200:
        return None
    m = r.json().get("message", {})
    title = (m.get("title") or [""])[0]
    authors = []
    for a in m.get("author", []) or []:
        name = " ".join(x for x in [a.get("given"), a.get("family")] if x).strip()
        if name:
            authors.append(name)
    year = ""
    for k in ("published-print", "published-online", "issued", "created"):
        parts = (m.get(k) or {}).get("date-parts") or [[None]]
        if parts and parts[0] and parts[0][0]:
            year = str(parts[0][0])
            break
    return {
        "title": title,
        "authors": authors,
        "year": year,
        "venue": ((m.get("container-title") or [""])[0]
                  or (m.get("publisher") or "")),
        "doi": doi,
        "type": m.get("type", ""),
        "volume": m.get("volume", ""),
        "issue": m.get("issue", ""),
        "page": m.get("page", ""),
    }


# ---------------------------------------------------------------------------
# 索引
# ---------------------------------------------------------------------------
def iter_files(dirs):
    for d in dirs:
        d = Path(d)
        if not d.exists():
            print(f"  ! 目录不存在，跳过: {d}")
            continue
        for p in d.rglob("*"):
            if p.is_file() and p.suffix.lower() in BOOK_EXT:
                if p.name.startswith("."):
                    continue
                yield p


def index_one(path: Path, enrich: bool):
    st = path.stat()
    pages, meta = extract(path)
    total = sum(len(x) for x in pages)
    doi = find_doi(pages, meta)
    raw_title = (meta.get("title") or "").strip()
    title, hint = clean_title(raw_title) if raw_title else ("", None)
    if title_is_junk(title):
        title = clean_filename_title(path)
    authors = (meta.get("author") or meta.get("Author") or "").strip()
    if is_junk_author(authors):
        authors = ""
    if not authors and hint:
        authors = hint
    year = ""
    for key in ("creationDate", "date", "year"):
        m = YEAR_RE.search(str(meta.get(key) or ""))
        if m:
            year = m.group(1)
            break
    venue = ""
    if enrich and doi:
        try:
            cr = crossref_lookup(doi)
            # Springer/Wiley 的书里，正文页常带章节 DOI（book_3）；退一级取书名/作者
            if cr and cr.get("type") == "book-chapter" and re.search(r"_\d+$", doi):
                parent = re.sub(r"_\d+$", "", doi)
                cr2 = crossref_lookup(parent)
                if cr2:
                    cr = cr2
                    doi = parent
            if cr:
                title = cr["title"] or title
                if cr["authors"]:
                    authors = "; ".join(cr["authors"])
                year = cr["year"] or year
                venue = cr["venue"] or venue
            time.sleep(1.0)  # Crossref 礼貌间隔
        except Exception as e:
            print(f"  ! Crossref 失败 {doi}: {e}")
    return {
        "path": str(path),
        "kind": path.suffix.lower().lstrip("."),
        "title": title,
        "authors": authors,
        "year": year,
        "venue": venue,
        "doi": doi,
        "pages": len(pages),
        "chars": total,
        "mtime": st.st_mtime,
        "language": meta.get("language") or "",
        "flags": "no_text" if not total else ("short_text" if total < MIN_TEXT_CHARS else ""),
        "_pages": pages,
    }


def cmd_index(args):
    dirs = args.dir or [str(d) for d in DEFAULT_DIRS]
    con = connect()
    cur = con.execute("SELECT path, mtime FROM docs")
    known = {r["path"]: r["mtime"] for r in cur}
    files = list(iter_files(dirs))
    print(f"扫描到 {len(files)} 个候选文件，目录: {', '.join(dirs)}")

    todo = []
    for p in files:
        if args.rebuild or str(p) not in known or abs(known[str(p)] - p.stat().st_mtime) > 1:
            todo.append(p)
    print(f"需要索引 {len(todo)} 个（其余未变动）")
    if not todo:
        return

    ok = skip = fail = 0
    t0 = time.time()
    for i, p in enumerate(todo, 1):
        try:
            rec = index_one(p, args.enrich)
        except Exception as e:
            print(f"[{i}/{len(todo)}] ✗ {p.name}: {type(e).__name__}: {e}")
            fail += 1
            continue
        pages = rec.pop("_pages")
        if not rec["chars"]:
            print(f"[{i}/{len(todo)}] ⚠ 无文本层（扫描件，需 OCR）: {p.name}")
            skip += 1
        elif rec["chars"] < MIN_TEXT_CHARS:
            print(f"[{i}/{len(todo)}] 文本较短，已保留供检索: {p.name}")
        con.execute("""
            INSERT INTO docs(path, kind, title, authors, year, venue, doi, language,
                             pages, chars, mtime, indexed_at, source, flags)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(path) DO UPDATE SET
                kind=excluded.kind, title=excluded.title, authors=excluded.authors,
                year=excluded.year, venue=excluded.venue, doi=excluded.doi,
                language=excluded.language, pages=excluded.pages, chars=excluded.chars,
                mtime=excluded.mtime, indexed_at=excluded.indexed_at,
                source=excluded.source, flags=excluded.flags
        """, (rec["path"], rec["kind"], rec["title"], rec["authors"], rec["year"],
              rec["venue"], rec["doi"], rec["language"], rec["pages"], rec["chars"],
              rec["mtime"], time.time(), "scan", rec["flags"]))
        doc_id = con.execute("SELECT id FROM docs WHERE path=?", (rec["path"],)).fetchone()["id"]
        con.execute("DELETE FROM pages WHERE doc_id=?", (doc_id,))
        con.execute("DELETE FROM fulltext WHERE doc_id=?", (doc_id,))
        con.executemany("INSERT INTO pages(doc_id, page, text) VALUES(?,?,?)",
                        [(doc_id, i2 + 1, t) for i2, t in enumerate(pages)])
        con.executemany("INSERT INTO fulltext(body, doc_id, page) VALUES(?,?,?)",
                        [(t, doc_id, i2 + 1) for i2, t in enumerate(pages) if t])
        if i % 10 == 0:
            con.commit()
            print(f"[{i}/{len(todo)}] … {time.time()-t0:.0f}s 已用")
        ok += 1
    con.commit()
    print(f"\n完成：已入库 {ok}（含无文本 {skip}），失败 {fail}，耗时 {time.time()-t0:.0f}s")
    print(f"索引库: {DB_PATH}  ({human(DB_PATH.stat().st_size)})")
    con.close()
    if fail:
        raise SystemExit(1)


# ---------------------------------------------------------------------------
# 检索
# ---------------------------------------------------------------------------
def fts_query(q: str) -> str:
    terms = [t for t in re.split(r"\s+", q.strip()) if t]
    terms = [t.replace('"', '""') for t in terms]
    return " AND ".join(f'"{t}"' for t in terms)


def make_snippet(text: str, terms, width: int = 220) -> str:
    """按字符窗口取上下文——FTS5 的 snippet() 用 trigram 时窗口只有几十字符，不可用。"""
    low = text.lower()
    pos = -1
    for t in terms:
        i = low.find(t.lower())
        if i >= 0 and (pos < 0 or i < pos):
            pos = i
    if pos < 0:
        pos = 0
    start = max(0, pos - width // 3)
    frag = re.sub(r"\s+", " ", text[start:start + width])
    for t in sorted(terms, key=len, reverse=True):
        frag = re.sub(r"(?i)" + re.escape(t), lambda m: f"**{m.group(0)}**", frag)
    return ("…" if start > 0 else "") + frag + ("…" if start + width < len(text) else "")


def cmd_search(args):
    con = connect()
    q = args.query
    terms = [t for t in re.split(r"\s+", q.strip()) if t]
    if not terms:
        print("空查询")
        return
    short = any(len(t) < 3 for t in terms)
    rows = [] if short else con.execute("""
        SELECT f.doc_id, f.page, d.title, d.authors, d.year, d.path
        FROM fulltext f JOIN docs d ON d.id = f.doc_id
        WHERE fulltext MATCH ?
        ORDER BY bm25(fulltext)
        LIMIT ?
    """, (fts_query(q), args.limit * 6)).fetchall()
    fallback = False
    if not rows:
        # 与 FTS 的多词 AND 一致。短词和特殊字符做字面量匹配，避免 %、_ 扩大结果。
        terms = list(dict.fromkeys(terms))
        where = " AND ".join("instr(lower(p.text), lower(?)) > 0" for _ in terms)
        rows = con.execute(f"""
            SELECT p.doc_id, p.page, d.title, d.authors, d.year, d.path
            FROM pages p JOIN docs d ON d.id=p.doc_id
            WHERE {where}
            ORDER BY p.doc_id, p.page
            LIMIT ?
        """, (*terms, args.limit * 6)).fetchall()
        fallback = bool(rows)

    if not rows:
        print(f"没有命中：{q}")
        return
    if fallback:
        print("（短查询，按原文查找）\n" if short else "（全文索引无命中，按原文查找）\n")

    # 同一本书最多展示 3 段，避免一本书刷屏
    seen, shown = {}, []
    for r in rows:
        seen[r["doc_id"]] = seen.get(r["doc_id"], 0) + 1
        if seen[r["doc_id"]] > 3:
            continue
        shown.append(r)
        if len(shown) >= args.limit:
            break

    for r in shown:
        t = con.execute("SELECT text FROM pages WHERE doc_id=? AND page=?",
                        (r["doc_id"], r["page"])).fetchone()
        body = t["text"] if t else ""
        print(f"\n● {r['title']}  [{r['year'] or '?'}]  ({r['authors'] or '未知作者'})")
        print(f"  p.{r['page']}  {r['path']}")
        print(f"  {make_snippet(body, terms)}")


def cmd_show(args):
    con = connect()
    d = resolve_doc(con, args.doc)
    rows = con.execute("SELECT page, text FROM pages WHERE doc_id=? ORDER BY page", (d["id"],)).fetchall()
    lo, hi = parse_pages(args.pages, [r["page"] for r in rows])
    print(f"# {d['title']}  [{d['year'] or '?'}] {d['authors']}\n")
    for r in rows:
        if lo <= r["page"] <= hi:
            print(f"--- p.{r['page']} ---")
            print(r["text"][: args.chars])


def resolve_doc(con, ident):
    r = con.execute("SELECT * FROM docs WHERE id=?", (ident,)).fetchone() if str(ident).isdigit() else None
    if r:
        return r
    r = con.execute("SELECT * FROM docs WHERE path LIKE ? LIMIT 1", (f"%{ident}%",)).fetchone()
    if r:
        return r
    rows = con.execute("SELECT * FROM docs WHERE title LIKE ? LIMIT 5", (f"%{ident}%",)).fetchall()
    if len(rows) == 1:
        return rows[0]
    if rows:
        print("匹配到多本，请用 id 指定：")
        for x in rows:
            print(f"  {x['id']}\t{x['title']}")
    raise SystemExit(f"找不到: {ident}")


def parse_pages(spec, all_pages):
    if not spec:
        return min(all_pages or [1]), max(all_pages or [1])
    m = re.fullmatch(r"(\d+)-(\d+)", spec)
    if m:
        return int(m.group(1)), int(m.group(2))
    n = int(spec)
    return n, n


# ---------------------------------------------------------------------------
# AI 摘要
# ---------------------------------------------------------------------------
STYLES = {
    "note": ("读书笔记", "按「核心论点 / 关键定义 / 论证结构 / 与其他工作的关系」四段输出，"
                       "只写文中确有的内容，拿不准的标 [待核]"),
    "method": ("方法论拆解", "提取：问题设定、假设、主要定理或模型、证明/实验思路、"
                        "结论的适用范围与失效条件"),
    "critique": ("批判性评估", "找出：论证薄弱处、隐藏假设、可推广方向、可能被后续工作推翻的地方"),
    "gap": ("研究缺口", "从这段材料出发，列出 3-5 个尚未解决、且可操作的问题，"
                     "每个给出为什么还没被解决"),
}


def load_key():
    if not KEY_SCRIPT.exists():
        raise SystemExit(f"找不到 key 脚本: {KEY_SCRIPT}")
    import importlib.util
    spec = importlib.util.spec_from_file_location("deepseek_key", KEY_SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod.API_KEY, getattr(mod, "API_BASE", "https://api.deepseek.com/v1"), getattr(mod, "MODEL", "deepseek-v4-flash")


def chunk_pages(pages_rows, limit=CHUNK_CHARS):
    chunk, buf, first = [], [], None
    for r in pages_rows:
        t = r["text"]
        if first is None:
            first = r["page"]
        if buf and sum(len(x) for x in buf) + len(t) > limit:
            chunk.append((first, buf))
            first, buf = r["page"], [t]
        else:
            buf.append(t)
    if buf:
        chunk.append((first, buf))
    return chunk


def llm_candidates():
    """按优先级给出可用后端：config.json → 本地 Lumina → DeepSeek。"""
    cands = []
    cfg = ROOT / "config.json"
    if cfg.exists():
        c = json.loads(cfg.read_text(encoding="utf-8"))
        key = c.get("api_key", "none")
        if c.get("key_file"):
            kp = Path(c["key_file"])
            if kp.exists():
                import importlib.util
                spec = importlib.util.spec_from_file_location("k", kp)
                m = importlib.util.module_from_spec(spec)
                spec.loader.exec_module(m)
                key = m.API_KEY
        cands.append((c.get("provider", "custom"), c["base"].rstrip("/"),
                      key, c.get("model", "deepseek-v4-flash")))
    # 本地 Lumina（无需凭证）
    try:
        import requests
        if requests.get("http://127.0.0.1:31821/v1/models", timeout=2).ok:
            cands.append(("lumina", "http://127.0.0.1:31821/v1", "none", "lumina"))
    except Exception:
        pass
    try:
        key, base, model = load_key()
        cands.append(("deepseek", base.rstrip("/"), key, model))
    except SystemExit:
        pass
    return cands


def llm_chat_auto(system, user, timeout=300):
    errs = []
    for name, base, key, model in llm_candidates():
        body = {"model": model,
                "messages": [{"role": "system", "content": system},
                             {"role": "user", "content": user}],
                "temperature": 0.3, "max_tokens": 3000}
        if name == "deepseek":
            body["reasoning_effort"] = "none"   # 关思考链，否则成本涨 80 倍
        try:
            import requests
            r = requests.post(base + "/chat/completions",
                              headers={"Authorization": f"Bearer {key}",
                                       "Content-Type": "application/json"},
                              json=body, timeout=timeout)
            if r.status_code != 200:
                errs.append(f"{name}: HTTP {r.status_code} {r.text[:160]}")
                continue
            j = r.json()
            return j["choices"][0]["message"]["content"], j.get("usage", {}), name
        except Exception as e:
            errs.append(f"{name}: {type(e).__name__}: {e}")
    raise SystemExit("所有后端都不可用：\n  " + "\n  ".join(errs or ["没有可用后端"]))


def llm_chat(key, base, model, system, user, timeout=180):
    import requests
    r = requests.post(
        base.rstrip("/") + "/chat/completions",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
        json={"model": model,
              "messages": [{"role": "system", "content": system},
                           {"role": "user", "content": user}],
              "reasoning_effort": "none",
              "temperature": 0.3,
              "max_tokens": 3000},
        timeout=timeout,
    )
    if r.status_code != 200:
        raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
    j = r.json()
    return j["choices"][0]["message"]["content"], j.get("usage", {})


def cmd_summarize(args):
    con = connect()
    d = resolve_doc(con, args.doc)
    rows = con.execute("SELECT page, text FROM pages WHERE doc_id=? ORDER BY page", (d["id"],)).fetchall()
    if not rows:
        raise SystemExit("该文档没有可读文本（扫描件？先 OCR）")
    if args.max_chars:
        acc, cut = 0, []
        for r in rows:
            acc += len(r["text"])
            cut.append(r)
            if acc >= args.max_chars:
                break
        rows = cut
    chunks = chunk_pages(rows)
    name, instr = STYLES[args.style]
    label = args.label or f"{name}：{d['title']}"
    print(f"《{d['title']}》{len(rows)} 页 → {len(chunks)} 块，样式 {name}")

    parts, tin, tout = [], 0, 0
    used_provider = "?"
    for i, (pno, texts) in enumerate(chunks, 1):
        user = f"以下是一本书的连续内容（从第 {pno} 页起）。\n\n{''.join(texts)}\n\n任务：{instr}"
        sysmsg = (f"你是一位严谨的{label.split('：')[0]}助理。只依据给定文本作答，"
                  "不要引入外部知识；不确定处明确标注。输出中文。")
        out, usage, provider = llm_chat_auto(sysmsg, user)
        tin += usage.get("prompt_tokens", 0)
        tout += usage.get("completion_tokens", 0)
        parts.append(f"\n## 第 {i} 块（p.{pno} 起）\n\n{out.strip()}")
        print(f"  [{i}/{len(chunks)}] {provider}  "
              f"{usage.get('prompt_tokens',0)}→{usage.get('completion_tokens',0)} tokens")
        used_provider = provider
    NOTES.mkdir(parents=True, exist_ok=True)
    target = NOTES / f"{slugify(d['title'])}_{args.style}.md"
    head = (f"---\ndoc_id: {d['id']}\npath: {d['path']}\ntitle: \"{d['title']}\"\n"
            f"style: {args.style}\nprovider: {used_provider}\ntokens_in: {tin}\ntokens_out: {tout}\n"
            f"generated: {time.strftime('%Y-%m-%d %H:%M')}\n---\n")
    target.write_text(head + f"\n# {label}\n" + "".join(parts), encoding="utf-8")
    print(f"\n✓ 已写出 {target}")
    print(f"  用量 {tin}→{tout} tokens")


# ---------------------------------------------------------------------------
# Zotero 元数据同步（只读）
# ---------------------------------------------------------------------------
def zotero_snapshot(tmpdir):
    """复制 zotero.sqlite（含 -wal/-shm）到临时目录，避免锁库。"""
    if not ZOTERO_SQLITE.exists():
        raise SystemExit(f"找不到 Zotero 数据库: {ZOTERO_SQLITE}\n（Zotero 还没装好或数据目录不在默认位置）")
    dst = Path(tmpdir) / "zotero.sqlite"
    shutil.copy2(ZOTERO_SQLITE, dst)
    for suf in ("-wal", "-shm"):
        src = Path(str(ZOTERO_SQLITE) + suf)
        if src.exists():
            shutil.copy2(src, str(dst) + suf)
    return dst


def cmd_sync(args):
    if not ZOTERO_DATA.exists():
        raise SystemExit(f"Zotero 数据目录不存在: {ZOTERO_DATA}")
    con = connect()
    with tempfile.TemporaryDirectory() as td:
        snap = zotero_snapshot(td)
        z = sqlite3.connect(snap)
        z.row_factory = sqlite3.Row
        q = """
        SELECT i.itemID, i.key, it.typeName, ia.path, ia.contentType, ia.parentItemID
        FROM itemAttachments ia
        JOIN items i ON i.itemID = ia.itemID
        JOIN itemTypes it ON it.itemTypeID = i.itemTypeID
        """
        atts = z.execute(q).fetchall()
        fields = {}
        for r in z.execute("""
            SELECT d.itemID, f.fieldName, v.value
            FROM itemData d JOIN fields f ON f.fieldID=d.fieldID
            JOIN itemDataValues v ON v.valueID=d.valueID
        """):
            fields.setdefault(r["itemID"], {})[r["fieldName"]] = r["value"]
        creators = {}
        for r in z.execute("""
            SELECT ic.itemID, c.firstName, c.lastName, ic.orderIndex
            FROM itemCreators ic JOIN creators c ON c.creatorID=ic.creatorID
            ORDER BY ic.itemID, ic.orderIndex
        """):
            nm = " ".join(x for x in [r["firstName"], r["lastName"]] if x).strip()
            creators.setdefault(r["itemID"], []).append(nm)
        keys = {r["itemID"]: r["key"] for r in z.execute("SELECT itemID, key FROM items")}
        z.close()

    matched = 0
    for a in atts:
        p = a["path"] or ""
        if p.startswith("storage:"):
            fname = p.split(":", 1)[1]
            full = ZOTERO_STORAGE / keys.get(a["itemID"], "") / fname
        elif p.startswith("attachments:"):
            full = ZOTERO_DATA / p.split(":", 1)[1]
        else:
            full = Path(p)
        parent = a["parentItemID"] or a["itemID"]
        f = fields.get(parent, {})
        row = con.execute("SELECT id, title, authors, year, doi, venue FROM docs WHERE path=?",
                          (str(full),)).fetchone()
        if not row and not args.only_matched:
            continue
        title = f.get("title") or (row["title"] if row else "")
        authors = "; ".join(creators.get(parent, [])) or (row["authors"] if row else "")
        year = f.get("date", "")[:4] or (row["year"] if row else "")
        doi = f.get("DOI", "") or (row["doi"] if row else "")
        venue = f.get("publicationTitle") or f.get("publisher") or (row["venue"] if row else "")
        if row:
            con.execute("""UPDATE docs SET title=?, authors=?, year=?, doi=?, venue=?, source='zotero'
                           WHERE id=?""", (title, authors, year, doi, venue, row["id"]))
            matched += 1
    con.commit()
    print(f"Zotero 附件 {len(atts)} 条，与本地索引匹配并回填 {matched} 条")


# ---------------------------------------------------------------------------
# 新增文献（生成 RIS）
# ---------------------------------------------------------------------------
def ris_escape(s):
    return str(s or "").replace("\n", " ").strip()


def write_ris(rec, tag=""):
    INBOX.mkdir(parents=True, exist_ok=True)
    lines = [f"TY  - {'JOUR' if rec.get('type') in ('journal-article','article') else 'BOOK'}"]
    if rec.get("title"):
        lines.append(f"TI  - {ris_escape(rec['title'])}")
    for a in rec.get("authors") or []:
        lines.append(f"AU  - {ris_escape(a)}")
    if rec.get("year"):
        lines.append(f"PY  - {rec['year']}")
    if rec.get("venue"):
        lines.append(f"T2  - {ris_escape(rec['venue'])}")
    if rec.get("volume"):
        lines.append(f"VL  - {rec['volume']}")
    if rec.get("page"):
        lines.append(f"SP  - {ris_escape(rec['page'])}")
    if rec.get("doi"):
        lines.append(f"DO  - {rec['doi']}")
    if rec.get("url"):
        lines.append(f"UR  - {rec['url']}")
    if rec.get("abstract"):
        lines.append(f"AB  - {ris_escape(rec['abstract'])[:2000]}")
    if tag:
        lines.append(f"KW  - {tag}")
    lines.append("ER  - ")
    name = slugify(rec.get("title") or rec.get("doi") or "entry", 80) + ".ris"
    path = INBOX / name
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    print(f"✓ {path}")
    return path


def arxiv_search(q: str, n: int = 15):
    import requests, xml.etree.ElementTree as ET
    r = requests.get("http://export.arxiv.org/api/query",
                     params={"search_query": f"all:{q}", "start": 0,
                             "max_results": n, "sortBy": "relevance"},
                     timeout=40)
    ns = {"a": "http://www.w3.org/2005/Atom"}
    out = []
    for e in ET.fromstring(r.text).findall("a:entry", ns):
        aid = (e.findtext("a:id", "", ns) or "").rsplit("/", 1)[-1]
        out.append({
            "src": "arXiv", "id": aid,
            "title": " ".join((e.findtext("a:title", "", ns) or "").split()),
            "authors": [a.findtext("a:name", "", ns) for a in e.findall("a:author", ns)],
            "year": (e.findtext("a:published", "", ns) or "")[:4],
            "cites": None,
            "url": f"https://arxiv.org/abs/{aid}",
        })
    return out


def openalex_search(q: str, n: int = 15):
    import requests
    # 必须按相关性排：按被引排会把 PointNet++、LayerNorm 这类无关高引论文顶上来
    r = requests.get("https://api.openalex.org/works",
                     params={"search": q, "per-page": n,
                             "sort": "relevance_score:desc",
                             "mailto": "<EMAIL>"}, timeout=40)
    out = []
    for w in r.json().get("results", []):
        out.append({
            "src": "OpenAlex", "id": (w.get("doi") or "").replace("https://doi.org/", ""),
            "title": w.get("title") or "",
            "authors": [a["author"].get("display_name", "")
                        for a in (w.get("authorships") or [])][:8],
            "year": str(w.get("publication_year") or ""),
            "cites": w.get("cited_by_count"),
            "url": w.get("doi") or w.get("id") or "",
        })
    return out


def cmd_find(args):
    """找文献：arXiv 按相关性 + OpenAlex 按被引。"""
    print(f"检索：{args.query}\n")
    results = []
    try:
        results += arxiv_search(args.query, args.n)
    except Exception as e:
        print(f"  ! arXiv 失败: {type(e).__name__}: {e}")
    try:
        results += openalex_search(args.query, args.n)
    except Exception as e:
        print(f"  ! OpenAlex 失败: {type(e).__name__}: {e}")

    seen, uniq = set(), []
    for r in results:
        k = re.sub(r"[^a-z0-9]", "", (r["title"] or "").lower())[:60]
        if k and k not in seen:
            seen.add(k)
            uniq.append(r)
    uniq = uniq[: args.n * 2]
    if not uniq:
        print("没有结果")
        return

    for i, r in enumerate(uniq, 1):
        cite = f"  [{r['cites']} 次被引]" if r["cites"] is not None else ""
        print(f"{i:2}. {r['title'][:90]}{cite}")
        print(f"    {r['year']}  {'; '.join(a for a in r['authors'][:4] if a)}")
        print(f"    {r['src']}  {r['url']}")

    if args.add:
        INBOX.mkdir(parents=True, exist_ok=True)
        for idx in args.add:
            if 1 <= idx <= len(uniq):
                r = uniq[idx - 1]
                write_ris({"title": r["title"], "authors": r["authors"],
                           "year": r["year"], "url": r["url"],
                           "type": "article", "venue": r["src"]}, args.tag)
        print(f"\n已写出 {len(args.add)} 个 RIS 到 {INBOX}")


def cmd_add(args):
    spec = args.spec
    kind, _, ident = spec.partition(":")
    ident = ident.strip()
    if kind.lower() == "doi":
        rec = crossref_lookup(ident)
        if not rec:
            raise SystemExit(f"Crossref 查不到 DOI: {ident}")
        rec["url"] = "https://doi.org/" + ident
        write_ris(rec, args.tag)
    elif kind.lower() == "arxiv":
        import requests, xml.etree.ElementTree as ET
        r = requests.get("http://export.arxiv.org/api/query",
                         params={"id_list": ident}, timeout=25)
        ns = {"a": "http://www.w3.org/2005/Atom"}
        root = ET.fromstring(r.text)
        e = root.find("a:entry", ns)
        if e is None:
            raise SystemExit(f"arXiv 查不到: {ident}")
        rec = {
            "type": "article",
            "title": " ".join((e.findtext("a:title", "", ns) or "").split()),
            "authors": [a.findtext("a:name", "", ns) for a in e.findall("a:author", ns)],
            "year": (e.findtext("a:published", "", ns) or "")[:4],
            "venue": "arXiv",
            "url": f"https://arxiv.org/abs/{ident}",
            "abstract": " ".join((e.findtext("a:summary", "", ns) or "").split()),
        }
        write_ris(rec, args.tag)
    else:
        raise SystemExit("用法: add doi:10.xxxx/yyy  或  add arxiv:2401.12345")


CONNECTOR = "http://127.0.0.1:23119"


def zotero_running() -> bool:
    import requests
    try:
        r = requests.get(CONNECTOR + "/connector/ping", timeout=5)
        return r.status_code == 200
    except Exception:
        return False


def parse_authors(s: str):
    """'Spivak, Michael;' / 'A. Author; B. Author' → Zotero creators"""
    out = []
    for chunk in re.split(r"[;；]| and ", s or ""):
        chunk = chunk.strip(" ,;")
        if not chunk:
            continue
        if "," in chunk:
            last, first = [x.strip() for x in chunk.split(",", 1)]
            out.append({"lastName": last, "firstName": first, "creatorType": "author"})
        else:
            out.append({"name": chunk, "creatorType": "author"})
    return out


def cmd_push(args):
    """把索引里的文献推进 Zotero（connector 本地 API，无需账号）"""
    if not zotero_running():
        raise SystemExit("Zotero 没在运行，或 connector 服务未开。先启动 Zotero 再试。")
    import requests, uuid
    con = connect()
    have = {r[1] for r in con.execute("PRAGMA table_info(docs)")}
    if "zotero_key" not in have:
        con.execute("ALTER TABLE docs ADD COLUMN zotero_key TEXT")
        con.commit()
    rows = con.execute("""SELECT * FROM docs WHERE zotero_key IS NULL
                          ORDER BY chars DESC""").fetchall()
    if args.limit:
        rows = rows[: args.limit]
    if not rows:
        print("没有待推送的记录")
        return
    if args.dry:
        for r in rows[:10]:
            print(f"  [dry] {r['title']}  ← {r['path']}")
        print(f"共 {len(rows)} 条待推送")
        return

    ok = att = fail = 0
    batch = max(1, args.batch)
    for start in range(0, len(rows), batch):
        chunk = rows[start:start + batch]
        sid = str(uuid.uuid4())
        items = []
        for r in chunk:
            typ = "journalArticle" if (r["kind"] == "pdf" and r["venue"]) else "book"
            it = {"id": f"litlib-{r['id']}", "itemType": typ, "title": r["title"]}
            cr = parse_authors(r["authors"])
            if cr:
                it["creators"] = cr
            if r["year"]:
                it["date"] = r["year"]
            if r["doi"]:
                it["DOI"] = r["doi"]
            if r["venue"]:
                it["publisher" if typ == "book" else "publicationTitle"] = r["venue"]
            items.append(it)
        try:
            resp = requests.post(
                CONNECTOR + "/connector/saveItems",
                headers={"Content-Type": "application/json",
                         "X-Zotero-Connector-API-Version": "3"},
                json={"sessionID": sid, "items": items}, timeout=180)
        except Exception as e:
            print(f"  ✗ saveItems 异常: {e}")
            fail += len(chunk)
            continue
        if resp.status_code != 201:
            print(f"  ✗ saveItems HTTP {resp.status_code}: {resp.text[:200]}")
            fail += len(chunk)
            continue
        ok += len(chunk)
        # 条目已入库就先记账，避免附件失败后重跑造成重复条目
        con.executemany("UPDATE docs SET zotero_key=? WHERE id=?",
                        [(f"litlib-{r['id']}", r["id"]) for r in chunk])
        con.commit()

        for r in chunk:
            p = Path(r["path"])
            if not p.exists():
                continue
            ctype = "application/pdf" if p.suffix.lower() == ".pdf" else "application/epub+zip"
            # HTTP 头只能装 latin-1，中文路径必须 JSON 转义成 \uXXXX
            meta = json.dumps({"sessionID": sid, "parentItemID": f"litlib-{r['id']}",
                               "title": p.name,
                               "url": "file:///" + str(p).replace("\\", "/")},
                              ensure_ascii=True)
            try:
                with open(p, "rb") as fh:
                    rr = requests.post(
                        CONNECTOR + "/connector/saveAttachment",
                        params={"sessionID": sid},
                        headers={"X-Metadata": meta, "Content-Type": ctype,
                                 "X-Zotero-Connector-API-Version": "3"},
                        data=fh, timeout=600)
                if rr.status_code == 201:
                    att += 1
                else:
                    print(f"  ! 附件失败 {p.name}: HTTP {rr.status_code} {rr.text[:120]}")
            except Exception as e:
                print(f"  ! 附件异常 {p.name}: {type(e).__name__}: {e}")
        con.commit()
        print(f"  [{min(start+batch, len(rows))}/{len(rows)}] 条目 {ok}  附件 {att}")

    print(f"\n完成：条目 {ok}，附件 {att}，失败组 {fail}")
    con.commit()


def cmd_retitle(args):
    """把已索引记录里的垃圾标题（book.dvi 之类）改回文件名。"""
    con = connect()
    rows = con.execute("SELECT id, path, title, authors, source FROM docs").fetchall()
    n = 0
    for r in rows:
        if r["source"] == "zotero":
            continue
        new, hint = clean_title(r["title"])
        if title_is_junk(new):
            new = clean_filename_title(Path(r["path"]))
        authors = r["authors"] or ""
        if is_junk_author(authors):
            authors = ""
        if not authors and hint:
            authors = hint
        if new != r["title"] or authors != (r["authors"] or ""):
            con.execute("UPDATE docs SET title=?, authors=? WHERE id=?", (new, authors, r["id"]))
            n += 1
            if args.verbose:
                print(f"  {r['title']!r} → {new!r}  author={authors!r}")
    con.commit()
    print(f"修正 {n} 条标题")


VAULT = Path(os.environ.get("WEAVE_VAULT", r"<WORKSPACE>\NoteVault"))


def md_to_html(t: str) -> str:
    from html import escape
    t = escape(t.strip())
    t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
    lines = [x.strip() for x in t.split("\n") if x.strip()]
    out, buf = [], []
    for ln in lines:
        if ln.startswith("- "):
            buf.append(f"<li>{ln[2:]}</li>")
        else:
            if buf:
                out.append("<ul>" + "".join(buf) + "</ul>")
                buf = []
            out.append(f"<p>{ln}</p>")
    if buf:
        out.append("<ul>" + "".join(buf) + "</ul>")
    return "".join(out)


SECTION_ORDER = ["核心论点", "关键定义", "论证结构", "与其他工作的关系"]


def cmd_toweave(args):
    """把 summarize 产出的 Markdown 转成织的 .weave.json"""
    src = Path(args.file)
    text = src.read_text(encoding="utf-8")
    m = re.search(r"^---\n(.*?)\n---\n", text, re.S)
    meta = {}
    if m:
        for line in m.group(1).splitlines():
            if ":" in line:
                k, v = line.split(":", 1)
                meta[k.strip()] = v.strip().strip('"')
        text = text[m.end():]
    title = meta.get("title") or src.stem

    chunks = []
    parts = re.split(r"^## 第 \d+ 块（p\.(\d+) 起）\s*$", text, flags=re.M)
    # parts = [前言, p1, 内容1, p2, 内容2, ...]
    for i in range(1, len(parts), 2):
        pno, body = parts[i], parts[i + 1]
        sec = {}
        for name in SECTION_ORDER:
            mm = re.search(rf"\*\*{name}\*\*\s*(.*?)(?=\n\*\*|\Z)", body, re.S)
            if mm:
                sec[name] = mm.group(1).strip()
        chunks.append((pno, sec))

    now = int(time.time() * 1000)
    cards, links = [], []
    for row, (pno, sec) in enumerate(chunks):
        row_ids = {}
        for col, name in enumerate(SECTION_ORDER):
            if name not in sec:
                continue
            cid = f"c-{row}-{col}"
            row_ids[name] = cid
            cards.append({
                "id": cid, "kind": "text",
                "x": 40 + col * 330, "y": 40 + row * 300,
                "w": 300, "h": 260,
                "html": f"<p><strong>{name}</strong></p>" + md_to_html(sec[name]),
                "color": ["sky", "mint", "paper", "rose"][col],
                "createdAt": now,
            })
        for a, b, lab in [("关键定义", "核心论点", "支撑"),
                          ("核心论点", "论证结构", "推论"),
                          ("论证结构", "与其他工作的关系", "限定")]:
            if a in row_ids and b in row_ids:
                links.append({"id": f"l-{row}-{a}", "from": row_ids[a], "to": row_ids[b],
                              "label": lab, "color": "#8a8f98", "strength": 1})
        if row > 0:
            prev = f"c-{row-1}-2"
            cur = row_ids.get("核心论点")
            if cur:
                links.append({"id": f"l-chain-{row}", "from": prev, "to": cur,
                              "label": "前置", "color": "#b08968", "strength": 1,
                              "dashed": True})

    pid = "proj-" + re.sub(r"[^a-z0-9]+", "-", slugify(title).lower())[:40]
    project = {
        "version": 3, "id": pid, "name": f"{title}（读书笔记）",
        "rootId": "board-root",
        "boards": [{
            "id": "board-root", "name": "总览", "kind": "process",
            "parentId": None, "branchId": None, "order": 0,
            "cards": cards, "links": links, "period": {}, "summary": "",
            "branches": [{"id": "branch-main", "name": "主线", "order": 0}],
        }],
        "entities": [{"id": "e-book", "name": title, "type": "work",
                      "color": "#7aa2f7"}],
        "assets": {},
        "story": {"positions": {}, "notes": [], "links": [], "edgeCards": {},
                  "layoutMode": "network"},
        "createdAt": now, "updatedAt": now,
    }
    if cards:
        cards[1 if len(cards) > 1 else 0]["entityId"] = "e-book"

    outdir = VAULT / args.topic
    outdir.mkdir(parents=True, exist_ok=True)
    out = outdir / (slugify(title) + ".weave.json")
    out.write_text(json.dumps(project, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"✓ {out}  ({len(cards)} 张卡 / {len(links)} 条连线)")


def cmd_bib(args):
    con = connect()
    rows = con.execute("SELECT * FROM docs ORDER BY authors, year, title").fetchall()
    out = []
    used = {}
    for r in rows:
        surname = (r["authors"].split(";")[0].split()[-1] if r["authors"] and r["authors"].split() else "anon")
        key = re.sub(r"[^A-Za-z0-9]", "", surname) or "anon"
        key += r["year"] or ""
        words = re.findall(r"[A-Za-z]+", r["title"] or "")[:2]
        key += "".join(w.capitalize() for w in words) or "Untitled"
        if key in used:                      # BibTeX 键必须唯一
            used[key] += 1
            key += chr(ord("a") + used[key] - 1)
        else:
            used[key] = 0
        typ = "article" if r["kind"] == "pdf" and r["venue"] else "book"
        body = [f"@{typ}{{{key},",
                f"  title = {{{r['title']}}},"]
        if r["authors"]:
            body.append(f"  author = {{{r['authors'].replace(';', ' and')}}},")
        if r["year"]:
            body.append(f"  year = {{{r['year']}}},")
        if r["venue"]:
            body.append(f"  publisher = {{{r['venue']}}},")
        if r["doi"]:
            body.append(f"  doi = {{{r['doi']}}},")
        body.append("}")
        out.append("\n".join(body))
    text = "\n\n".join(out) + "\n"
    target = Path(args.out) if args.out else ROOT / "library.bib"
    target.write_text(text, encoding="utf-8")
    print(f"✓ {len(rows)} 条 → {target}")


def cmd_status(args):
    con = connect()
    n = con.execute("SELECT COUNT(*) c FROM docs").fetchone()["c"]
    chars = con.execute("SELECT SUM(chars) c FROM docs").fetchone()["c"] or 0
    notext = con.execute("SELECT COUNT(*) c FROM docs WHERE chars=0").fetchone()["c"]
    without_title = con.execute(
        "SELECT COUNT(*) c FROM docs WHERE title IS NULL OR title=''").fetchone()["c"]
    print(f"索引文档 {n} 本，正文 {human(chars)} 字符，无文本层 {notext} 本，缺标题 {without_title} 本")
    print(f"数据库 {DB_PATH}  {human(DB_PATH.stat().st_size) if DB_PATH.exists() else '未建立'}")
    print(f"Zotero 数据目录: {ZOTERO_DATA}  {'✓存在' if ZOTERO_DATA.exists() else '✗不存在'}")
    if ZOTERO_DATA.exists():
        print(f"Zotero 数据库: {'✓' if ZOTERO_SQLITE.exists() else '✗'}")
        try:
            with tempfile.TemporaryDirectory() as td:
                z = sqlite3.connect(zotero_snapshot(td))
                ic = z.execute("SELECT COUNT(*) FROM items").fetchone()[0]
                ac = z.execute("SELECT COUNT(*) FROM itemAttachments").fetchone()[0]
                z.close()
            print(f"Zotero 条目 {ic}，附件 {ac}")
        except Exception as e:
            print(f"Zotero 读取失败: {e}")
    for k in ("journal-article", "book", "preprint"):
        pass


# ---------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="本地学术文献库 AI 层")
    sub = ap.add_subparsers(dest="cmd", required=True)

    p = sub.add_parser("status"); p.set_defaults(func=cmd_status)

    p = sub.add_parser("index")
    p.add_argument("--dir", action="append", help="可多次指定")
    p.add_argument("--rebuild", action="store_true")
    p.add_argument("--enrich", action="store_true", help="用 Crossref 补全元数据（慢）")
    p.set_defaults(func=cmd_index)

    p = sub.add_parser("search")
    p.add_argument("query")
    p.add_argument("-n", "--limit", type=int, default=10)
    p.set_defaults(func=cmd_search)

    p = sub.add_parser("show")
    p.add_argument("doc")
    p.add_argument("--pages", default="")
    p.add_argument("--chars", type=int, default=20000)
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("summarize")
    p.add_argument("doc")
    p.add_argument("--style", choices=list(STYLES), default="note")
    p.add_argument("--max-chars", type=int, default=0, help="只读前 N 字符，0=全书")
    p.add_argument("--label", default="")
    p.set_defaults(func=cmd_summarize)

    p = sub.add_parser("sync"); p.set_defaults(func=cmd_sync)
    p.add_argument("--only-matched", action="store_true")

    p = sub.add_parser("find", help="找文献：arXiv + OpenAlex")
    p.add_argument("query")
    p.add_argument("-n", "--n", type=int, default=10)
    p.add_argument("--add", type=int, nargs="*", default=[], help="把第几条写成 RIS")
    p.add_argument("--tag", default="")
    p.set_defaults(func=cmd_find)

    p = sub.add_parser("add")
    p.add_argument("spec")
    p.add_argument("--tag", default="")
    p.set_defaults(func=cmd_add)

    p = sub.add_parser("push", help="把索引里的文献连同文件推进 Zotero")
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--batch", type=int, default=5)
    p.add_argument("--dry", action="store_true")
    p.set_defaults(func=cmd_push)

    p = sub.add_parser("retitle")
    p.add_argument("-v", "--verbose", action="store_true")
    p.set_defaults(func=cmd_retitle)

    p = sub.add_parser("toweave", help="把摘要 Markdown 转成织的 .weave.json")
    p.add_argument("file")
    p.add_argument("--topic", default="文献笔记")
    p.set_defaults(func=cmd_toweave)

    p = sub.add_parser("bib")
    p.add_argument("--out", default="")
    p.set_defaults(func=cmd_bib)

    args = ap.parse_args()
    args.func(args)


if __name__ == "__main__":
    main()
