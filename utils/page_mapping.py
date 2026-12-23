"""页码映射工具：将 markdown 文本位置映射到 PDF 页码。"""

from __future__ import annotations

import json
import re
from bisect import bisect_left, bisect_right
from typing import Any, Dict, List, Optional, Sequence, Tuple, Union

from loguru import logger


def _parse_middle_json(middle_json_raw: Union[str, dict]) -> dict:
    """安全解析 middle_json，兼容字符串和 dict。"""
    if isinstance(middle_json_raw, str):
        return json.loads(middle_json_raw)
    return middle_json_raw


def _extract_block_text(block: dict) -> str:
    """从 para_block 中提取纯文本内容。"""
    parts = []
    for line in block.get("lines", []):
        for span in line.get("spans", []):
            content = span.get("content", "")
            if content:
                parts.append(content)
    return " ".join(parts)


# 完整探针优先；渲染差异导致全文不匹配时，再从长到短尝试前缀。
_PROBE_LENS = (160, 80, 40, 25)
_MIN_PROBE_LEN = 8
_MAX_EXTRA_PROBES = 5
_CURSOR_BACK_WINDOW = 2048
_CURSOR_FORWARD_WINDOW = 65536


def _iter_block_texts(block: dict):
    """惰性遍历块内所有非空 content / html 片段，避免中间全量拼接。"""
    stack: List[Any] = [block]
    while stack:
        node = stack.pop()
        if isinstance(node, dict):
            # 逆序入栈以保持与递归 DFS 完全一致的前序遍历顺序
            for key in ("spans", "lines", "blocks"):
                if key in node:
                    stack.append(node[key])
            html = node.get("html")
            if isinstance(html, str) and html:
                yield html
            content = node.get("content")
            if isinstance(content, str) and content:
                yield content
        elif isinstance(node, list):
            for item in reversed(node):
                stack.append(item)


def _extract_block_full_text(block: dict) -> str:
    """提取块内所有非空 content/html 的单空格拼接文本（仅用于页级投影）。"""
    return " ".join(_iter_block_texts(block)).strip()


def _has_nonempty_block_text(block: dict) -> bool:
    """惰性判断块内是否存在任意非空白 content/html，命中首个即短路返回。"""
    return any(text.strip() for text in _iter_block_texts(block))


def _collect_block_probes(block: dict) -> Tuple[List[str], Any, bool]:
    """收集块探针候选 (整体探针 + 最多 5 个最长有效片段)，返回 (probes, bbox, truncated)。

    保留整体探针 probes[0]（历史口径，也是固定窗口补锚边界校验依据）。
    额外片段仅保留 strip 后长度 >= 8 的去重片段；若超出 5 个，选取最长的前 5 个
    并恢复其在块内的原始出现顺序（保证 caption 仍优先于后续 table_body），同时
    返回 truncated=True 供调用方报告截断并保留锚点回退。
    """
    frags = list(_iter_block_texts(block))
    full_probe = " ".join(frags).strip()
    probes = [full_probe]
    truncated = False

    if len(frags) > 1:
        unique_long_frags: List[Tuple[int, str]] = []
        seen = set()
        for idx, raw in enumerate(frags):
            stripped = raw.strip()
            if len(stripped) < _MIN_PROBE_LEN or stripped in seen:
                continue
            seen.add(stripped)
            unique_long_frags.append((idx, stripped))
        if len(unique_long_frags) > _MAX_EXTRA_PROBES:
            truncated = True
            # 先按长度降序（等长按原序）选前 5，再按原始索引升序保序
            top_frags = sorted(
                unique_long_frags,
                key=lambda item: (-len(item[1]), item[0]),
            )[:_MAX_EXTRA_PROBES]
            top_frags.sort(key=lambda item: item[0])
            probes.extend(text for _, text in top_frags)
        else:
            probes.extend(text for _, text in unique_long_frags)

    return probes, block.get("bbox"), truncated


def _block_probes_and_bbox(block: dict):
    """从任意块递归收集探针候选(span content / 表格 html),返回 (probes, bbox)。

    text/title/list 块取 span content;table 块取 caption 的 content 与 table_body
    span 的 html。probes[0] 是所有片段单空格拼接的整体探针(历史口径),其后依次是
    受上限约束并保序的有效片段。
    """
    probes, bbox, _ = _collect_block_probes(block)
    return probes, bbox


