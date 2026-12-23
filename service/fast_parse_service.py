"""路线一轻量高速副解析器服务（基于项目现有 PyMuPDF，零新增依赖）。

面向非扫描数字原生 PDF，严格满足本项目下游契约：
1. ATX 多级标题（# / ## / ### / ####）供 parse_sections 大纲与 section 提取；
2. 无属性裸 <table>...</table>，精准计算双引号 colspan/rowspan，单元格纯文本转义；
3. 自动剥离每页重复页眉/页脚、双栏阅读顺序重排与中文自然段合并；
4. 支持全框表、三线表（无竖线）与斑马纹无框表；
5. 同步产出精确 page_mapping 与最小兼容 middle_json；
6. 前置门控预检（识别扫描件、高乱码率与正文+贴图表格混合陷阱）。
"""

from __future__ import annotations

import html as html_lib
import json
import math
import re
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional, Tuple

import fitz
from loguru import logger

from service.extraction_service import parse_sections
from service.table_name_utils import (
    _extract_table_header_name,
    _extract_table_name,
    _resolve_continuation_names,
)
from utils.page_mapping import (
    build_page_mapping,
    build_page_projection,
    lookup_page_num,
    lookup_section_page_range,
)

# 中文/数字章节编号正则（用于无书签时辅助识别标题与定级）
_CHAPTER_RE = [
    (1, re.compile(r"^第\s*[零〇一二三四五六七八九十百千\d]+\s*[章卷篇部](?:\s|$)")),
    (1, re.compile(r"^[一二三四五六七八九十]+\s*[、.．]\s*\S")),
    (2, re.compile(r"^第\s*[零〇一二三四五六七八九十百千\d]+\s*[节条](?:\s|$)")),
    (2, re.compile(r"^[（(]\s*[一二三四五六七八九十]+\s*[)）]\s*\S")),
    (2, re.compile(r"^\d+\s*[.．]\s*\d+(?!\s*[.．]\s*\d)\s+\S")),  # 1.1 xxx
    (3, re.compile(r"^\d+\s*[.．]\s*\d+\s*[.．]\s*\d+(?:\s*[.．]\s*\d+)*\s+\S")),  # 1.1.1 xxx
    (2, re.compile(r"^\d+\s+[^\d\s]")),  # 1 Introduction / 2 Background
]

_TOC_LEADER_RE = re.compile(r"[.．…·]{3,}\s*\d+\s*$")
_PAGE_FOOTER_RE = re.compile(
    r"^(?:第\s*\d+\s*页(?:\s*共\s*\d+\s*页)?|[-—–]\s*\d+\s*[-—–]|\d+\s*/\s*\d+|\d{1,4})$"
)
_TABLE_CAPTION_RE = re.compile(
    r"(?:^|\s)(?:表|附表|Table)\s*[\d一二三四五六七八九十A-Za-z\-—.]+",
    re.IGNORECASE,
)
_BARE_TABLE_RE = re.compile(r"<table>.*?</table>", re.DOTALL | re.IGNORECASE)
_PARA_END_PUNCT = ("。", "！", "？", "；", ".", "!", "?")

# 去图提取标志：跳过嵌入图片二进制解码与拷贝，仅提取文本与排版信息。
TEXT_FLAGS_NO_IMAGES = fitz.TEXTFLAGS_DICT & ~fitz.TEXT_PRESERVE_IMAGES
# 畸形 PDF 网格/投影启发式分配安全上限，防止恶意 MediaBox 或超密网格触发 MemoryError。
MAX_GRID_WIDTH = 4096
MAX_TABLE_CELL_PRODUCT = 50_000


def _rebuild_fallback_error(
    reason: str,
    gate: Optional[Dict[str, Any]],
    action: str,
    stats: Optional[Dict[str, Any]],
) -> "FastParseFallbackRequiredError":
    return FastParseFallbackRequiredError(
        reason,
        gate=gate,
        action=action,
        stats=stats,
    )


class FastParseFallbackRequiredError(RuntimeError):
    """快速解析门控判定需回退 MinerU（auto_mineru 或 fail 模式早退抛出）。"""

    def __init__(
        self,
        reason: str,
        *,
        gate: Optional[Dict[str, Any]] = None,
        action: str = "fail",
        stats: Optional[Dict[str, Any]] = None,
    ) -> None:
        self.reason = reason
        self.gate = dict(gate) if isinstance(gate, dict) else {}
        self.action = action
        self.stats = dict(stats) if isinstance(stats, dict) else {}
        super().__init__(f"快速解析门控要求回退 MinerU（action={action}）: {reason}")

    def __reduce__(self):
        return (
            _rebuild_fallback_error,
            (self.reason, self.gate, self.action, self.stats),
        )


def _norm_digits(text: str) -> str:
    return re.sub(r"\d+", "#", re.sub(r"\s+", "", text))


def _norm_title_key(text: str) -> str:
    return re.sub(r"\s+", "", text).strip().lower()


def _join_text_fragments(left: str, right: str) -> str:
    """拼接中文或英文片段：仅在两端为 ASCII 字母/数字时补空格，中文无缝连接。"""
    l = left.rstrip()
    r = right.lstrip()
    if not l:
        return r
    if not r:
        return l
    if ord(l[-1]) < 128 and ord(r[0]) < 128:
        return f"{l} {r}"
    return f"{l}{r}"


def _cluster_coords(values: List[float], tol: float = 3.0) -> List[float]:
    if not values:
        return []
    vals = sorted(values)
    clusters: List[List[float]] = [[vals[0]]]
    for v in vals[1:]:
        if v - clusters[-1][-1] <= tol:
            clusters[-1].append(v)
        else:
            clusters.append([v])
    return [sum(c) / len(c) for c in clusters]


def _nearest_index(grid: List[float], val: float) -> int:
    best_i = 0
    best_d = abs(grid[0] - val)
    for i, g in enumerate(grid[1:], 1):
        d = abs(g - val)
        if d < best_d:
            best_d = d
            best_i = i
    return best_i


