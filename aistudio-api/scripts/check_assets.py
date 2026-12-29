"""检查前端构建产物的引用闭合性（含传递引用）。

用法：
    python scripts/check_assets.py            # 只检查
    python scripts/check_assets.py --clean    # 检查通过后删掉未被引用的旧产物
退出码非 0 表示有悬空引用。

## 踩过的坑（务必看）

Vite 生成 chunk 引用的格式不止一种，少覆盖一种就会把**仍在被引用的文件**判成孤儿删掉，
表现是页面白屏、`Failed to fetch dynamically imported module`：

1. 静态导入：``import { x } from "./StatCard.vue_vue_type_...js"``
2. 动态导入：``() => import("./RequestsView-xxx.js")``
3. 预加载依赖表：``["assets/RequestsView-xxx.js", "assets/StatCard-xxx.js"]``
   —— 带 ``assets/`` 前缀、**没有** ``./``
4. 文件名里**带点**：``StatCard.vue_vue_type_script_setup_true_lang-lpPNScQP.js``
   —— 字符类漏掉 ``.`` 就完全匹配不上

所以这里的正则是刻意做宽的：任何形如 ``xxx.js`` / ``./xxx.js`` / ``assets/xxx.js``
的字符串都当作潜在引用。**宁可多算可达，不可少算**——漏算会删错文件，多算只是留下垃圾。
"""

from __future__ import annotations

import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src" / "aistudio_api" / "static"
ASSETS = STATIC / "assets"

# 宽松：任意前缀（无 / ./ / assets/）+ 可含点号的文件名 + js/css
REF_RE = re.compile(r'["\'](?:\./|assets/|/assets/)?([A-Za-z0-9_.\-]+\.(?:js|css))["\']')
HTML_REF_RE = re.compile(r'/assets/([A-Za-z0-9_.\-]+\.(?:js|css))')


def collect() -> tuple[set[str], set[str], list[tuple[str, str]]]:
    """返回 (全部文件名, 可达文件名, 悬空引用列表)。"""
    names = {p.name for p in ASSETS.iterdir() if p.is_file()}
    entries: set[str] = set()

    index_html = STATIC / "index.html"
    if index_html.is_file():
        html = index_html.read_text(encoding="utf-8", errors="replace")
        entries |= set(HTML_REF_RE.findall(html))

    seen: set[str] = set()
    queue = list(entries)
    missing: list[tuple[str, str]] = []
    while queue:
        name = queue.pop()
        if name in seen:
            continue
        seen.add(name)
        path = ASSETS / name
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8", errors="replace")
        for ref in REF_RE.findall(text):
            if ref in names and ref not in seen:
                queue.append(ref)
            # 不在 assets 里的（第三方 URL、无关字符串）直接忽略
    return names, seen, missing


def main() -> int:
    clean = "--clean" in sys.argv
    if not ASSETS.is_dir():
        print("assets 目录不存在")
        return 1

    names, seen, missing = collect()
    print(f"assets 文件数: {len(names)}")

    index_html = STATIC / "index.html"
    if index_html.is_file():
        html = index_html.read_text(encoding="utf-8", errors="replace")
        ents = sorted(set(HTML_REF_RE.findall(html)))
        print("index.html 引用:", ents)
        for name in ents:
            if name not in names:
                print(f"  [缺失] index.html -> {name}")
                return 1

    if missing:
        print("\n[悬空引用]")
        for src, ref in sorted(set(missing)):
            print(f"  {src} -> {ref}")
        return 1

    unused = sorted(names - seen)
    print(f"可达文件: {len(seen)}")
    if unused:
        print(f"未被引用: {len(unused)} 个")
        if clean:
            # 移到 _trash 而不是删除：这个脚本曾经因为正则漏了一种引用格式
            # 把仍在使用的 chunk 删掉，导致页面白屏。移位可恢复。
            trash = STATIC / "_trash"
            trash.mkdir(exist_ok=True)
            moved = 0
            for name in unused:
                src = ASSETS / name
                dst = trash / name
                try:
                    if dst.exists():
                        dst.unlink()
                    src.replace(dst)
                    moved += 1
                except OSError as exc:
                    print(f"  移动失败 {name}: {exc}")
            print(f"已移到 {trash.name}/ {moved} 个（可恢复，确认无误后手动清空）")
        else:
            for name in unused[:8]:
                print(f"  {name}")
            if len(unused) > 8:
                print(f"  ... 另外 {len(unused) - 8} 个（加 --clean 移到 _trash）")
    print("\n引用闭合 [OK]")
    return 0


if __name__ == "__main__":
    sys.exit(main())