def _unique_find(
    md_content: str,
    probes: List[str],
    *,
    start: int = 0,
    end: Optional[int] = None,
    full_only: bool = False,
    hint_pos: Optional[int] = None,
):
    """找范围内唯一探针，返回 (pos, used_len)，有歧义时返回 (-1, 0)。

    完整正文/HTML 可以区分前缀相同的投资说明和表格。局部补锚只允许完整探针，
    避免窗口把原本有歧义的短前缀变成假唯一；不复制窗口字符串，位置始终相对全文。

    传入 hint_pos 时优先在 [hint_pos - 2048, hint_pos + 65536] 邻域内查找，
    但任何命中都会继续校验整个 [start, end)（含窗口跨界重叠区）无二义性，
    绝不把局部唯一误判为全文唯一。
    """
    if end is None:
        end = len(md_content)
    if start >= end:
        return -1, 0

    use_window = False
    win_start = start
    win_end = end
    if hint_pos is not None:
        win_start = max(start, hint_pos - _CURSOR_BACK_WINDOW)
        win_end = min(end, hint_pos + _CURSOR_FORWARD_WINDOW)
        use_window = (win_start < win_end) and (win_start > start or win_end < end)

    for probe in probes:
        lengths = (len(probe),) if full_only else (len(probe), *_PROBE_LENS)
        seen = set()
        for length in lengths:
            candidate = probe[:length].strip()
            clen = len(candidate)
            if clen < _MIN_PROBE_LEN or candidate in seen:
                continue
            seen.add(candidate)

            if use_window:
                overlap = clen - 1
                left_end = min(end, win_start + overlap)
                right_start = max(start, win_end - overlap)
                pos = md_content.find(candidate, win_start, win_end)
                if pos >= 0:
                    # 窗口内重复或窗口外存在其他匹配（含跨界重叠区）均属歧义
                    if md_content.find(candidate, pos + 1, win_end) >= 0:
                        break
                    if win_start > start and md_content.find(
                        candidate, start, min(pos + overlap, left_end)
                    ) >= 0:
                        break
                    if win_end < end and md_content.find(
                        candidate, max(pos + 1, right_start), end
                    ) >= 0:
                        break
                    return pos, clen

                # 窗口内已确证无完整匹配，仅扫窗口外两侧（含跨界重叠区）
                p1 = md_content.find(candidate, start, left_end) if win_start > start else -1
                if p1 >= 0:
                    if md_content.find(candidate, p1 + 1, left_end) >= 0:
                        break
                    if win_end < end and md_content.find(
                        candidate, max(p1 + 1, right_start), end
                    ) >= 0:
                        break
                    return p1, clen

                p2 = md_content.find(candidate, right_start, end) if win_end < end else -1
                if p2 >= 0:
                    if md_content.find(candidate, p2 + 1, end) >= 0:
                        break
                    return p2, clen
                continue

            pos = md_content.find(candidate, start, end)
            if pos < 0:
                continue
            # 从 pos + 1 起查，重叠出现同样属于歧义。
            if md_content.find(candidate, pos + 1, end) < 0:
                return pos, clen
            # 长探针已经重复，它的所有更短前缀必然也重复。
            break
    return -1, 0


# 与 table_service 的表格枚举口径保持一致——两处必须数出同样多、同样顺序的表格，
# 否则「第 i 个表格组 ↔ md 中第 i 张表」的配对会错位。
_TABLE_OPEN_TAG = "<table>"
_TABLE_CLOSE_TAG = "</table>"
_TABLE_OPEN_RE = re.compile(r"<table>", re.IGNORECASE)
_TABLE_CLOSE_RE = re.compile(r"</table>", re.IGNORECASE)


def _iter_table_end_positions(md_content: str) -> List[int]:
    """线性扫描非重叠 <table>...</table> 结束位置，避免未闭合标签下正则二次退化。"""
    if not md_content or "<" not in md_content:
        return []
    ends: List[int] = []
    md_lower = md_content.lower()
    if len(md_lower) == len(md_content):
        # 绝大多数文档大小写折叠后下标 1:1 对齐，直接用线性 str.find
        pos = 0
        open_len = len(_TABLE_OPEN_TAG)
        close_len = len(_TABLE_CLOSE_TAG)
        while True:
            open_pos = md_lower.find(_TABLE_OPEN_TAG, pos)
            if open_pos < 0:
                break
            close_pos = md_lower.find(_TABLE_CLOSE_TAG, open_pos + open_len)
            if close_pos < 0:
                break
            end = close_pos + close_len
            ends.append(end)
            pos = end
        return ends

    # 极端 Unicode 字符 lower() 长度变化时退回纯字面量正则，依然 O(N) 无回溯且下标精确
    pos = 0
    while True:
        open_match = _TABLE_OPEN_RE.search(md_content, pos)
        if open_match is None:
            break
        close_match = _TABLE_CLOSE_RE.search(md_content, open_match.end())
        if close_match is None:
            break
        end = close_match.end()
        ends.append(end)
        pos = end
    return ends


