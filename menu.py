#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""文献库菜单：双击 litlib.bat 打开，按数字选。"""

import os
import subprocess
import sys

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

HERE = os.path.dirname(os.path.abspath(__file__))
LIT = os.path.join(HERE, "litlib.py")
PY = sys.executable


def run(*args):
    subprocess.run([PY, LIT, *args], cwd=HERE)


def ask(prompt):
    try:
        return input(prompt).strip()
    except (EOFError, KeyboardInterrupt):
        raise SystemExit(0)


def main():
    if sys.stdin is None or sys.stdout is None:
        return
    while True:
        print("\n" + "=" * 52)
        print("  学术文献库  （240 本书 / Zotero）")
        print("=" * 52)
        print("  1. 全库搜索      —— 输入关键词，找书里哪一页讲过")
        print("  2. 看原文        —— 按编号看某本书的正文")
        print("  3. AI 摘要       —— 给某本书出读书笔记（要联网，几毛钱）")
        print("  4. 找新文献      —— 搜 arXiv / 开放学术库")
        print("  5. 库的状态")
        print("  6. 摘要转成织笔记")
        print("  0. 退出")
        print("-" * 52)
        c = ask("选一个：")

        if c == "0":
            return
        elif c == "1":
            q = ask("搜什么（英文效果最好）：")
            if q:
                n = ask("显示几条（回车=10）：") or "10"
                run("search", q, "-n", n)
        elif c == "2":
            print("\n提示：先按 1 搜一下，结果里每本书都有编号。")
            d = ask("书的编号或书名片段：")
            if d:
                pg = ask("页码（如 12-20，回车=开头）：")
                if pg:
                    run("show", d, "--pages", pg)
                else:
                    run("show", d, "--pages", "1-5")
        elif c == "3":
            d = ask("书的编号或书名片段：")
            if d:
                print("\n样式：")
                print("  1 读书笔记  2 方法论拆解  3 批判评估  4 研究缺口")
                s = ask("选一个（回车=1）：") or "1"
                style = {"1": "note", "2": "method", "3": "critique", "4": "gap"}.get(s, "note")
                limit = ask("先读多少字（回车=整本，建议先填 20000 试水）：")
                if limit:
                    run("summarize", d, "--style", style, "--max-chars", limit)
                else:
                    run("summarize", d, "--style", style)
        elif c == "4":
            q = ask("研究问题（英文）：")
            if q:
                n = ask("显示几条（回车=10）：") or "10"
                run("find", q, "-n", n)
        elif c == "5":
            run("status")
        elif c == "6":
            d = ask("摘要文件名（在 notes 目录里，如 Inequalities_note.md）：")
            if d:
                run("toweave", os.path.join("notes", d))
        else:
            print("没这个选项")


if __name__ == "__main__":
    main()