def detect_pdf_suitability(doc: fitz.Document, sample_pages: int = 12) -> Dict[str, Any]:
    """前置路由门控：判定 PDF 是否适合走轻量快速副解析器。

    返回 decision:
      - "fast_ok": 纯数字原生 PDF，适合快速通道
      - "warn_mixed_image_tables": 正文数字可读，但检测到疑似贴图表格（建议回退 MinerU 或人工复核）
      - "fallback_mineru": 扫描件 / 有效文本极少 / 严重乱码，必须走 MinerU
    """
    total = len(doc)
    if total == 0:
        return {
            "decision": "fallback_mineru",
            "reason": "空 PDF 文档",
            "pages": 0,
            "avg_chars": 0.0,
            "garbled_ratio": 0.0,
            "suspect_image_table_pages": [],
        }

    step = max(1, total // sample_pages)
    indices = list(range(0, total, step))[:sample_pages]

    low_text_pages = 0
    total_chars = 0
    garbled_chars = 0
    suspect_image_table_pages: List[int] = []

    for idx in indices:
        page = doc[idx]
        text = page.get_text("text") or ""
        non_ws = [c for c in text if not c.isspace()]
        total_chars += len(non_ws)
        garbled_chars += sum(
            1 for c in non_ws if c == "\ufffd" or (0xE000 <= ord(c) <= 0xF8FF)
        )
        page_low = len(non_ws) < 12

        page_area = max(1.0, float(page.rect.width * page.rect.height))
        imgs = page.get_image_info(xrefs=True)
        has_large_img = False
        for img in imgs:
            bbox = img.get("bbox")
            if not bbox:
                continue
            w = max(0.0, float(bbox[2] - bbox[0]))
            h = max(0.0, float(bbox[3] - bbox[1]))
            ratio = (w * h) / page_area
            if ratio > 0.65 and len(non_ws) < 80:
                page_low = True
            elif ratio >= 0.08 and w >= page.rect.width * 0.45:
                has_large_img = True

        if page_low:
            low_text_pages += 1

        if has_large_img and _TABLE_CAPTION_RE.search(text):
            h_lines = [
                d
                for d in page.get_drawings()
                if d.get("rect")
                and d["rect"].width > page.rect.width * 0.35
                and d["rect"].height < 3.0
            ]
            if len(h_lines) < 3:
                suspect_image_table_pages.append(idx + 1)

    avg_chars = round(total_chars / max(1, len(indices)), 1)
    garbled_ratio = round(garbled_chars / max(1, total_chars), 4)
    low_ratio = low_text_pages / max(1, len(indices))

    if avg_chars < 15 or low_ratio >= 0.5 or garbled_ratio > 0.05:
        return {
            "decision": "fallback_mineru",
            "reason": (
                f"疑似扫描件或乱码（采样均字数 {avg_chars:.1f}，"
                f"低文本页占比 {low_ratio:.0%}，乱码率 {garbled_ratio:.1%}）"
            ),
            "pages": total,
            "avg_chars": avg_chars,
            "garbled_ratio": garbled_ratio,
            "suspect_image_table_pages": suspect_image_table_pages,
        }
    if suspect_image_table_pages:
        return {
            "decision": "warn_mixed_image_tables",
            "reason": f"正文为数字文本，但第 {suspect_image_table_pages} 页疑似含截图表格，轻量解析会漏掉图片内表格",
            "pages": total,
            "avg_chars": avg_chars,
            "garbled_ratio": garbled_ratio,
            "suspect_image_table_pages": suspect_image_table_pages,
        }
    return {
        "decision": "fast_ok",
        "reason": "纯数字原生 PDF，适合快速通道",
        "pages": total,
        "avg_chars": avg_chars,
        "garbled_ratio": garbled_ratio,
        "suspect_image_table_pages": [],
    }


def _cells_to_bare_html(
    page: fitz.Page,
    cells: List[Tuple[float, float, float, float]],
    tol: float = 3.5,
) -> Optional[str]:
    """根据精确单元格几何 bbox 计算唯一网格线与 colspan/rowspan，输出无属性裸 <table>。"""
    if not cells:
        return None
    xs = _cluster_coords([c[0] for c in cells] + [c[2] for c in cells], tol=tol)
    ys = _cluster_coords([c[1] for c in cells] + [c[3] for c in cells], tol=tol)
    n_cols = len(xs) - 1
    n_rows = len(ys) - 1
    if n_cols < 2 or n_rows < 2:
        return None
    if n_cols * n_rows > MAX_TABLE_CELL_PRODUCT:
        logger.warning(
            "检测到畸形超大表格网格 ({}x{}={}>{}), 跳过网格启发式计算并降级文本提取",
            n_rows,
            n_cols,
            n_rows * n_cols,
            MAX_TABLE_CELL_PRODUCT,
        )
        return None

    grid_cells: Dict[Tuple[int, int], Tuple[int, int, str]] = {}
    occupied = [[False] * n_cols for _ in range(n_rows)]

    sorted_cells = sorted(cells, key=lambda b: (round(b[1] / tol), round(b[0] / tol)))
    for x0, y0, x1, y1 in sorted_cells:
        c0 = _nearest_index(xs, x0)
        c1 = _nearest_index(xs, x1)
        r0 = _nearest_index(ys, y0)
        r1 = _nearest_index(ys, y1)
        if c1 <= c0 or r1 <= r0 or r0 >= n_rows or c0 >= n_cols:
            continue
        if occupied[r0][c0]:
            continue
        rowspan = r1 - r0
        colspan = c1 - c0
        clip = fitz.Rect(
            x0 + 0.5,
            y0 + 0.5,
            max(x0 + 1.0, x1 - 0.5),
            max(y0 + 1.0, y1 - 0.5),
        )
        raw = page.get_text("text", clip=clip) or ""
        # 单元格内部换行折叠为空格，避免生成 <br>（契约禁止非白名单标签）
        txt = re.sub(r"\s+", " ", raw.replace("\xa0", " ")).strip()
        grid_cells[(r0, c0)] = (rowspan, colspan, txt)
        for rr in range(r0, min(n_rows, r1)):
            for cc in range(c0, min(n_cols, c1)):
                occupied[rr][cc] = True

    if not grid_cells:
        return None

    tr_parts: List[str] = []
    non_empty = 0
    for r in range(n_rows):
        td_parts: List[str] = []
        for c in range(n_cols):
            if (r, c) in grid_cells:
                rs, cs, txt = grid_cells[(r, c)]
                if txt:
                    non_empty += 1
                attrs = ""
                if rs > 1:
                    attrs += f' rowspan="{rs}"'
                if cs > 1:
                    attrs += f' colspan="{cs}"'
                td_parts.append(f"<td{attrs}>{html_lib.escape(txt)}</td>")
            elif not occupied[r][c]:
                td_parts.append("<td></td>")
        if td_parts:
            tr_parts.append(f"<tr>{''.join(td_parts)}</tr>")

    if non_empty < 2 or len(tr_parts) < 2:
        return None
    return f"<table>{''.join(tr_parts)}</table>"


def _matrix_to_bare_html(rows: List[List[str]]) -> Optional[str]:
    if len(rows) < 2 or max((len(r) for r in rows), default=0) < 2:
        return None
    n_cols = max(len(r) for r in rows)
    tr_parts = []
    non_empty = 0
    for row in rows:
        tds = []
        for c in range(n_cols):
            val = re.sub(r"\s+", " ", row[c] or "").strip() if c < len(row) else ""
            if val:
                non_empty += 1
            tds.append(f"<td>{html_lib.escape(val)}</td>")
        tr_parts.append(f"<tr>{''.join(tds)}</tr>")
    if non_empty < 2:
        return None
    return f"<table>{''.join(tr_parts)}</table>"


def _extract_region_as_column_table(
    page: fitz.Page, region: fitz.Rect
) -> Optional[str]:
    """针对三线表 / 斑马纹无框表：按行聚类文本 span，再投影 X 间隙切列，产出裸 <table>。"""
    if not (math.isfinite(region.x0) and math.isfinite(region.x1)):
        logger.warning(
            "检测到非有限区域边界 (x0={}, x1={}), 跳过列投影启发式计算并降级文本提取",
            region.x0,
            region.x1,
        )
        return None
    x_min = int(region.x0)
    x_max = int(region.x1) + 1
    width = x_max - x_min
    if width <= 10:
        return None
    if width > MAX_GRID_WIDTH:
        logger.warning(
            "检测到畸形超大区域宽度 (width={}>{}), 跳过列投影启发式计算并降级文本提取",
            width,
            MAX_GRID_WIDTH,
        )
        return None

    d = page.get_text("dict", clip=region, flags=TEXT_FLAGS_NO_IMAGES)
    items: List[Tuple[float, float, float, float, str]] = []
    for b in d.get("blocks", []):
        if b.get("type") != 0:
            continue
        for line in b.get("lines", []):
            for span in line.get("spans", []):
                t = (span.get("text") or "").strip()
                if not t:
                    continue
                x0, y0, x1, y1 = span["bbox"]
                items.append((x0, y0, x1, y1, t))
    if len(items) < 4:
        return None

    items.sort(key=lambda it: ((it[1] + it[3]) / 2.0, it[0]))
    row_groups: List[List[Tuple[float, float, float, float, str]]] = []
    for it in items:
        ym = (it[1] + it[3]) / 2.0
        if not row_groups:
            row_groups.append([it])
        else:
            prev_ym = sum((p[1] + p[3]) / 2.0 for p in row_groups[-1]) / len(row_groups[-1])
            prev_h = max(p[3] - p[1] for p in row_groups[-1])
            if abs(ym - prev_ym) <= max(5.0, prev_h * 0.65):
                row_groups[-1].append(it)
            else:
                row_groups.append([it])

    if len(row_groups) < 2:
        return None

    row_tokens: List[List[Tuple[float, float, str]]] = []
    for grp in row_groups:
        grp.sort(key=lambda it: it[0])
        merged: List[List[Any]] = []
        for x0, _y0, x1, _y1, txt in grp:
            if merged and x0 - merged[-1][1] < 6.0:
                merged[-1][1] = max(merged[-1][1], x1)
                merged[-1][2] += txt
            else:
                merged.append([x0, x1, txt])
        row_tokens.append([(m[0], m[1], m[2]) for m in merged])

    occ = [0] * width
    for rtoks in row_tokens:
        for x0, x1, _ in rtoks:
            s = max(0, int(x0) - x_min)
            e = min(width, int(x1) - x_min + 1)
            for k in range(s, e):
                occ[k] += 1

    col_bounds: List[Tuple[float, float]] = []
    in_col = False
    c_start = 0
    for k, v in enumerate(occ):
        if v > 0 and not in_col:
            in_col = True
            c_start = k
        elif v == 0 and in_col:
            in_col = False
            col_bounds.append((x_min + c_start, x_min + k))
    if in_col:
        col_bounds.append((x_min + c_start, x_min + width))

    merged_cols: List[Tuple[float, float]] = []
    for cb in col_bounds:
        if merged_cols and cb[0] - merged_cols[-1][1] < 4.0:
            merged_cols[-1] = (merged_cols[-1][0], cb[1])
        else:
            merged_cols.append(cb)

    if len(merged_cols) < 2:
        return None

    matrix: List[List[str]] = []
    for rtoks in row_tokens:
        row_arr = [""] * len(merged_cols)
        for x0, x1, txt in rtoks:
            xm = (x0 + x1) / 2.0
            best_c = min(
                range(len(merged_cols)),
                key=lambda ci: 0.0
                if merged_cols[ci][0] <= xm <= merged_cols[ci][1]
                else min(abs(xm - merged_cols[ci][0]), abs(xm - merged_cols[ci][1])),
            )
            row_arr[best_c] = (row_arr[best_c] + " " + txt).strip() if row_arr[best_c] else txt
        matrix.append(row_arr)

    return _matrix_to_bare_html(matrix)


def _rect_overlaps_any(rect: fitz.Rect, others: List[fitz.Rect], threshold: float = 0.2) -> bool:
    area = max(1.0, rect.get_area())
    for o in others:
        inter = rect & o
        if not inter.is_empty and inter.get_area() / area >= threshold:
            return True
    return False


def _detect_page_tables(
    page: fitz.Page,
    *,
    detect_three_line: bool = True,
    detect_borderless: bool = True,
) -> List[Tuple[fitz.Rect, str]]:
    """三阶段提取当前页全部表格：(1) 全框矢量网格 -> (2) 三线表横线围栏 -> (3) 斑马纹底色无框表。"""
    results: List[Tuple[fitz.Rect, str]] = []
    claimed: List[fitz.Rect] = []
    pw, ph = float(page.rect.width), float(page.rect.height)

    # 阶段 1：标准有框线表格（PyMuPDF lines_strict + 精确 cells 还原 colspan/rowspan）
    try:
        finder = page.find_tables(strategy="lines_strict")
        for tbl in finder.tables:
            rect = fitz.Rect(tbl.bbox)
            if rect.width < pw * 0.2 or rect.height < 18:
                continue
            html = _cells_to_bare_html(page, tbl.cells)
            if html:
                results.append((rect, html))
                claimed.append(rect)
    except Exception as exc:
        logger.debug("PyMuPDF lines_strict 表格提取跳过: {}", exc)

    if not detect_three_line and not detect_borderless:
        results.sort(key=lambda pair: (pair[0].y0, pair[0].x0))
        return results

    drawings = page.get_drawings()

    # 阶段 2：三线表检测（>=2 条宽度 > 45% 页宽、X 区间对齐的水平线）
    if detect_three_line:
        h_lines: List[Tuple[float, float, float]] = []
        for d in drawings:
            r = d.get("rect")
            if not r:
                continue
            if r.y0 < ph * 0.08 or r.y1 > ph * 0.93:
                continue
            if r.width >= pw * 0.45 and r.height <= 3.0:
                h_lines.append(((r.y0 + r.y1) / 2.0, r.x0, r.x1))

        h_lines.sort(key=lambda t: t[0])
        dedup_h: List[Tuple[float, float, float]] = []
        for ln in h_lines:
            if dedup_h and abs(ln[0] - dedup_h[-1][0]) < 2.5:
                continue
            dedup_h.append(ln)

        if len(dedup_h) >= 2:
            groups: List[List[Tuple[float, float, float]]] = []
            for ln in dedup_h:
                placed = False
                for g in reversed(groups):
                    if (
                        abs(ln[1] - g[0][1]) < 15
                        and abs(ln[2] - g[0][2]) < 15
                        and (ln[0] - g[-1][0]) < ph * 0.65
                    ):
                        g.append(ln)
                        placed = True
                        break
                if not placed:
                    groups.append([ln])
            for g in groups:
                if len(g) < 2:
                    continue
                x0 = min(t[1] for t in g)
                x1 = max(t[2] for t in g)
                y0 = g[0][0]
                y1 = g[-1][0]
                if y1 - y0 < 25:
                    continue
                region = fitz.Rect(x0 - 2, y0 - 2, x1 + 2, y1 + 2)
                if _rect_overlaps_any(region, claimed):
                    continue
                html = _extract_region_as_column_table(page, region)
                if html:
                    results.append((region, html))
                    claimed.append(region)

    # 阶段 3：斑马纹/淡底色无框线表检测（同行逐格底色矩形先合并成条带）
    if detect_borderless:
        raw_fills: List[fitz.Rect] = []
        for d in drawings:
            r = d.get("rect")
            fill = d.get("fill")
            if not r or not fill:
                continue
            if r.y0 < ph * 0.08 or r.y1 > ph * 0.93:
                continue
            if 10.0 <= r.height <= 45.0 and r.width >= 15.0:
                if (
                    isinstance(fill, (tuple, list))
                    and len(fill) == 3
                    and not (fill[0] > 0.99 and fill[1] > 0.99 and fill[2] > 0.99)
                ):
                    if not _rect_overlaps_any(r, claimed):
                        raw_fills.append(r)

        fill_bands: List[fitz.Rect] = []
        if raw_fills:
            raw_fills.sort(key=lambda r: (round(r.y0 / 3.0), r.x0))
            row_clusters: List[List[fitz.Rect]] = [[raw_fills[0]]]
            for r in raw_fills[1:]:
                if (
                    abs(r.y0 - row_clusters[-1][0].y0) <= 3.0
                    and abs(r.y1 - row_clusters[-1][0].y1) <= 3.0
                ):
                    row_clusters[-1].append(r)
                else:
                    row_clusters.append([r])
            for rc in row_clusters:
                union_r = fitz.Rect(
                    min(x.x0 for x in rc),
                    min(x.y0 for x in rc),
                    max(x.x1 for x in rc),
                    max(x.y1 for x in rc),
                )
                if union_r.width >= pw * 0.50:
                    fill_bands.append(union_r)

        if len(fill_bands) >= 2:
            fill_bands.sort(key=lambda r: r.y0)
            band_groups: List[List[fitz.Rect]] = [[fill_bands[0]]]
            for br in fill_bands[1:]:
                prev = band_groups[-1][-1]
                if br.y0 - prev.y1 <= max(35.0, prev.height * 2.5) and abs(br.x0 - prev.x0) < 20:
                    band_groups[-1].append(br)
                else:
                    band_groups.append([br])
            for bg in band_groups:
                if len(bg) < 2:
                    continue
                avg_h = sum(r.height for r in bg) / len(bg)
                region = fitz.Rect(
                    min(r.x0 for r in bg) - 2,
                    bg[0].y0 - 2,
                    max(r.x1 for r in bg) + 2,
                    min(ph * 0.92, bg[-1].y1 + avg_h * 1.15),
                )
                if _rect_overlaps_any(region, claimed):
                    continue
                html = _extract_region_as_column_table(page, region)
                if html:
                    results.append((region, html))
                    claimed.append(region)

    results.sort(key=lambda pair: (pair[0].y0, pair[0].x0))
    return results


@dataclass
class _RawBlock:
    page_idx: int
    bbox: Tuple[float, float, float, float]
    kind: str  # "text" | "table"
    text: str
    max_font: float = 0.0
    dom_font: float = 0.0
    is_bold: bool = False
    line_count: int = 1
    heading_level: int = 0
    col_zone: int = 0  # 0=通栏/单栏, 1=左栏, 2=右栏


def _sort_reading_order(blocks: List[_RawBlock], page_width: float) -> List[_RawBlock]:
    """轻量双栏检测与阅读顺序排序：跨栏顶块 -> 左栏 -> 右栏 -> 跨栏底块。"""
    if len(blocks) < 4:
        return sorted(blocks, key=lambda b: (b.bbox[1], b.bbox[0]))

    mid = page_width / 2.0
    left_blocks = [b for b in blocks if b.bbox[2] <= mid + 12.0]
    right_blocks = [b for b in blocks if b.bbox[0] >= mid - 12.0]
    # 可变 _RawBlock 不可哈希，按对象身份 id(b) 建集合将 O(N^2) 去重降至 O(N)。
    left_ids = {id(b) for b in left_blocks}
    right_ids = {id(b) for b in right_blocks}
    span_blocks = [b for b in blocks if id(b) not in left_ids and id(b) not in right_ids]

    if len(left_blocks) >= 2 and len(right_blocks) >= 2:
        l_min, l_max = min(b.bbox[1] for b in left_blocks), max(b.bbox[3] for b in left_blocks)
        r_min, r_max = min(b.bbox[1] for b in right_blocks), max(b.bbox[3] for b in right_blocks)
        overlap = min(l_max, r_max) - max(l_min, r_min)
        if overlap > 60.0:
            col_top = min(l_min, r_min)
            top_spans = sorted(
                [b for b in span_blocks if b.bbox[3] <= col_top + 15],
                key=lambda b: b.bbox[1],
            )
            bot_spans = sorted(
                [b for b in span_blocks if b.bbox[3] > col_top + 15],
                key=lambda b: b.bbox[1],
            )
            left_blocks.sort(key=lambda b: (b.bbox[1], b.bbox[0]))
            right_blocks.sort(key=lambda b: (b.bbox[1], b.bbox[0]))
            for b in left_blocks:
                b.col_zone = 1
            for b in right_blocks:
                b.col_zone = 2
            return top_spans + left_blocks + right_blocks + bot_spans

    return sorted(blocks, key=lambda b: (b.bbox[1], b.bbox[0]))


def _merge_paragraph_blocks(blocks: List[_RawBlock], body_size: float) -> List[_RawBlock]:
    """同页同栏内将折散的连续普通正文块合并为自然段，绝不合并标题、表格、目录行或表题。"""
    if len(blocks) <= 1:
        return blocks

    text_widths = [
        b.bbox[2] - b.bbox[0]
        for b in blocks
        if b.kind == "text" and b.heading_level == 0 and len(b.text) >= 12
    ]
    typical_width = max(text_widths) if text_widths else 0.0

    def _is_mergeable_prose(b: _RawBlock) -> bool:
        if b.kind != "text" or b.heading_level > 0:
            return False
        t = b.text.strip()
        if not t or _TOC_LEADER_RE.search(t) or _TABLE_CAPTION_RE.match(t):
            return False
        return True

    merged: List[_RawBlock] = []
    for blk in blocks:
        if not merged or not _is_mergeable_prose(blk) or not _is_mergeable_prose(merged[-1]):
            merged.append(blk)
            continue

        prev = merged[-1]
        # 仅在同栏、字号一致、粗细一致、垂直紧邻且水平同栏对齐时考虑合并
        if prev.col_zone != blk.col_zone:
            merged.append(blk)
            continue
        if abs(prev.dom_font - blk.dom_font) > 0.5 or prev.is_bold != blk.is_bold:
            merged.append(blk)
            continue

        v_gap = blk.bbox[1] - prev.bbox[3]
        max_gap = max(9.0, body_size * 0.95)
        if v_gap < -2.0 or v_gap > max_gap:
            merged.append(blk)
            continue

        # 允许首行缩进（2 个中文字符约 2 * body_size）
        if abs(blk.bbox[0] - prev.bbox[0]) > max(26.0, body_size * 2.6):
            merged.append(blk)
            continue

        # 若前一块以句末标点结束且行宽明显不满（<82%常见正文宽），视为自然段落已收尾
        prev_w = prev.bbox[2] - prev.bbox[0]
        if (
            prev.text.rstrip().endswith(_PARA_END_PUNCT)
            and typical_width > 0
            and prev_w < typical_width * 0.82
        ):
            merged.append(blk)
            continue

        # 合并为连续自然段
        prev.text = _join_text_fragments(prev.text, blk.text)
        prev.bbox = (
            round(min(prev.bbox[0], blk.bbox[0]), 2),
            round(min(prev.bbox[1], blk.bbox[1]), 2),
            round(max(prev.bbox[2], blk.bbox[2]), 2),
            round(max(prev.bbox[3], blk.bbox[3]), 2),
        )
        prev.line_count += blk.line_count
        prev.max_font = max(prev.max_font, blk.max_font)

    return merged


def parse_pdf_bytes_fast(
    file_bytes: bytes | Path | str,
    *,
    max_parse_pages: Optional[int] = None,
    strip_header_footer: bool = True,
    detect_three_line: bool = True,
    detect_borderless: bool = True,
    include_preview_extras: bool = True,
    fallback_action: Literal["warn_keep", "auto_mineru", "fail"] = "warn_keep",
) -> Dict[str, Any]:
    """从内存 PDF 字节流或本地文件路径执行路线一轻量快速解析。

    include_preview_extras=False 时跳过预览用 pages_view、大纲/表名二次提取与页码重算校验，
    供生产管线 parsing 阶段极速返回并直接复用 page_mapping。
    fallback_action 控制门控判定 fallback_mineru 时的行为：
      - "warn_keep": 记录告警并保持现有解析行为（不切 MinerU、不报错）
      - "auto_mineru": 立即早退并抛 FastParseFallbackRequiredError(action="auto_mineru")
      - "fail": 立即早退并抛 FastParseFallbackRequiredError(action="fail")
    """
    t_start = time.perf_counter()
    if isinstance(file_bytes, (Path, str)):
        doc = fitz.open(str(file_bytes))
    else:
        doc = fitz.open(stream=file_bytes, filetype="pdf")
    try:
        if doc.needs_pass:
            raise ValueError("PDF 已加密且需要密码，暂不支持快速解析")

        gate = detect_pdf_suitability(doc)
        total_pages = len(doc)
        if gate.get("decision") == "fallback_mineru":
            reason = str(gate.get("reason") or "未满足快速解析条件")
            if fallback_action in ("auto_mineru", "fail"):
                elapsed_ms = round((time.perf_counter() - t_start) * 1000, 1)
                early_stats = {
                    "elapsed_ms": elapsed_ms,
                    "pages_per_sec": 0.0,
                    "total_pages": total_pages,
                    "parsed_pages": 0,
                    "total_chars": 0,
                }
                logger.warning(
                    "PyMuPDF 快速解析门控早退: action={}, reason={}, elapsed_ms={}",
                    fallback_action,
                    reason,
                    elapsed_ms,
                )
                raise FastParseFallbackRequiredError(
                    reason,
                    gate=gate,
                    action=fallback_action,
                    stats=early_stats,
                )
            logger.warning(
                "PyMuPDF 快速解析门控提示 (warn_keep 保持当前结果): reason={}",
                reason,
            )

        limit = min(total_pages, max_parse_pages) if max_parse_pages else total_pages

        # 1) 读取 PDF 内置书签 TOC
        toc_map: Dict[Tuple[int, str], int] = {}
        for lvl, title, page_num in doc.get_toc():
            key = _norm_title_key(title)
            if key:
                toc_map[(page_num - 1, key)] = max(1, min(6, int(lvl)))

        # 2) 第一遍扫描：提取每页文本块 + 表格，并统计正文基准字号与页眉页脚模板
        page_blocks: List[List[_RawBlock]] = []
        page_sizes: List[List[float]] = []
        font_char_counts: Counter = Counter()
        header_counts: Counter = Counter()
        footer_counts: Counter = Counter()

        for p_idx in range(limit):
            page = doc[p_idx]
            pw, ph = float(page.rect.width), float(page.rect.height)
            page_sizes.append([round(pw, 2), round(ph, 2)])

            tables = _detect_page_tables(
                page,
                detect_three_line=detect_three_line,
                detect_borderless=detect_borderless,
            )
            table_rects = [r for r, _ in tables]

            raw_blocks: List[_RawBlock] = []
            for rect, html_tbl in tables:
                raw_blocks.append(
                    _RawBlock(
                        page_idx=p_idx,
                        bbox=(
                            round(rect.x0, 2),
                            round(rect.y0, 2),
                            round(rect.x1, 2),
                            round(rect.y1, 2),
                        ),
                        kind="table",
                        text=html_tbl,
                    )
                )

            pdict = page.get_text("dict", flags=TEXT_FLAGS_NO_IMAGES)
            for b in pdict.get("blocks", []):
                if b.get("type") != 0:
                    continue
                brect = fitz.Rect(b["bbox"])
                if _rect_overlaps_any(brect, table_rects, threshold=0.4):
                    continue

                lines_text: List[str] = []
                span_sizes: Counter = Counter()
                max_sz = 0.0
                bold_chars = 0
                total_c = 0
                for line in b.get("lines", []):
                    lparts = []
                    for span in line.get("spans", []):
                        st = span.get("text", "")
                        if not st:
                            continue
                        lparts.append(st)
                        n_c = len(st.strip())
                        if n_c > 0:
                            sz = round(float(span.get("size", 10.0)), 1)
                            span_sizes[sz] += n_c
                            max_sz = max(max_sz, sz)
                            fname = (span.get("font") or "").lower()
                            flags = int(span.get("flags", 0))
                            if (flags & 16) or any(
                                k in fname for k in ("bold", "hei", "simhei", "black", "heavy")
                            ):
                                bold_chars += n_c
                            total_c += n_c
                    lt = "".join(lparts).replace("\xa0", " ").strip()
                    if lt:
                        lines_text.append(lt)

                if not lines_text:
                    continue
                joined = lines_text[0]
                for nxt in lines_text[1:]:
                    joined = _join_text_fragments(joined, nxt)
                joined = joined.strip()
                if not joined:
                    continue

                if brect.y1 <= ph * 0.095:
                    header_counts[_norm_digits(joined)] += 1
                elif brect.y0 >= ph * 0.905:
                    footer_counts[_norm_digits(joined)] += 1
                else:
                    for sz, cnt in span_sizes.items():
                        font_char_counts[sz] += cnt

                dom_sz = span_sizes.most_common(1)[0][0] if span_sizes else max_sz
                raw_blocks.append(
                    _RawBlock(
                        page_idx=p_idx,
                        bbox=(
                            round(brect.x0, 2),
                            round(brect.y0, 2),
                            round(brect.x1, 2),
                            round(brect.y1, 2),
                        ),
                        kind="text",
                        text=joined,
                        max_font=max_sz,
                        dom_font=dom_sz,
                        is_bold=(total_c > 0 and bold_chars / total_c >= 0.65),
                        line_count=len(lines_text),
                    )
                )

            page_blocks.append(_sort_reading_order(raw_blocks, pw))

        # 3) 计算全局正文基准字号、大字号层级簇与高频页眉页脚集合
        body_size = font_char_counts.most_common(1)[0][0] if font_char_counts else 10.0
        large_sizes = sorted(
            [sz for sz in font_char_counts if sz >= body_size + 0.45],
            reverse=True,
        )
        size_to_level = {sz: min(4, idx + 1) for idx, sz in enumerate(large_sizes)}

        min_repeat = max(2, int(limit * 0.35))
        repeated_headers = (
            {k for k, c in header_counts.items() if c >= min_repeat}
            if strip_header_footer and limit >= 2
            else set()
        )
        repeated_footers = (
            {k for k, c in footer_counts.items() if c >= min_repeat}
            if strip_header_footer and limit >= 2
            else set()
        )

        def classify_heading_level(blk: _RawBlock) -> int:
            txt = blk.text.strip()
            if not txt or len(txt) > 65 or blk.line_count > 2:
                return 0
            if _TOC_LEADER_RE.search(txt) or _TABLE_CAPTION_RE.match(txt):
                return 0
            if txt.endswith(("。", "；", ";", "，", ",")):
                return 0

            nkey = _norm_title_key(txt)
            if (blk.page_idx, nkey) in toc_map:
                return toc_map[(blk.page_idx, nkey)]

            if blk.dom_font >= body_size + 0.45:
                lvl = size_to_level.get(blk.dom_font, 2)
                for reg_lvl, pat in _CHAPTER_RE:
                    if pat.match(txt):
                        return min(lvl, reg_lvl) if reg_lvl == 1 else lvl
                return lvl

            if blk.is_bold:
                for reg_lvl, pat in _CHAPTER_RE:
                    if pat.match(txt):
                        return reg_lvl

            if blk.line_count == 1 and len(txt) <= 45 and not re.search(r"[。！？.!?]\s*$", txt):
                for reg_lvl, pat in _CHAPTER_RE[:-1]:
                    if pat.match(txt):
                        return reg_lvl
            return 0

        # 4) 页眉页脚过滤 -> 标题分类 -> 同栏连续正文块自然段合并
        cleaned_pages: List[List[_RawBlock]] = []
        for p_idx, blocks in enumerate(page_blocks):
            _pw, ph = page_sizes[p_idx]
            kept: List[_RawBlock] = []
            for blk in blocks:
                if blk.kind == "text":
                    if strip_header_footer:
                        norm_k = _norm_digits(blk.text)
                        if blk.bbox[3] <= ph * 0.095 and (
                            norm_k in repeated_headers or _PAGE_FOOTER_RE.match(blk.text)
                        ):
                            continue
                        if blk.bbox[1] >= ph * 0.905 and (
                            norm_k in repeated_footers or _PAGE_FOOTER_RE.match(blk.text)
                        ):
                            continue
                    blk.heading_level = classify_heading_level(blk)
                kept.append(blk)
            cleaned_pages.append(_merge_paragraph_blocks(kept, body_size))

        # 5) 拼装 content + 同步记录精确 page_mapping + 最小兼容 middle_json + 按页预览结构
        md_parts: List[str] = []
        page_mapping: List[Dict[str, Any]] = []
        pdf_info: List[Dict[str, Any]] = []
        pages_view: List[Dict[str, Any]] = []
        cursor = 0
        block_seq = 0

        for p_idx, blocks in enumerate(cleaned_pages):
            pw, ph = page_sizes[p_idx]
            para_blocks: List[Dict[str, Any]] = []
            page_block_views: Optional[List[Dict[str, Any]]] = (
                [] if include_preview_extras else None
            )
            page_md_parts: Optional[List[str]] = [] if include_preview_extras else None
            page_table_count = 0

            for blk in blocks:
                if blk.kind == "text":
                    if blk.heading_level > 0:
                        rendered = f"{'#' * blk.heading_level} {blk.text}"
                        view_kind = "heading"
                        m_block: Dict[str, Any] = {
                            "type": "title",
                            "bbox": list(blk.bbox),
                            "lines": [{"spans": [{"content": blk.text}]}],
                        }
                    else:
                        rendered = blk.text
                        view_kind = "text"
                        m_block = {
                            "type": "text",
                            "bbox": list(blk.bbox),
                            "lines": [{"spans": [{"content": blk.text}]}],
                        }
                else:
                    rendered = blk.text
                    view_kind = "table"
                    page_table_count += 1
                    m_block = {
                        "type": "table",
                        "bbox": list(blk.bbox),
                        "blocks": [
                            {
                                "type": "table_body",
                                "lines": [{"spans": [{"html": blk.text}]}],
                            }
                        ],
                    }

                if md_parts:
                    md_parts.append("\n\n")
                    cursor += 2

                start_pos = cursor
                md_parts.append(rendered)
                cursor += len(rendered)
                end_pos = cursor
                if page_md_parts is not None:
                    page_md_parts.append(rendered)

                block_seq += 1
                bbox_list = list(blk.bbox)
                page_mapping.append(
                    {
                        "start_pos": start_pos,
                        "end_pos": end_pos,
                        "page_num": p_idx + 1,
                        "bbox": bbox_list,
                        "page_size": [pw, ph],
                    }
                )
                para_blocks.append(m_block)
                if page_block_views is not None:
                    page_block_views.append(
                        {
                            "id": f"b_{p_idx + 1}_{block_seq}",
                            "kind": view_kind,
                            "level": blk.heading_level,
                            "markdown": rendered,
                            "start_pos": start_pos,
                            "end_pos": end_pos,
                            "bbox": bbox_list,
                            "page_size": [pw, ph],
                        }
                    )

            pdf_info.append(
                {
                    "page_idx": p_idx,
                    "page_size": [pw, ph],
                    "para_blocks": para_blocks,
                }
            )
            if (
                include_preview_extras
                and page_md_parts is not None
                and page_block_views is not None
            ):
                pages_view.append(
                    {
                        "page_num": p_idx + 1,
                        "page_size": [pw, ph],
                        "markdown": "\n\n".join(page_md_parts),
                        "block_count": len(page_block_views),
                        "table_count": page_table_count,
                        "blocks": page_block_views,
                    }
                )

        content = "".join(md_parts)
        middle_json = json.dumps({"pdf_info": pdf_info}, ensure_ascii=False)

        if not include_preview_extras:
            elapsed_ms = round((time.perf_counter() - t_start) * 1000, 1)
            pages_per_sec = round(limit / max(elapsed_ms / 1000.0, 1e-6), 2) if limit else 0.0
            logger.info(
                "PyMuPDF 快速解析完成: pages={}/{}, chars={}, gate={}, elapsed_ms={}",
                limit,
                total_pages,
                len(content),
                gate.get("decision"),
                elapsed_ms,
            )
            return {
                "content": content,
                "middle_json": middle_json,
                "page_mapping": page_mapping,
                "gate": gate,
                "pages": pages_view,
                "outline": [],
                "tables": [],
                "stats": {
                    "elapsed_ms": elapsed_ms,
                    "pages_per_sec": pages_per_sec,
                    "total_pages": total_pages,
                    "parsed_pages": limit,
                    "total_chars": len(content),
                },
            }

        # 6) 使用项目真实下游函数生成大纲、表格表名及契约健康统计
        sections = parse_sections(content)
        outline = []
        for s in sections:
            sp, ep = lookup_section_page_range(content, page_mapping, s.start_pos, s.tree_end_pos)
            outline.append(
                {
                    "index": s.index,
                    "number": s.number,
                    "title": s.title,
                    "level": s.level,
                    "start_pos": s.start_pos,
                    "end_pos": s.end_pos,
                    "tree_end_pos": s.tree_end_pos,
                    "start_page": sp,
                    "end_page": ep,
                    "is_toc": s.is_toc,
                }
            )

        tbl_matches = list(_BARE_TABLE_RE.finditer(content))
        raw_names: List[str] = []
        page_nums: List[str] = []
        table_anchors: Dict[int, Dict[str, Any]] = {}
        for pv in pages_view:
            for bv in pv["blocks"]:
                if bv["kind"] == "table":
                    table_anchors[bv["start_pos"]] = bv

        for m in tbl_matches:
            pre = content[: m.start()].rstrip()
            nm = _extract_table_name(pre) or _extract_table_header_name(m.group(0)) or "未知"
            pg = lookup_page_num(page_mapping, m.start(), m.end())
            raw_names.append(nm)
            page_nums.append(pg)

        resolved_names = (
            _resolve_continuation_names(raw_names, content, tbl_matches, page_nums)
            if tbl_matches
            else []
        )
        tables_out = []
        for idx, (m, name, pg) in enumerate(zip(tbl_matches, resolved_names, page_nums), 1):
            html_str = m.group(0)
            anchor = table_anchors.get(m.start(), {})
            tables_out.append(
                {
                    "table_index": idx,
                    "table_name": name,
                    "page_num": pg,
                    "start_pos": m.start(),
                    "end_pos": m.end(),
                    "has_span": ('colspan="' in html_str or 'rowspan="' in html_str),
                    "html": html_str,
                    "bbox": anchor.get("bbox"),
                    "page_size": anchor.get("page_size"),
                }
            )

        rebuilt_mapping = build_page_mapping(content, middle_json)
        projection = build_page_projection(middle_json)
        elapsed_ms = round((time.perf_counter() - t_start) * 1000, 1)
        pages_per_sec = round(limit / max(elapsed_ms / 1000.0, 1e-6), 2) if limit else 0.0

        logger.info(
            "快速副解析预览完成: pages={}/{}, chars={}, sections={}, tables={}, elapsed_ms={}",
            limit,
            total_pages,
            len(content),
            len(outline),
            len(tables_out),
            elapsed_ms,
        )

        return {
            "content": content,
            "middle_json": middle_json,
            "page_mapping": page_mapping,
            "gate": gate,
            "pages": pages_view,
            "outline": outline,
            "tables": tables_out,
            "stats": {
                "elapsed_ms": elapsed_ms,
                "pages_per_sec": pages_per_sec,
                "total_pages": total_pages,
                "parsed_pages": limit,
                "total_chars": len(content),
                "section_count": len(outline),
                "table_count": len(tables_out),
                "direct_mapping_count": len(page_mapping),
                "rebuilt_mapping_count": len(rebuilt_mapping),
                "page_projection_count": len(projection) if projection is not None else 0,
            },
        }
    finally:
        doc.close()


def parse_pdf_fast_for_pipeline(
    file_bytes: bytes | Path | str,
    *,
    max_parse_pages: Optional[int] = None,
    fallback_action: Literal["warn_keep", "auto_mineru", "fail"] = "warn_keep",
    return_page_mapping: bool = False,
) -> Tuple[str, str, Dict[str, Any]] | Tuple[str, str, Dict[str, Any], List[Dict[str, Any]]]:
    """供生产解析管线调用的轻量入口。

    默认返回 (content, middle_json_str, gate)；
    当 return_page_mapping=True 时返回 (content, middle_json_str, gate, page_mapping)。
    """
    res = parse_pdf_bytes_fast(
        file_bytes,
        max_parse_pages=max_parse_pages,
        include_preview_extras=False,
        fallback_action=fallback_action,
    )
    if return_page_mapping:
        return res["content"], res["middle_json"], res["gate"], res["page_mapping"]
    return res["content"], res["middle_json"], res["gate"]