def _is_continuation_table_block(block: dict) -> bool:
    """判定 table 块是否为 MinerU 跨页表格的「后续页空壳」。

    MinerU 把跨页表格合并成一个 <table> 写进 md，middle_json 里只有首页块携带
    完整 html，后续页退化成 {"lines": [], "lines_deleted": true} 的 table_body
    空壳——提不出任何探针文本，因而产不出锚点。

    要求「有 table_body 子块」而不仅是「提不出文本」：扫描件里未转成 HTML 的表格
    块只有 type/bbox、连 blocks 都没有，那种块与跨页无关，误并入表格组会凭空撑大
    末页页码。
    """
    if block.get("type") != "table":
        return False
    if _has_nonempty_block_text(block):
        return False
    return any(
        isinstance(b, dict) and b.get("type") == "table_body"
        for b in block.get("blocks", [])
    )


def _collect_table_groups(pdf_info: List[dict]) -> List[Dict[str, int]]:
    """按 middle_json 顺序收集表格组，返回 [{"first_page", "last_page"}, ...]。

    一个组 = 一个携带 html 的首页块 + 其后紧邻页的连续空壳块。空壳块只在页码恰好
    衔接（`last_page + 1`）时并入，避免相隔数页的异常空壳块把末页拨过头；出现在
    任何有内容块之前的空壳块无组可归，直接忽略。
    """
    groups: List[Dict[str, int]] = []
    for page in pdf_info:
        page_num = page.get("page_idx", 0) + 1
        for block in page.get("para_blocks", []):
            if block.get("type") != "table":
                continue
            if _is_continuation_table_block(block):
                if groups and page_num == groups[-1]["last_page"] + 1:
                    groups[-1]["last_page"] = page_num
                continue
            groups.append({"first_page": page_num, "last_page": page_num})
    return groups


def _collect_table_block_groups(pdf_info: List[dict]) -> List[Dict[str, Any]]:
    """收集跨页表格组，并保留首页块与每页 bbox 的直接引用。

    仅供页码取文使用：页级投影不需要把 middle_json 再反向匹配到整篇 Markdown，
    因而必须保留表格首次出现的块和所有续页块。分组规则与
    ``_collect_table_groups`` 保持一致。
    """
    groups: List[Dict[str, Any]] = []
    for page in pdf_info:
        page_num = page.get("page_idx", 0) + 1
        page_size = page.get("page_size")
        for block_index, block in enumerate(page.get("para_blocks", [])):
            if block.get("type") != "table":
                continue
            if _is_continuation_table_block(block):
                if groups and page_num == groups[-1]["last_page"] + 1:
                    groups[-1]["last_page"] = page_num
                    groups[-1]["blocks"].append((page_num, block, page_size))
                continue
            groups.append(
                {
                    "first_page": page_num,
                    "last_page": page_num,
                    "owner_page": page_num,
                    "owner_block_index": block_index,
                    "owner_block": block,
                    "blocks": [(page_num, block, page_size)],
                }
            )
    return groups


def _projection_bbox(page_num: int, block: dict, page_size: Any) -> List[Dict[str, Any]]:
    """把 middle_json 的块坐标转换为页码取文 ref 可直接使用的 bbox。"""
    bbox = block.get("bbox")
    if not bbox:
        return []
    item: Dict[str, Any] = {"page_num": page_num, "bbox": bbox}
    if page_size:
        item["page_size"] = page_size
    return [item]


def _has_valid_page_projection_structure(pdf_info: List[Any]) -> bool:
    """校验页级投影会直接遍历的 middle_json 基本结构。"""
    for page in pdf_info:
        if not isinstance(page, dict):
            return False
        page_idx = page.get("page_idx", 0)
        if isinstance(page_idx, bool) or not isinstance(page_idx, int) or page_idx < 0:
            return False
        para_blocks = page.get("para_blocks", [])
        if not isinstance(para_blocks, list):
            return False
        for block in para_blocks:
            if not isinstance(block, dict):
                return False
            child_blocks = block.get("blocks")
            if child_blocks is not None and not isinstance(child_blocks, list):
                return False
    return True


def build_page_projection(
    middle_json_raw: Union[str, dict],
) -> Optional[List[Dict[str, Any]]]:
    """将 MinerU 的页级结构投影为可供 ``search_type=page`` 使用的有序文本段。

    返回 ``None`` 表示 middle_json 缺失或格式非法，应走历史 page_mapping 兼容路径；
    返回空列表表示结构数据有效，但页面没有可提取文本（例如纯图片或空白 PDF）。
    """
    if not middle_json_raw:
        return None
    try:
        middle = _parse_middle_json(middle_json_raw)
    except (TypeError, ValueError, json.JSONDecodeError):
        return None
    if not isinstance(middle, dict):
        return None
    pdf_info = middle.get("pdf_info")
    if not isinstance(pdf_info, list):
        return None
    if not _has_valid_page_projection_structure(pdf_info):
        return None

    table_groups = _collect_table_block_groups(pdf_info)
    owner_groups = {
        (group["owner_page"], group["owner_block_index"]): group
        for group in table_groups
    }
    projection: List[Dict[str, Any]] = []

    for page in pdf_info:
        page_num = page.get("page_idx", 0) + 1
        page_size = page.get("page_size")
        pending_text: List[str] = []
        pending_bboxes: List[Dict[str, Any]] = []

        def flush_pending() -> None:
            if not pending_text:
                return
            projection.append(
                {
                    "page_num": page_num,
                    "source_pages": [page_num],
                    "content": "\n".join(pending_text),
                    "bboxes": list(pending_bboxes),
                    "mapping_quality": "middle_json",
                }
            )
            pending_text.clear()
            pending_bboxes.clear()

        for block_index, block in enumerate(page.get("para_blocks", [])):
            if block.get("type") == "table":
                if _is_continuation_table_block(block):
                    continue
                flush_pending()
                group = owner_groups.get((page_num, block_index))
                if not group:
                    continue
                content = _extract_block_full_text(group["owner_block"])
                if not content:
                    continue
                source_pages = list(range(group["first_page"], group["last_page"] + 1))
                page_label: Union[int, str] = (
                    source_pages[0]
                    if len(source_pages) == 1
                    else f"{source_pages[0]}-{source_pages[-1]}"
                )
                bboxes: List[Dict[str, Any]] = []
                for block_page_num, group_block, group_page_size in group["blocks"]:
                    bboxes.extend(_projection_bbox(block_page_num, group_block, group_page_size))
                projection.append(
                    {
                        "page_num": page_label,
                        "source_pages": source_pages,
                        "content": content,
                        "bboxes": bboxes,
                        "mapping_quality": "middle_json",
                    }
                )
                continue

            content = _extract_block_full_text(block)
            if not content:
                continue
            pending_text.append(content)
            pending_bboxes.extend(_projection_bbox(page_num, block, page_size))
        flush_pending()

    return projection


def select_page_projection(
    projection: Optional[Sequence[Dict[str, Any]]], start_page: int, end_page: int
) -> List[Dict[str, Any]]:
    """选择与请求范围相交的页级文本段；跨页表格会完整保留一次。"""
    if not projection:
        return []
    return [
        item
        for item in projection
        if item.get("source_pages")
        and min(item["source_pages"]) <= end_page
        and max(item["source_pages"]) >= start_page
    ]


def _cross_page_table_anchors(
    md_content: str,
    pdf_info: List[dict],
) -> List[Tuple[int, int, int, None, None]]:
    """为跨页表格在 </table> 之后补一个「末页」锚点。

    跨页表格覆盖的第 2..N 页在 middle_json 里全是空壳块、产不出锚点，而
    lookup_page_num 的语义是「取 start_pos 之前最近的锚点页码」——于是表格之后、
    下一个真实锚点之前的正文会继承表格**之前**的页码（实测 22-23 页的表，其后第
    23 页正文被标成第 21 页）。这里按「第 i 个表格组 ↔ md 中第 i 张表」配对，给
    跨页组补一个零宽锚点把页码拨到末页。

    锚点不带 bbox/page_size：它落在表格之外，只作页码分界，挂整表框会让前端在正文
    位置画出表格高亮。组数与 md 中表格数对不上时整体放弃——宁可不补，也不错位污染。
    """
    groups = _collect_table_groups(pdf_info)
    spans = _iter_table_end_positions(md_content)
    if not groups or len(groups) != len(spans):
        return []
    return [
        (end, 0, g["last_page"], None, None)
        for end, g in zip(spans, groups)
        if g["last_page"] > g["first_page"]
    ]


def _longest_nondecreasing_keep(pages: List[int]) -> List[int]:
    """返回要保留的下标(page_num 的最长非降子序列),剔除破坏单调的假唯一锚。"""
    if not pages:
        return []

    tails_val: List[int] = []   # tails_val[k] = 长度 k+1 的非降子序列的最小结尾值
    tails_idx: List[int] = []   # 对应 pages 下标
    prev = [-1] * len(pages)
    for i, v in enumerate(pages):
        j = bisect_right(tails_val, v)
        if j == len(tails_val):
            tails_val.append(v)
            tails_idx.append(i)
        else:
            tails_val[j] = v
            tails_idx[j] = i
        prev[i] = tails_idx[j - 1] if j > 0 else -1
    keep: List[int] = []
    k = tails_idx[-1]
    while k != -1:
        keep.append(k)
        k = prev[k]
    keep.reverse()
    return keep


def _bounded_block_anchors(md_content: str, blocks: list, anchors: list) -> list:
    """在前后全局锚之间补遗漏块；窗口固定、不以补锚递推游标。

    anchors 末项是原始块序号。两端必须完整匹配原始块的整体探针，并在原始块
    顺序、Markdown 位置上都相容。短前缀/块内片段不是可靠的块边界，不开窗口。
    全文首尾没有双侧证据的区域不做局部猜测。
    同一窗口内的认领必须互不重叠且保持块顺序，否则冲突双方均放弃。
    """
    fixed = sorted((a for a in anchors if a[5] >= 0), key=lambda anchor: anchor[5])
    position_order = {anchor[5]: i for i, anchor in enumerate(anchors)}
    additions = []
    for left, right in zip(fixed, fixed[1:]):
        # 原始块相邻还不够：同页阅读顺序可能改变，不能让窗口跨过其他固定锚。
        if position_order[right[5]] != position_order[left[5]] + 1:
            continue
        if any(
            anchor[1] != len(blocks[anchor[5]][0][0])
            or not md_content.startswith(blocks[anchor[5]][0][0], anchor[0])
            for anchor in (left, right)
        ):
            continue
        start, end = left[0] + left[1], right[0]
        if start >= end or right[5] <= left[5] + 1:
            continue
        proposals = []
        for index in range(left[5] + 1, right[5]):
            probes, page_num, bbox, page_size = blocks[index]
            pos, used_len = _unique_find(
                md_content, probes, start=start, end=end, full_only=True,
            )
            if pos >= 0:
                proposals.append((pos, used_len, page_num, bbox, page_size, index))
        # 前缀最大末位置 + 后缀最小起位置，线性排除重叠/逆序的双方。
        next_starts = [end] * len(proposals)
        next_start = end
        for i in range(len(proposals) - 1, -1, -1):
            next_starts[i] = next_start
            next_start = min(next_start, proposals[i][0])
        previous_end = start
        for i, anchor in enumerate(proposals):
            anchor_end = anchor[0] + anchor[1]
            if anchor[0] >= previous_end and anchor_end <= next_starts[i]:
                additions.append(anchor)
            previous_end = max(previous_end, anchor_end)
    return additions


def build_page_mapping_with_meta(
    md_content: str,
    middle_json_raw: Union[str, dict],
) -> Tuple[List[Dict[str, Any]], Dict[str, int]]:
    """构建页码映射并返回诊断统计（truncated_blocks / fallback_anchors）。"""
    meta = {"truncated_blocks": 0, "fallback_anchors": 0}
    if not md_content or not middle_json_raw:
        return [], meta
    middle = _parse_middle_json(middle_json_raw)
    pdf_info = middle.get("pdf_info", [])
    if not pdf_info:
        return [], meta

    # 1) 候选：每块取全局唯一锚（游标邻域优先，命中/未命中均校验全文唯一性）
    blocks = []
    candidates = []  # (pos, used_len, page_num, bbox, page_size, block_index)
    last_cursor = 0
    for page in pdf_info:
        page_num = page.get("page_idx", 0) + 1
        page_size = page.get("page_size")
        for block in page.get("para_blocks", []):
            probes, bbox, truncated = _collect_block_probes(block)
            if truncated:
                meta["truncated_blocks"] += 1
            block_index = len(blocks)
            pos, used_len = _unique_find(md_content, probes, hint_pos=last_cursor)
            if pos < 0:
                # 仅未命中块保留受限片段探针，供后续固定双锚窗口回退补锚
                blocks.append((probes, page_num, bbox, page_size))
                continue
            # 已命中块仅保留整体探针用于固定窗口边界校验，降低驻留内存
            blocks.append(([probes[0]], page_num, bbox, page_size))
            candidates.append((pos, used_len, page_num, bbox, page_size, block_index))
            if pos >= last_cursor - _CURSOR_BACK_WINDOW:
                last_cursor = pos + used_len

    if meta["truncated_blocks"]:
        logger.debug(
            f"page_mapping 探针触发截断: {meta['truncated_blocks']} 个块超出单块上限({_MAX_EXTRA_PROBES})，"
            "已保留整体探针与固定窗口补锚回退"
        )

    if not candidates:
        return [], meta

    # 1.5) 跨页末页锚必须一同参与首次清洗，否则可能提前删除正确的末页正文锚。
    # -1 表示人工分界，不能作为原始块窗口边界，窗口也不能跨过它。
    candidates.extend((*anchor, -1) for anchor in _cross_page_table_anchors(md_content, pdf_info))
    candidates.sort(key=lambda c: c[0])
    keep = _longest_nondecreasing_keep([c[2] for c in candidates])
    candidates = [candidates[i] for i in keep]
    fallback_additions = _bounded_block_anchors(md_content, blocks, candidates)
    meta["fallback_anchors"] = len(fallback_additions)
    candidates.extend(fallback_additions)
    candidates = [c[:5] for c in candidates]

    # 2) 按位置排序
    candidates.sort(key=lambda c: c[0])

    # 3) LIS 单调清洗（page_num 非降）
    keep = _longest_nondecreasing_keep([c[2] for c in candidates])
    candidates = [candidates[i] for i in keep]

    # 4) 组装（schema 不变）
    mapping: List[Dict[str, Any]] = []
    for pos, used_len, page_num, bbox, page_size in candidates:
        entry: Dict[str, Any] = {
            "start_pos": pos,
            "end_pos": pos + used_len,
            "page_num": page_num,
        }
        if bbox:
            entry["bbox"] = bbox
        if page_size:
            entry["page_size"] = page_size
        mapping.append(entry)
    return mapping, meta


def build_page_mapping(
    md_content: str,
    middle_json_raw: Union[str, dict],
) -> List[Dict[str, Any]]:
    """构建 markdown 文本位置 → 页码的映射表（全局唯一锚 + 固定窗口补锚）。

    优先用完整探针/长前缀构建全局唯一锚，经 LIS 单调清洗后，在前后固定锚
    限定的窗口内用完整探针补遗漏块；跨页表格补末页锚，最终仍作单调清洗。
    产出 schema 与历史版本一致，lookup_page_num/lookup_bboxes 无需改动。

    Args:
        md_content: MinerU 返回的 markdown 全文。
        middle_json_raw: MinerU 返回的 middle_json（字符串或 dict）。

    Returns:
        按 start_pos 排序的映射列表，每项: {"start_pos", "end_pos", "page_num",
        "bbox"(可选), "page_size"(可选)}。
    """
    mapping, _ = build_page_mapping_with_meta(md_content, middle_json_raw)
    return mapping


def _entry_start_pos(entry: Dict[str, Any]) -> int:
    return entry["start_pos"]


class PageMappingIndex:
    """页码映射只读索引：预提取 start_pos，供高频批量查询复用。"""

    __slots__ = ("mapping", "positions")

    def __init__(self, mapping: Optional[Sequence[Dict[str, Any]]]) -> None:
        self.mapping: Sequence[Dict[str, Any]] = mapping or ()
        self.positions: List[int] = [m["start_pos"] for m in self.mapping]

    def __bool__(self) -> bool:
        return bool(self.mapping)

    def __len__(self) -> int:
        return len(self.mapping)

    def lookup_page_num(self, start_pos: int, end_pos: int) -> str:
        return lookup_page_num(self, start_pos, end_pos)

    def lookup_bboxes(self, start_pos: int, end_pos: int) -> List[Dict[str, Any]]:
        return lookup_bboxes(self, start_pos, end_pos)

    def split_span_by_pages(self, start_pos: int, end_pos: int) -> List[Dict[str, Any]]:
        return split_span_by_pages(self, start_pos, end_pos)

    def lookup_section_page_range(
        self, content: str, start_pos: int, end_pos: int
    ) -> Tuple[Optional[int], Optional[int]]:
        return lookup_section_page_range(content, self, start_pos, end_pos)


MappingLike = Union[Sequence[Dict[str, Any]], PageMappingIndex]


def _unwrap_mapping(
    mapping: MappingLike,
) -> Tuple[Sequence[Dict[str, Any]], Optional[List[int]]]:
    if isinstance(mapping, PageMappingIndex):
        return mapping.mapping, mapping.positions
    return mapping, None


def _bisect_right_pos(
    entries: Sequence[Dict[str, Any]],
    positions: Optional[List[int]],
    pos: int,
) -> int:
    if positions is not None:
        return bisect_right(positions, pos)
    return bisect_right(entries, pos, key=_entry_start_pos)


def _bisect_left_pos(
    entries: Sequence[Dict[str, Any]],
    positions: Optional[List[int]],
    pos: int,
) -> int:
    if positions is not None:
        return bisect_left(positions, pos)
    return bisect_left(entries, pos, key=_entry_start_pos)


def lookup_page_num(
    mapping: MappingLike,
    start_pos: int,
    end_pos: int,
) -> str:
    """根据文本位置查找对应的页码。

    Args:
        mapping: build_page_mapping 返回的映射列表或 PageMappingIndex。
        start_pos: 查询的起始位置。
        end_pos: 查询的结束位置。

    Returns:
        页码字符串，如 "1" 或 "1-3"。映射为空时返回空字符串。
    """
    entries, positions = _unwrap_mapping(mapping)
    if not entries:
        return ""

    # 查找 start_pos 所在页
    idx = _bisect_right_pos(entries, positions, start_pos) - 1
    if idx < 0:
        idx = 0
    page_start = entries[idx]["page_num"]

    # 查找 end_pos 所在页
    idx_end = _bisect_right_pos(entries, positions, end_pos) - 1
    if idx_end < 0:
        idx_end = 0
    page_end = entries[idx_end]["page_num"]

    if page_start == page_end:
        return str(page_start)
    else:
        return f"{page_start}-{page_end}"


def lookup_bboxes(
    mapping: MappingLike,
    start_pos: int,
    end_pos: int,
) -> List[Dict[str, Any]]:
    """根据文本位置查找命中范围内的块级 bbox 列表。

    Args:
        mapping: build_page_mapping 返回的映射列表或 PageMappingIndex。
        start_pos: 查询的起始位置。
        end_pos: 查询的结束位置。

    Returns:
        [{"page_num": int, "bbox": [x0, y0, x1, y1], "page_size": [w, h]}] 列表。
        锚点块无 bbox（存量老数据）时跳过；映射为空返回空列表。
    """
    entries, positions = _unwrap_mapping(mapping)
    if not entries:
        return []

    # 包含 start_pos 所在块（其锚点可能在 start_pos 之前）
    idx = _bisect_right_pos(entries, positions, start_pos) - 1
    if idx < 0:
        idx = 0

    results: List[Dict[str, Any]] = []
    for i in range(idx, len(entries)):
        m = entries[i]
        if m["start_pos"] > end_pos:
            break
        bbox = m.get("bbox")
        if not bbox:
            continue
        item: Dict[str, Any] = {"page_num": m["page_num"], "bbox": bbox}
        if m.get("page_size"):
            item["page_size"] = m["page_size"]
        results.append(item)
    return results


# 假锚防御：一页 markdown 至少占的字符数（保守下界，实测每页 400~500 字）。
# 页码跳变 >= 2 页时，若被跳过的页在 md 里连这个下界都装不下，判定为假唯一锚。
_MIN_CHARS_PER_PAGE = 100


def to_int_page(raw: Any) -> Optional[int]:
    """把 page_num 归一成 int；无法解析返回 None。

    生产数据是 int，历史数据与测试 fixture 可能是 str。
    公开（无下划线前缀）命名：extraction_service 需要跨模块调用它做页码归一。
    """
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


def split_span_by_pages(
    mapping: MappingLike,
    start_pos: int,
    end_pos: int,
) -> List[Dict[str, Any]]:
    """把全文坐标区间 [start_pos, end_pos) 按页边界切成逐页子段。

    与 lookup_page_num 返回 "2-4" 这类范围串不同，本函数保留区间内每一页的
    真实边界，供调用方给每段各标注单页页码（模型才能知道内容的页分布）。

    Args:
        mapping: build_page_mapping 返回的映射或 PageMappingIndex（按 start_pos 升序、page_num 非降）。
        start_pos: 区间起始位置。
        end_pos: 区间结束位置（不含）。

    Returns:
        [{"page_num": int, "start_pos": int, "end_pos": int}]，按位置升序，
        首尾相接无缝覆盖 [start_pos, end_pos)。mapping 为空或区间为空返回 []。

    页码跳变 >= 2 页且字符数装不下被跳过的页时，判定为 build_page_mapping 遗留的
    假唯一锚并丢弃该切点（详见 _MIN_CHARS_PER_PAGE）。
    """
    entries, positions = _unwrap_mapping(mapping)
    if not entries or end_pos <= start_pos:
        return []

    idx = _bisect_right_pos(entries, positions, start_pos) - 1
    if idx < 0:
        idx = 0

    cur_page = to_int_page(entries[idx]["page_num"])
    if cur_page is None:
        return []

    segments: List[Dict[str, Any]] = []
    seg_start = start_pos

    for i in range(idx + 1, len(entries)):
        m = entries[i]
        cut = m["start_pos"]
        if cut >= end_pos:
            break
        if cut <= seg_start:
            continue
        page = to_int_page(m["page_num"])
        if page is None or page == cur_page:
            continue
        # 假锚防御：mapping 从 cur_page 直接跳到 page，被跳过的 (jump-1) 页内容
        # 只可能落在 [seg_start, cut) 里；装不下就说明 page 是假唯一锚。
        # 拒绝时 seg_start / cur_page 都不推进，后续锚点会被同一判据持续拒绝，
        # 整段因而保持一致的可信页码。
        jump = page - cur_page
        if jump >= 2 and (cut - seg_start) < (jump - 1) * _MIN_CHARS_PER_PAGE:
            continue
        segments.append({"page_num": cur_page, "start_pos": seg_start, "end_pos": cut})
        seg_start = cut
        cur_page = page

    segments.append({"page_num": cur_page, "start_pos": seg_start, "end_pos": end_pos})
    return segments


_HEADING_PREFIX_RE = re.compile(r"#{1,6}[ \t]+")


def lookup_section_page_range(
    content: str,
    mapping: MappingLike,
    start_pos: int,
    end_pos: int,
) -> Tuple[Optional[int], Optional[int]]:
    """计算章节区间 [start_pos, end_pos) 对应的 PDF 起止页码 (start_page, end_page)。

    相比直接对原始区间调用 lookup_page_num：
    1. 跳过行首 Markdown 标题前缀（`# ` 等），避免标题块锚点位于前缀之后而误命中上一页；
    2. 去掉末尾空白并复用 split_span_by_pages 的严格半开区间与假锚防御，避免把下一章首页吞进来；
    3. 若短标题自身未产生锚点且标题行与紧随其后的首块之间无实质正文，起始页对齐至首块页码。

    mapping 为空或区间无效时返回 (None, None)。
    """
    entries, positions = _unwrap_mapping(mapping)
    if not entries or not content or end_pos <= start_pos:
        return None, None

    effective_start = start_pos
    prefix_match = _HEADING_PREFIX_RE.match(content, start_pos, end_pos)
    if prefix_match:
        effective_start = prefix_match.end()

    effective_end = end_pos
    while effective_end > effective_start and content[effective_end - 1].isspace():
        effective_end -= 1
    if effective_end <= effective_start:
        effective_start, effective_end = start_pos, end_pos

    segments = split_span_by_pages(mapping, effective_start, effective_end)
    if not segments:
        return None, None

    start_page = segments[0]["page_num"]
    end_page = segments[-1]["page_num"]

    if len(segments) >= 2:
        nl = content.find("\n", effective_start, effective_end)
        first_line_end = nl if nl >= 0 else effective_end
        anchor_idx = _bisect_left_pos(entries, positions, effective_start)
        has_title_anchor = (
            anchor_idx < len(entries) and entries[anchor_idx]["start_pos"] < first_line_end
        )
        if not has_title_anchor and segments[0]["end_pos"] >= first_line_end:
            between = content[first_line_end:segments[0]["end_pos"]]
            if not between.strip(" \t\r\n#"):
                start_page = segments[1]["page_num"]

    return start_page, end_page
