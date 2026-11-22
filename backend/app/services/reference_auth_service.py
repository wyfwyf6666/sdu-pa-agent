"""参考文献真实性校验服务

检查参考文献是否真实存在、是否疑似 AI 生成文献。
通过 DOI、标题、作者、年份、期刊名等字段交叉验证。
"""

from __future__ import annotations

import logging
import os
import re
from difflib import SequenceMatcher
from typing import Any, Dict, List, Optional

from backend.app.models.academic_integrity import ReferenceStatus
from backend.app.services.external_academic_apis import external_academic_client

LOGGER = logging.getLogger(__name__)

DOI_PATTERN = re.compile(r"\b(10\.\d{4,}/[^\s\"'，。；]+)\b", re.IGNORECASE)

# CNKI-like DOI: 10.27xxx/d.cnki.xxxxx
CNKI_DOI_PATTERN = re.compile(r"10\.\d{4,}/d?\s*\.?\s*cnki\.[^\s\"'，。；]+", re.IGNORECASE)

REF_PATTERNS = [
    # GB/T 7714 [J]: 作者. 题名[J]. 期刊名, 年, 卷(期): 页码.
    re.compile(
        r"\[(?P<idx>\d+)\]\s*"
        r"(?P<authors>[^\.]{2,80})\."
        r"\s*(?P<title>[^\[\.]+?)"
        r"\[(?P<type>[J])\]\."
        r"\s*(?P<journal>[^,]+?),"
        r"\s*(?P<year>\d{4})"
        r"(?:,\s*(?P<volume>\d+)\s*(?:\((?P<issue>[\d\-]+)\))?)?"
        r"(?::\s*(?P<pages>[\d\-]+))?"
    ),
    # GB/T 7714 [M]: 作者. 题名[M]. 出版地: 出版社, 年.
    re.compile(
        r"\[(?P<idx>\d+)\]\s*"
        r"(?P<authors>[^\.]{2,80})\."
        r"\s*(?P<title>[^\[\.]+?)"
        r"\[(?P<type>M)\]\."
        r"\s*(?:(?P<place>[^,:]+?)[:：])?\s*"
        r"(?P<publisher>[^,]+?),"
        r"\s*(?P<year>\d{4})"
    ),
    # GB/T 7714 [D]: 作者. 题名[D]. 学校, 年.
    re.compile(
        r"\[(?P<idx>\d+)\]\s*"
        r"(?P<authors>[^\.]{2,80})\."
        r"\s*(?P<title>[^\[\.]+?)"
        r"\[(?P<type>D)\]\."
        r"\s*(?P<institution>[^,]+?),"
        r"\s*(?P<year>\d{4})"
    ),
    # GB/T 7714 [C]: 作者. 题名[C]//会议名. 地点: 出版者, 年.
    re.compile(
        r"\[(?P<idx>\d+)\]\s*"
        r"(?P<authors>[^\.]{2,80})\."
        r"\s*(?P<title>[^/]+?)"
        r"\[(?P<type>C)\]\s*//"
        r"\s*(?P<conf>[^,]+?),"
    ),
    # GB/T 7714 [N]: 作者. 题名[N]. 报纸名, 日期(版次).
    re.compile(
        r"\[(?P<idx>\d+)\]\s*"
        r"(?P<authors>[^\.]{2,80})\."
        r"\s*(?P<title>[^\[\.]+?)"
        r"\[(?P<type>N)\]\."
        r"\s*(?P<newspaper>[^,]+?),"
    ),
    # GB/T 7714 [EB/OL]: 作者. 题名[EB/OL]. URL, 访问日期.
    re.compile(
        r"\[(?P<idx>\d+)\]\s*"
        r"(?P<authors>[^\.]{2,80})\."
        r"\s*(?P<title>[^\[\.]+?)"
        r"\[(?:EB/OL|EB|OL)\]\."
        r"\s*(?P<url>https?://[^\s,]+)"
    ),
    # APA: Author, A. (Year). Title. Journal, Vol(Issue), Pages.
    re.compile(
        r"(?P<authors>[^\(]+)"
        r"\((?P<year>\d{4})\)\."
        r"\s*(?P<title>[^\.]+)\."
        r"\s*(?P<journal>[^,]+),"
        r"\s*(?P<volume>\d+)\((?P<issue>\d+)\)?,?"
        r"\s*(?P<pages>[\d\-]+)?"
    ),
    # DOI pattern
    re.compile(
        r"(?P<authors>[^\(]+)"
        r"\((?P<year>\d{4})\)"
        r"[^D]*DOI[:\s]*(?P<doi>10\.\d{4,}/[^\s]+)",
        re.IGNORECASE,
    ),
]


# ---------------------------------------------------------------------------
# 扫描件 OCR 文本的参考文献重建
# ---------------------------------------------------------------------------
# 部分学位论文是扫描件（图片）+ OCR 文本层，具有以下特征：
#   1. 全角数字/字母/标点（２０２２、Ｂｏｅｒ、［Ｊ］）；
#   2. OCR 私用区控制字符（U+E5xx，其中 U+E5E5 常充当词间空格）；
#   3. 文献被逐字/逐词换行，页眉、页码穿插其中；
#   4. 编号 [N] 可能跨行（[3\n1]）或被识别成 [3 / 1]、P8]、R0] 等。
# 常规的“按行 + 编号”逻辑无法解析这类文本，需要先做规范化重建。

_OCR_PRIVATE_RE = re.compile(r"[\ue000-\uf8ff]")
# OCR 控制符集中在 \ue000-\ue8ff；\uf000+ 多为 Symbol/Wingdings 数学符号字体，属正常 PDF
_OCR_CONTROL_RE = re.compile(r"[\ue000-\ue8ff]")
_OCR_FULLWIDTH_ALNUM_RE = re.compile(r"[\uff10-\uff19\uff21-\uff3a\uff41-\uff5a]")
_OCR_HEADER_RE = re.compile(
    r"[\u4e00-\u9fa5]{2,12}(?:大学|学院)[\u4e00-\u9fa5（）()A-Za-z]{0,22}"
    r"(?:学位论文|硕士|博士|本科|MBA|MPA|EMBA)"
)
_OCR_HEADER_TAIL_RE = re.compile(r"\(?\s*[A-Za-z]{2,5}\s*\)?\s*学位论文")
_OCR_END_KW = re.compile(
    r"(?:附\s*录\s*[0-9A-Za-z一二三四五六七八九十]*|致\s*谢|后\s*记|"
    r"作者简介|攻读[^\n]{0,8}学位[^\n]{0,10}期间|学位期间|"
    r"独创性声明|论文使用授权|ACKNOWLEDGMENTS?|APPENDIX)"
)
_OCR_MARK_RE = re.compile(r"\[(\d{1,3})\]")


def _to_halfwidth(s: str) -> str:
    """全角 ASCII 字符（数字、字母、标点、全角空格）转半角。"""
    out = []
    for ch in s:
        code = ord(ch)
        if code == 0x3000:
            code = 32
        elif 0xFF01 <= code <= 0xFF5E:
            code -= 0xFEE0
        out.append(chr(code))
    return "".join(out)


def looks_like_ocr_text(text: str) -> bool:
    """判断文本是否为扫描件 OCR 结果（需要规范化重建）。"""
    if not text:
        return False
    # 特征1：OCR 控制符（\ue000-\ue8ff；排除 \uf000+ 的数学符号字体）
    if len(_OCR_CONTROL_RE.findall(text)) >= 5:
        return True
    # 特征2：大量全角数字/字母 + 逐字换行（平均行长很短）
    if len(_OCR_FULLWIDTH_ALNUM_RE.findall(text)) >= 30:
        non_empty = [ln.strip() for ln in text.split("\n") if ln.strip()]
        if non_empty and sum(len(ln) for ln in non_empty) / len(non_empty) < 18:
            return True
    return False


def _normalize_ocr_text(text: str) -> str:
    """规范化 OCR 文本：全角转半角、私用区字符、跨行编号、页眉页码、逐字换行。"""
    t = _to_halfwidth(text)
    t = t.replace("〇", "0")
    # U+E5E5 在扫描件中充当词间空格；其余 OCR 私用区控制字符（换行/分页/页眉）删除
    t = t.replace("\ue5e5", " ")
    t = _OCR_PRIVATE_RE.sub("", t)
    # 合并跨行编号 [N]
    t = re.sub(r"\[\s*(\d{1,3})\s*\]", r"[\1]", t)
    # 按行去除页眉/孤立页码
    kept = []
    for ln in t.split("\n"):
        s = ln.strip()
        if not s:
            continue
        if re.fullmatch(r"\d{1,4}[.。]?", s):
            continue
        if len(s) <= 36 and _OCR_HEADER_RE.search(s):
            continue
        kept.append(s)
    t = "\n".join(kept)
    # 折叠所有换行（英文词间空格已由词间空格符 / 全角空格保留）
    t = t.replace("\n", "")
    # 折叠后再清除页眉片段（可能夹在条目中间）
    t = _OCR_HEADER_RE.sub("", t)
    t = _OCR_HEADER_TAIL_RE.sub("", t)
    # 中文字符与中文标点之间的空格删除
    t = re.sub(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[\u4e00-\u9fff])", "", t)
    t = re.sub(r"(?<=[\u4e00-\u9fff])[ \t]+(?=[，。；：、？！.,:;?])", "", t)
    t = re.sub(r"(?<=[，。；：、？！.,:;?])[ \t]+(?=[\u4e00-\u9fff])", "", t)
    t = re.sub(r"[ \t]{2,}", " ", t)
    # 高频 OCR 错字：宄（guǐ）多为“究”的误识；“一一”后接副标题引导词时多为破折号
    t = t.replace("研宄", "研究")
    t = re.sub(r"一一(?=基于|一个|一项|以|对)", "——", t)
    return t


def _find_ocr_reference_span(t: str) -> Optional[tuple]:
    """在规范化文本中定位参考文献区域 (start, end)，返回 None 表示未找到。"""
    marks = [(m.start(), int(m.group(1))) for m in _OCR_MARK_RE.finditer(t)]
    if not marks:
        return None
    best = None
    # 从每个 [1] 开始贪心匹配编号递增链（允许个别编号缺失；容忍 OCR 丢个位）
    for i, (pos, num) in enumerate(marks):
        if num != 1:
            continue
        end_pos, expected, count = pos, 2, 1
        for j in range(i + 1, len(marks)):
            p2, n2 = marks[j]
            if expected <= n2 <= expected + 4 and p2 - end_pos < 3000:
                end_pos, expected, count = p2, n2 + 1, count + 1
            elif n2 < expected - 6:
                # OCR 把 X1 识别成 X（如 [31] -> [3]），视为噪声跳过
                continue
            else:
                break
        if best is None or count > best[2]:
            best = (pos, end_pos, count)
    if not best or best[2] < 3:
        return None
    start, end = best[0], best[1]
    # 用末尾关键词（附录/致谢等）截断
    tail_m = _OCR_END_KW.search(t, end)
    if tail_m and tail_m.start() - end < 3000:
        end = tail_m.start()
    return start, end


def _renumber_ocr_entries(entries: List[str]) -> List[str]:
    """修复 OCR 丢失十位/个位导致的重复编号（如 [3] 实为 [31]）。"""
    fixed: List[str] = []
    expected = 1
    for e in entries:
        m = re.match(r"^\s*\[(\d{1,3})\](.*)$", e, re.S)
        if not m:
            fixed.append(e)
            continue
        num, body = int(m.group(1)), m.group(2)
        if num < expected:
            num = expected
        expected = num + 1
        fixed.append(f"[{num}]{body}")
    return fixed


def extract_ocr_reference_entries(text: str) -> Optional[List[str]]:
    """从扫描件 OCR 文本中重建参考文献条目；非 OCR 或无法定位时返回 None。"""
    if not looks_like_ocr_text(text):
        return None
    t = _normalize_ocr_text(text)
    span = _find_ocr_reference_span(t)
    if not span:
        return None
    start, end = span
    seg = t[start:end]
    seg = _OCR_MARK_RE.sub(r"\n[\1]", seg)
    entries: List[str] = []
    for e in seg.split("\n"):
        e = e.strip()
        if not e:
            continue
        cut = _OCR_END_KW.search(e)
        if cut:
            e = e[: cut.start()].strip()
        if len(e) >= 12:
            entries.append(e)
    entries = _renumber_ocr_entries(entries)
    return entries or None


# ---------------------------------------------------------------------------
# RapidOCR（整页 OCR）文本的参考文献重建
# ---------------------------------------------------------------------------
# 与上面的"扫描件 OCR 文本层"（私用区控制符）不同：RapidOCR 输出为正常半角、
# 无私用区，但参考文献区具有：①编号 [N] 在行首、一条文献跨多行；②知网/学位
# 论文页眉与页码独立成行并反复出现；③文献类型标记 [J] 被识别成 []/[JJ/[J1/
# [JI/[J]J；④编号右括号变形 [N]］/[N】/[N］；⑤编号整段丢失致相邻条目卷期粘连。
_RAPID_CNKI_LINE = re.compile(r"^中国知网\s*$")
_RAPID_URL_LINE = re.compile(r"^https?:/{1,2}\s*(?:www\.)?\s*cnki\s*\.?\s*net\S*$")
_RAPID_THESIS_HDR = re.compile(
    r"^[\u4e00-\u9fa5（）()A-Za-z]{0,26}(?:大学|学院)[\u4e00-\u9fa5（）()A-Za-z]{0,18}"
    r"(?:学位论文|硕士|博士|MPA|MBA|EMBA)\s*[）)]?\s*$"
)
_RAPID_CNKI_INLINE = [
    re.compile(r"\d{1,3}\s*中国知网\s*https?:/{1,2}\s*(?:www\.)?\s*cnki\s*\.?\s*net\S*"),
    re.compile(r"中国知网\s*https?:/{1,2}\s*(?:www\.)?\s*cnki\s*\.?\s*net\S*"),
    re.compile(r"https?:/{1,2}\s*(?:www\.)?\s*cnki\s*\.?\s*net\S*"),
]
_RAPID_NUM_HEAD = re.compile(r"^\s*\[([0-9lIioO]{1,3})\s*[\]］】）\)]*\s*(.*)$")
_RAPID_TYPE_BROKEN = [
    re.compile(r"\[\s*[Jj][JjIl1]{0,2}\s*[\]］】）\)]?\s*[JjIl1]?\s*[.．。，,]?"),
    re.compile(r"(?<=[\u4e00-\u9fa5])\s*(?:JI|J1|Jl|JJ)\s*[.．。，,]"),
]
_RAPID_TYPE_EMPTY = re.compile(r"\[\s*[\]］】）\)]\s*[.．。，,]?")
_RAPID_TYPE_TAIL_BR = re.compile(r"(\[J\])[.．。，,]?\s*[\]］】）\)]+\s*[.．。，,]?")
_RAPID_TYPE_TAIL_J = re.compile(r"(\[J\])\s*[JjIl1]\s*[.．。，,]?")
_RAPID_TYPE_MARK = re.compile(r"\[\s*[Jj][JjIl1]{0,2}")
_RAPID_VOLPAGE = re.compile(r"(?:19|20)\d{2}[\s\S]{0,30}?\d{1,3}\s*[-—–]\s*\d{1,3}")
_RAPID_FRAG_JOURNAL = re.compile(
    r"^[\u4e00-\u9fa5]{0,8}?(?:社会科学版|社会科学|大学学报|行政管理|学报|社版|论坛|评论|研究|科学|管理|时代|出版)"
    r"\s*[）)]?\s*[，,．.]?\s*\d{4}"
)
_RAPID_FRAG_BAN = re.compile(r"^[\u4e00-\u9fa5]{0,6}版?\s*[）)]\s*[，,．.]\s*\d{4}")
_RAPID_FRAG_YEAR = re.compile(r"^(?:19|20)\d{2}\s*[，,（(]")
_RAPID_PAGEROW = re.compile(r"^[\d\s：:，,。．.（）()\-—–+]+$")
_RAPID_PAGENOISE = re.compile(r"^\d{1,3}\s+(?:and|the|of|to|in|for|on|with|a|an|is|are)\s*$")


def _is_rapidocr_text(text: str) -> bool:
    """判断是否为 RapidOCR 整页 OCR 输出（需要按行重建参考文献）。"""
    if not text:
        return False
    # 强信号：知网水印（每页页脚）
    if len(re.findall(r"中国知网", text)) >= 3 and len(re.findall(r"cnki\s*\.?\s*net", text)) >= 2:
        return True
    # 学位论文页眉重复
    if (
        len(re.findall(r"(?:大学|学院)[\u4e00-\u9fa5（）()A-Za-z]{0,18}(?:学位论文|硕士|博士)", text)) >= 3
        and _OCR_MARK_RE.search(text)
    ):
        return True
    # 参考文献区：足够多的行首编号 + 多个空/畸形类型标记（正常文本版不会出现 []）
    heads = len(re.findall(r"(?:^|\n)\s*\[\d{1,3}\s*[\]］】）\)]?\s*[\u4e00-\u9fa5A-Za-z]", text))
    empty_type = len(re.findall(r"\[\s*\]\s*[.．。，,]?", text))
    broken_type = len(re.findall(r"\[\s*[Jj][JjIl1](?=[.．。，,\s])", text))
    if heads >= 10 and (empty_type + broken_type) >= 4:
        return True
    return False


def _rapid_clean_num(s: str):
    s = s.replace("l", "1").replace("I", "1").replace("i", "1").replace("|", "1")
    s = s.replace("o", "0").replace("O", "0")
    try:
        return int(s)
    except ValueError:
        return None


def _rapid_fix_type(s: str) -> str:
    """修复 OCR 损坏的文献类型标记，统一为 [J]。"""
    for r in _RAPID_TYPE_BROKEN:
        s = r.sub("[J].", s)
    s = _RAPID_TYPE_EMPTY.sub("[J].", s)
    s = _RAPID_TYPE_TAIL_BR.sub(r"\1.", s)
    s = _RAPID_TYPE_TAIL_J.sub(r"\1.", s)
    s = s.replace("[J].,", "[J].").replace("[J].，", "[J].").replace("[J].。", "[J].")
    return s


def _rapid_has_volume(b: str) -> bool:
    return bool(_RAPID_VOLPAGE.search(b))


def _rapid_has_pages(b: str) -> bool:
    return bool(re.search(r"\d{1,3}\s*[-—–]\s*\d{1,3}", b))


def _rapid_fragment_head(b: str) -> str:
    """无编号续行的性质：pagerow 页码 / fragment 卷期残片 / full 半条 / continue 续行。"""
    s = b.strip()
    if _RAPID_PAGEROW.match(s):
        return "pagerow"
    if _RAPID_FRAG_JOURNAL.match(s) or _RAPID_FRAG_BAN.match(s) or _RAPID_FRAG_YEAR.match(s):
        return "fragment"
    if _RAPID_TYPE_MARK.search(s) and _rapid_has_volume(s):
        head = _RAPID_TYPE_MARK.split(s, 1)[0]
        return "full" if len(re.findall(r"[\u4e00-\u9fa5]", head)) >= 4 else "fragment"
    if _rapid_has_volume(s):
        pre = re.split(r"(?:19|20)\d{2}", s, 1)[0]
        return "fragment" if len(re.findall(r"[\u4e00-\u9fa5]", pre)) < 4 else "continue"
    return "continue"


def _rapid_join_line(prev: str, cur: str) -> str:
    """拼接 OCR 跨行：中文直连，英文/数字加空格，连字符断词合并。"""
    prev = prev.rstrip()
    if not prev:
        return cur.strip()
    cur = cur.strip()
    if re.search(r"[A-Za-z]-$", prev) and re.match(r"^[A-Za-z]", cur):
        return prev[:-1] + cur
    last, first = prev[-1], cur[0]
    if re.match(r"[\u4e00-\u9fa5]", last) and re.match(r"[\u4e00-\u9fa5，。；：、？！）】]", first):
        return prev + cur
    if re.match(r"[，。；：、（【「『《]", last) and re.match(r"[\u4e00-\u9fa5]", first):
        return prev + cur
    if re.match(r"[\u4e00-\u9fa5]", last) and re.match(r"[0-9]", first):
        return prev + cur
    return prev + " " + cur


def _rapid_rows_from_text(text: str) -> List[tuple]:
    """拼接文本 -> (page, line)；无页边界时 page=0。"""
    return [(0, ln) for ln in text.split("\n")]


def _rapid_rows_from_pages(page_texts: List[str]) -> List[tuple]:
    """逐页文本 -> (page, line)，page 从 1 开始。"""
    rows: List[tuple] = []
    for pno, ptext in enumerate(page_texts, 1):
        for ln in ptext.split("\n"):
            rows.append((pno, ln))
    return rows


def _rapid_clean_rows(rows: List[tuple]) -> List[tuple]:
    """逐行删除页眉/页码/噪声，返回 (page, clean_line)。"""
    out: List[tuple] = []
    for page, raw in rows:
        s = raw.strip()
        if not s:
            continue
        if re.fullmatch(r"\d{1,4}", s):
            continue
        if _RAPID_PAGENOISE.match(s):
            continue
        if _RAPID_CNKI_LINE.match(s):
            continue
        if _RAPID_URL_LINE.match(s):
            continue
        if _RAPID_THESIS_HDR.match(s):
            continue
        for r in _RAPID_CNKI_INLINE:
            s = r.sub(" ", s)
        s = s.strip()
        if s:
            out.append((page, s))
    return out


def _rapid_aggregate(rows: List[tuple]) -> tuple:
    """按行首编号聚合，返回 (entries, entry_pages)。"""
    clean = rows
    start = -1
    for i, (_, s) in enumerate(clean):
        if re.fullmatch(r"参\s*考\s*文\s*献\s*[:：]?", s):
            start = i + 1
            break
    if start < 0:
        for i, (_, s) in enumerate(clean):
            m = _RAPID_NUM_HEAD.match(s)
            if m and _rapid_clean_num(m.group(1)) == 1:
                start = i
                break
    if start < 0:
        return [], []

    entries: List[str] = []
    pages: List[int] = []
    cur: Optional[str] = None
    cur_page: int = 0
    pending: Optional[str] = None

    def flush():
        nonlocal cur, cur_page
        if cur is not None:
            entries.append(cur)
            pages.append(cur_page)
        cur = None
        cur_page = 0

    for page, s in clean[start:]:
        if re.match(r"^附\s*录", s) or re.fullmatch(r"(?:致\s*谢|后\s*记|作者简介)", s):
            break
        m = _RAPID_NUM_HEAD.match(s)
        if m and _rapid_clean_num(m.group(1)) is not None:
            # 待处理的无编号半条若已构成完整文献，先落盘
            if pending is not None and _rapid_has_volume(pending) and _RAPID_TYPE_MARK.search(pending):
                flush()
                cur = _rapid_fix_type(pending)
                cur_page = page
                flush()
            else:
                flush()
            pending = None
            cur = _rapid_fix_type(m.group(2).strip())
            cur_page = page
            continue
        if cur is None:
            continue
        kind = _rapid_fragment_head(s)
        s2 = _rapid_fix_type(s)
        if kind == "pagerow":
            if pending is not None:
                pending = _rapid_join_line(pending, s2)
            elif _rapid_has_pages(cur):
                continue
            else:
                cur = _rapid_join_line(cur, s2)
        elif kind == "fragment" and _rapid_has_volume(cur):
            pending = None  # 另一条文献的卷期残片，丢弃
        elif kind == "full" and _rapid_has_volume(cur):
            flush()
            cur = _rapid_join_line(pending, s2) if pending else s2
            cur_page = page
            pending = None
        elif kind == "continue" and _rapid_has_volume(cur):
            pending = _rapid_join_line(pending, s2) if pending else s2
        else:
            if pending is not None:
                cur = _rapid_join_line(cur, pending)
                pending = None
            cur = _rapid_join_line(cur, s2)
    if pending is not None and _rapid_has_volume(pending) and _RAPID_TYPE_MARK.search(pending):
        flush()
        cur = _rapid_fix_type(pending)
        cur_page = pages[-1] + 1 if pages else 0
    flush()

    out_entries: List[str] = []
    out_pages: List[int] = []
    for e, pg in zip(entries, pages):
        e = re.sub(r"\s+", " ", e).strip()
        for r in _RAPID_CNKI_INLINE:
            e = r.sub(" ", e)
        e = re.sub(r"\s+", " ", e).strip()
        e = re.sub(r"^[］】）\)\]]+\s*", "", e)
        if len(re.findall(r"[\u4e00-\u9fa5]", e)) < 4 and not re.search(r"[A-Za-z]{6,}", e):
            continue
        out_entries.append(e)
        out_pages.append(pg)
    return out_entries, out_pages


def extract_rapidocr_reference_entries(text: str) -> Optional[List[str]]:
    """从 RapidOCR 整页 OCR 文本中按行重建参考文献条目。"""
    if not _is_rapidocr_text(text):
        return None
    rows = _rapid_clean_rows(_rapid_rows_from_text(text))
    entries, _ = _rapid_aggregate(rows)
    return entries or None


def extract_rapidocr_entries_with_pages(page_texts: List[str]) -> tuple:
    """逐页 OCR 文本 -> (entries, entry_pages)，用于前端点击跳转。"""
    joined = "\n".join(page_texts)
    if not _is_rapidocr_text(joined):
        return [], []
    rows = _rapid_clean_rows(_rapid_rows_from_pages(page_texts))
    return _rapid_aggregate(rows)


def locate_numbered_reference_pages(page_texts: List[str]) -> Dict[int, int]:
    """正常文本版 PDF：扫描每页行首编号 [N]，建立 条目序号(1-based) -> 页码。

    只在“参考文献”标题页之后扫描，避免正文/脚注中零散的行首 [N]（如正文里的
    夹注、脚注编号）被误当成参考文献条目，把条目定位到正文引用页。
    """
    heading_re = re.compile(
        r"^\s*(?:参\s*考\s*文\s*献|参考资料|注释与参考文献|References|Bibliography)\s*[:：]?\s*$",
        re.IGNORECASE,
    )
    num_re = re.compile(r"\s*\[(\d{1,3})\s*[\]］】）\)]")

    def page_nums(ptext: str) -> List[int]:
        nums: List[int] = []
        for line in ptext.split("\n"):
            m = num_re.match(line.strip())
            if m:
                nums.append(int(m.group(1)))
        return nums

    total = len(page_texts)
    # 定位参考文献起始页：标题所在页（该页或其后 2 页内出现行首 [1]）。
    # 取最后一个满足条件的标题页，避免目录页中的“参考文献”条目误判。
    ref_start: Optional[int] = None
    for pno in range(1, total + 1):
        ptext = page_texts[pno - 1]
        if any(heading_re.match(ln.strip()) for ln in ptext.split("\n")):
            for q in range(pno, min(pno + 2, total) + 1):
                if 1 in page_nums(page_texts[q - 1]):
                    ref_start = pno
                    break
    if ref_start is None:
        # 无标题：直接定位首个出现行首 [1] 的页
        for pno in range(1, total + 1):
            if 1 in page_nums(page_texts[pno - 1]):
                ref_start = pno
                break
    if ref_start is None:
        ref_start = 1  # 回退：全文扫描

    mapping: Dict[int, int] = {}
    for pno in range(ref_start, total + 1):
        for n in page_nums(page_texts[pno - 1]):
            if n not in mapping:
                mapping[n] = pno
    return mapping


def extract_references(text: str) -> List[str]:
    """从论文全文中提取参考文献列表"""
    refs, _ = extract_references_with_debug(text)
    return refs


def extract_references_with_debug(text: str) -> tuple:
    """提取参考文献 + 调试信息"""
    debug = {
        "raw_text_length": len(text),
        "contains_reference_heading": False,
        "reference_heading_index": -1,
        "reference_section_found": False,
        "extract_method": "failed",
        "detected_reference_markers": [],
        "extracted_entry_count": 0,
        "parser_warnings": [],
    }

    # RapidOCR 整页 OCR（扫描件）：行首编号 + 知网页眉 + 损坏的 [J] 标记，按行重建
    if _is_rapidocr_text(text):
        rapid_entries = extract_rapidocr_reference_entries(text)
        if rapid_entries:
            debug["extract_method"] = "rapidocr_rebuild"
            debug["reference_section_found"] = True
            debug["extracted_entry_count"] = len(rapid_entries)
            debug["parser_warnings"].append("检测到整页 OCR 扫描件，已按 OCR 行结构重建参考文献")
            return rapid_entries, debug
        debug["parser_warnings"].append("疑似整页 OCR 扫描件，但未能定位参考文献区，回退常规解析")

    # 扫描件 OCR 快速路径：全角 + 私用区 + 逐字换行的文本直接重建
    if looks_like_ocr_text(text):
        ocr_entries = extract_ocr_reference_entries(text)
        if ocr_entries:
            debug["extract_method"] = "ocr_rebuild"
            debug["reference_section_found"] = True
            debug["extracted_entry_count"] = len(ocr_entries)
            debug["parser_warnings"].append("检测到扫描件 OCR 文本，已按 OCR 规范化重建参考文献")
            return ocr_entries, debug
        debug["parser_warnings"].append("疑似扫描件 OCR 文本，但未能定位参考文献区，回退常规解析")

    # Normalize: fullwidth -> halfwidth, merge spaces
    normalized = text
    normalized = normalized.replace("　", " ")
    normalized = re.sub(r"［", "[", normalized)  # ［ -> [
    normalized = re.sub(r"］", "]", normalized)  # ］ -> ]
    normalized = re.sub(r"【", "[", normalized)  # 【 -> [
    normalized = re.sub(r"】", "]", normalized)  # 】 -> ]
    normalized = re.sub(r"[ \t]{2,}", " ", normalized)

    ref_section_patterns = [
        r"^(?:参\s*考\s*文\s*献|参考资料|注释与参考文献|References|Bibliography)\s*[:：]?\s*$",
        r"^(?:参\s*考\s*文\s*献|参考资料|注释与参考文献|References|Bibliography)\s*[:：]+\s*.+$",
        r"^#+\s*(?:参考文献|References|Bibliography)",
        r"^【\s*参\s*考\s*文\s*献\s*】\s*[:：]*",
        r"^\[\s*参\s*考\s*文\s*献\s*\]\s*[:：]*",
    ]
    lines = normalized.split("\n")
    ref_start = -1
    for i, line in enumerate(lines):
        for pat in ref_section_patterns:
            if re.match(pat, line.strip()):
                ref_start = i
                debug["contains_reference_heading"] = True
                debug["reference_heading_index"] = i
                break
        if ref_start >= 0:
            break

    if ref_start < 0:
        # Fallback: search for [1] marker in last 30% of text
        total_lines = len(lines)
        search_start = max(0, int(total_lines * 0.7))
        for i in range(search_start, total_lines):
            if re.match(r"^\s*\[\s*\d+\s*\]", lines[i].strip()):
                ref_start = i - 1  # start from line before first numbered ref
                debug["parser_warnings"].append("参考文献标题未找到，使用编号回退定位")
                break

    if ref_start < 0:
        ref_start = max(0, len(lines) - 50)

    ref_lines = lines[ref_start:]
    # Clean the first line: remove heading so it doesn't become a ref entry
    if ref_lines and re.match(r"^(?:参\s*考\s*文\s*献|参考资料|注释与参考文献|References|Bibliography)", ref_lines[0].strip()):
        cleaned_first = re.sub(
            r"^(?:参\s*考\s*文\s*献|参考资料|注释与参考文献|References|Bibliography)\s*[:：]?\s*",
            "", ref_lines[0], count=1
        )
        if cleaned_first.strip():
            ref_lines[0] = cleaned_first
        else:
            ref_lines = ref_lines[1:]

    ref_text = "\n".join(ref_lines)
    debug["reference_section_found"] = len(ref_text.strip()) > 20
    debug["reference_section_length"] = len(ref_text)
    debug["reference_section_preview"] = ref_text[:500]

    # Merge cross-line refs: join continuation lines, but DON'T merge across
    # numbered markers OR author-year patterns (e.g., "Surname (2020)" or "Surname 2020")
    new_entry_re = re.compile(
        r"^\s*"
        r"(?:"
        r"[\[\(（]\s*\d+\s*[\]\)）\.\．、]"  # numbered marker: [1], (1), 1.
        r"|"
        r"[A-Z][a-z]+.*?\((?:19|20)\d{2}\)"  # Author (Year)
        r"|"
        r"[A-Z][a-z]+.*?\b(?:19|20)\d{2}\b"  # Author Year
        r")"
    )
    merged_lines = []
    for line in ref_lines:
        stripped = line.strip()
        if not stripped:
            merged_lines.append("")
            continue
        if merged_lines and merged_lines[-1] and not new_entry_re.match(stripped):
            merged_lines[-1] = merged_lines[-1] + " " + stripped
        else:
            merged_lines.append(stripped)
    ref_text = "\n".join(merged_lines)

    # 去掉参考文献末尾粘连的“附录/致谢/后记/调查问卷/作者简介”等后续章节内容。
    # 这些内容常和最后一条文献落在同一行（OCR 换行已被上面合并），
    # 只在“长行中后段”命中时截断，避免误伤短的章节标题行或正文里正常的“见附录”。
    _tail_pat = re.compile(
        r'(?:附\s*录\s*[0-9一二三四五六七八九十]*|致\s*谢|后\s*记|作者简介|'
        r'攻读[^\s]{0,8}学位[^\s]{0,8}期间|ACKNOWLEDGMENTS?|APPENDIX)'
    )
    _cut_lines = []
    for _ln in ref_text.split("\n"):
        m = _tail_pat.search(_ln)
        if m and len(_ln) > 40 and m.start() > 20:
            _ln = _ln[:m.start()]
        _cut_lines.append(_ln)
    ref_text = "\n".join(_cut_lines)

    # Find all numbered markers
    marker_regex = r'(?:^|\n)\s*(?:\[\s*\d{1,3}\s*\]|\(\s*\d{1,3}\s*\)|（\s*\d{1,3}\s*）|\d{1,3}\s*[\.\．、)]\s+)'
    markers = list(re.finditer(marker_regex, ref_text))
    # Filter out false markers (journal page numbers like "154." not followed by ref content)
    valid_markers = []
    for m in markers:
        after = ref_text[m.end():m.end() + 30].strip()
        # Real ref marker is followed by author name or Chinese chars, not lowercase or number
        looks_like_ref = bool(after and (after[0].isupper() or '一' <= after[0] <= '鿿'))
        looks_like_page = bool(re.match(r'^\d', after))  # e.g., "154." followed by another number
        if looks_like_ref or not looks_like_page:
            valid_markers.append(m)
    markers = valid_markers
    debug["detected_reference_markers"] = [m.group().strip() for m in markers[:10]]

    # Split by marker positions
    if len(markers) >= 1:
        entries = []
        for idx, m in enumerate(markers):
            start = m.start()
            if idx + 1 < len(markers):
                end = markers[idx + 1].start()
            else:
                end = len(ref_text)
            entry = ref_text[start:end].strip()
            # Remove leading marker for cleaner entry
            entry = re.sub(r'^\s*(?:\[\s*\d{1,3}\s*\]|\(\s*\d{1,3}\s*\)|（\s*\d{1,3}\s*）|\d{1,3}\s*[\.\．、)]\s+)', '', entry).strip()
            if len(entry) > 15:
                entries.append(entry)

        if entries:
            debug["extract_method"] = "numbered_markers"
            debug["extracted_entry_count"] = len(entries)
            return entries, debug

    # Fallback: blank line split
    blank_split = re.split(r"\n\s*\n", ref_text)
    entries = [r.strip() for r in blank_split if len(r.strip()) > 20]

    # Check if blank split missed entries (English author-year format)
    year_count = len(re.findall(r'\((?:19|20)\d{2}[a-z]?\)|\b(?:19|20)\d{2}[a-z]?\b', ref_text))
    if year_count >= 2:
        author_year_entries = split_unnumbered_author_year_references(ref_text)
        if len(author_year_entries) > len(entries):
            debug["parser_warnings"].append(
                f"blank_split={len(entries)} but {year_count} years detected ({len(author_year_entries)} author-year entries found)"
            )
            debug["extract_method"] = "unnumbered_author_year"
            debug["extracted_entry_count"] = len(author_year_entries)
            return author_year_entries, debug

    if entries:
        debug["extract_method"] = "blank_line_split"
    else:
        debug["extract_method"] = "failed"

    debug["extracted_entry_count"] = len(entries)
    return entries, debug


def split_unnumbered_author_year_references(section_text: str) -> List[str]:
    """Split unnumbered author-year (Harvard/APA) references"""
    if not section_text.strip():
        return []

    # Normalize
    text = re.sub(r'\n{3,}', '\n\n', section_text)

    # Author-year start pattern: Capital letter surname, followed by year
    author_year_pattern = re.compile(
        r'(?:^|\n)\s*'
        r'[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*(?:\s+[A-Z]\.?)?'
        r'(?:,\s+(?:[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*(?:\s+[A-Z]\.?)?))*'
        r'(?:\s+(?:and|&)\s+[A-Z][a-z]+(?:\s+[A-Z][a-z]+)*(?:\s+[A-Z]\.?)?)?'
        r'(?:\s+et\s+al\.?)?'
        r'.*?'
        r'(?:\((?:19|20)\d{2}[a-z]?\)|(?:19|20)\d{2}[a-z]?)',
        re.MULTILINE
    )

    # Find all reference starting positions
    starts = []
    for m in author_year_pattern.finditer(text):
        pos = m.start()
        # Check this isn't mid-continuation (preceded by lowercase line)
        line_start = text.rfind('\n', 0, pos) + 1
        preceding_text = text[line_start:pos].strip()
        if preceding_text and preceding_text[0].islower():
            continue
        starts.append(pos)

    if len(starts) < 2:
        return []

    # Extract entries
    entries = []
    for i, start_pos in enumerate(starts):
        if i + 1 < len(starts):
            end_pos = starts[i + 1]
        else:
            end_pos = len(text)
        entry = text[start_pos:end_pos].strip()
        # Clean up internal line breaks within entry (not between entries)
        entry = re.sub(r'\n(?!\n)', ' ', entry)
        entry = re.sub(r'\s{2,}', ' ', entry)
        if len(entry) > 20:
            entries.append(entry)

    return entries


def extract_doi(text: str) -> str:
    """从文本中提取 DOI"""
    match = DOI_PATTERN.search(text)
    if match:
        doi = match.group(1).rstrip(".")
        return doi
    return ""


def detect_doi_type(doi: str) -> str:
    """识别 DOI 类型：crossref / cnki / datacite / other"""
    if not doi:
        return "none"
    if CNKI_DOI_PATTERN.search(doi):
        return "cnki"
    if re.search(r"cnki", doi, re.IGNORECASE):
        return "cnki_like"
    if re.search(r"10\.\d{4,}/d\.", doi):
        return "datacite_like"
    return "crossref_like"


def fallback_author_extraction(raw_ref: str) -> List[str]:
    """Fallback: extract authors from English references when regex patterns fail"""
    text = raw_ref.strip()
    text = re.sub(r'^[\.\.,\s;；]+', '', text)

    # Pattern 1: "Lastname, Firstname." or "Lastname, Firstname; Lastname, Firstname."
    m = re.match(
        r'^([A-Z][A-Za-z\'-]+,\s*[A-Z][A-Za-z\'-]+(?:\s*[;，,]\s*[A-Z][A-Za-z\'-]+,\s*[A-Z][A-Za-z\'-]+)*)\.?\s',
        text
    )
    if m:
        author_str = m.group(1)
        authors = re.split(r'\s*[;，]\s*', author_str)
        return [a.strip() for a in authors if a.strip()]

    # Pattern 2: "Lastname Y and Lastname Z" or "Lastname Y, Lastname Z"
    m = re.match(
        r'^([A-Z][A-Za-z\'-]+(?:\s+[A-Z]\.?)(?:\s+(?:and|&)\s+[A-Z][A-Za-z\'-]+(?:\s+[A-Z]\.?))*(?:\s*,\s*[A-Z][A-Za-z\'-]+(?:\s+[A-Z]\.?))*)',
        text
    )
    if m:
        author_str = m.group(1)
        authors = re.split(r'\s+(?:and|&)\s+|\s*,\s*', author_str)
        authors = [a.strip() for a in authors if a.strip()]
        if len(authors) >= 1 and len(authors[0].split()) >= 2:
            return authors

    # Pattern 3: Chinese authors: "张三, 李四" or "张三，李四"
    m = re.match(r'^([一-龥]{2,4}[，,、\s][一-龥]{2,4}(?:[，,、\s][一-龥]{2,4})*)', text)
    if m:
        author_str = m.group(1)
        authors = re.split(r'[，,、\s]+', author_str)
        return [a.strip() for a in authors if a.strip() and len(a) >= 2]

    return []


def compute_chinese_confidence(parsed: Dict[str, Any],
                               api_results: List[Dict[str, Any]]) -> float:
    """中文文献置信度计算"""
    title = parsed.get("title", "")
    authors = parsed.get("authors", [])
    year = parsed.get("year")
    doi = parsed.get("doi", "")

    if doi and api_results:
        best = api_results[0]
        if best.get("matched_title") and title_similarity(title, best["matched_title"]) > 0.85:
            return 0.92
        return 0.75

    if api_results:
        best = api_results[0]
        ts = title_similarity(title, best.get("matched_title", ""))
        ao = author_overlap(authors, best.get("matched_authors", []))
        ym = 1.0 if (year and best.get("matched_year") and abs(year - best["matched_year"]) <= 1) else 0.5
        return 0.40 * ts + 0.20 * ao + 0.15 * ym + 0.15 * min(ts, 0.8) + 0.10 * (1.0 if doi else 0.0)

    # No API results - use format completeness
    score = 0.0
    if title and len(title) > 8:
        score += 0.30
    if authors and len(authors) > 0:
        score += 0.20
    if year and 1900 < year < 2030:
        score += 0.15
    if parsed.get("journal") or parsed.get("publisher"):
        score += 0.20
    if doi:
        score += 0.15
    return min(0.75, score)


def _parse_loose_chinese(ref_text: str, result: Dict[str, Any]) -> bool:
    """宽松解析 GB/T 7714 中文文献（年份/卷期可能缺失、OCR 标点噪声）。

    以 [J]/[M]/[D]/[C]/[N]/[EB/OL] 等文献类型标记为锚点，切分
    「作者. 标题[类型]. 期刊, 年份, 卷(期): 页码」。
    成功提取到合理标题时写入 result 并返回 True。
    """
    text = ref_text.strip()
    text = re.sub(r"^\s*\[\d{1,3}\]\s*", "", text)
    tm = re.search(r"\[(J|M|D|C|N|EB/OL|EB|OL|R|S|P)\]\.?", text, re.IGNORECASE)
    if not tm:
        # OCR 把 [J] 的字母识别丢，仅剩空括号 []
        tm = re.search(r"\[\s*\]\s*[.．。]?", text)
    if not tm:
        return False
    before = text[: tm.start()].strip()
    after = text[tm.end():].strip().lstrip(".．。").strip()
    # 仅处理中文文献；英文作者名带缩写点（Boer N. D.），交给 APA 等模式
    if not re.search(r"[\u4e00-\u9fff]", before):
        return False

    # before = "作者. 标题"，作者可能以逗号/顿号分隔多人
    dot = -1
    for i, ch in enumerate(before):
        if ch in ".．。":
            dot = i
            break
    authors: List[str] = []
    if dot >= 2:
        authors = [a.strip() for a in re.split(r"[,，;；、]", before[:dot]) if a.strip()]
        title = before[dot + 1:]
    else:
        # OCR 把作者后的句号识别成 ? / ?：「陈振明?西方...」「叶娟丽,马骏?公共...」
        qm = re.match(
            r"^([\u4e00-\u9fa5]{2,3}(?:[,，、][\u4e00-\u9fa5]{2,3}){0,6})[?？]\s*(?=[\u4e00-\u9fff])",
            before,
        )
        if qm:
            authors = [a.strip() for a in re.split(r"[,，、]", qm.group(1)) if a.strip()]
            title = before[qm.end():]
        else:
            # 作者后的点完全丢失：切分开头 2-3 字中文姓名（多人用逗号/顿号）
            m = re.match(r"^([\u4e00-\u9fa5]{2,3}(?:[,，、][\u4e00-\u9fa5]{2,3}){0,6})(?=[\u4e00-\u9fff])", before)
            if m:
                authors = [a.strip() for a in re.split(r"[,，、]", m.group(1)) if a.strip()]
                title = before[m.end():]
            else:
                title = before
    title = title.strip().strip(".．。").strip()
    title = re.sub(r"[?？\s]+$", "", title).strip()
    # 半条文献跨行时标题前可能残留破折号
    title = re.sub(r"^[\-—–\s]+", "", title).strip()

    # after = "期刊名, 年份, 卷(期): 页码"
    journal, year, volume, issue, pages = "", None, "", "", ""
    parts = re.split(r"[,，]", after)
    if parts:
        journal = parts[0].strip().rstrip(".．。")
    for seg in parts[1:]:
        seg = seg.strip()
        ym = re.search(r"\b((?:19|20)\d{2})\b", seg)
        if ym and year is None:
            year = int(ym.group(1))
        vim = re.search(r"(\d+)?\s*\(([^)]*)\)\s*:?\s*([\d\-+]*)", seg)
        if vim:
            if vim.group(1):
                volume = vim.group(1)
            issue = vim.group(2)
            pages = vim.group(3)
        else:
            pm = re.search(r"(\d+)\s*:\s*([\d\-+]+)", seg)
            if pm:
                volume, pages = pm.group(1), pm.group(2)

    # 标题需为合理中文/英文题名，且不含明显的期刊/卷期特征
    if len(title) < 4:
        return False
    if re.search(r"\d+\s*[，,]\s*\d+\s*\(\d+\)|:\s*[\d\-+]{2,}", title):
        return False
    result["title"] = title
    if authors:
        result["authors"] = authors
    if year:
        result["year"] = year
    if journal:
        result["journal"] = journal
    if volume:
        result["volume"] = volume
    if issue:
        result["issue"] = issue
    if pages:
        result["pages"] = pages
    return True


_EN_INITIALS = r"(?:[A-Z]\.|[A-Z]{2,}|[A-Z]\s+(?=[A-Z]\.)|[A-Z](?=[,;]))"
_EN_AUTHOR_BLOCK = re.compile(
    r"[A-Z][A-Za-z'\-]+"
    r"(?:\s*,\s*[A-Z][a-z]+(?:\s+[A-Z][a-z]+)?)?"
    r"\s+(?:%s\s*){1,3}" % _EN_INITIALS
)
_EN_SEP = re.compile(r"\s*(?:et\.?\s*al\.?|[,;&]?\s*(?:and)?\s*[?？]?\s*\d?)\s*")


def _split_english_author_title(before: str) -> tuple:
    """从英文 GB/T 条目「[J]」前的文本剥离作者，返回 (authors, title)。"""
    s = before.strip()
    pos, n = 0, 0
    while n < 8:
        m = _EN_AUTHOR_BLOCK.match(s, pos)
        if not m:
            break
        pos, n = m.end(), n + 1
        sm = _EN_SEP.match(s, pos)
        if sm and sm.end() > pos and _EN_AUTHOR_BLOCK.match(s, sm.end()):
            pos = sm.end()
            continue
        break
    authors = s[:pos].strip(" ,;?？&")
    title = s[pos:].strip().lstrip(".,?？ ").strip()
    title = re.sub(r"^(?:et\.?\s*al\.?|etal\.?)\s*[,.]?\s*", "", title, flags=re.I).strip()
    author_list = [a.strip() for a in re.split(r"\s*[,;&]\s*|\s+and\s+", authors) if a.strip()]
    return author_list, title


def _parse_english_gbt(ref_text: str, result: Dict[str, Any]) -> bool:
    """宽松解析英文 GB/T 文献（作者名缩写点导致严格模式失败时）。"""
    text = re.sub(r"^\s*\[\d{1,3}\]\s*", "", ref_text.strip())
    tm = re.search(r"\[(J|M|D|C|N)\]\.?", text, re.IGNORECASE)
    if not tm:
        return False
    before = text[: tm.start()].strip().rstrip(".．。?？")
    after = text[tm.end():].strip().lstrip(".．。").strip()
    authors, title = _split_english_author_title(before)
    if len(title) < 6:
        return False
    result["title"] = title
    if authors:
        result["authors"] = authors
    jm = re.match(r"([^,，]+)[,，]\s*(.*)$", after)
    if jm:
        result["journal"] = jm.group(1).strip()
        rest = jm.group(2)
        ym = re.search(r"\b((?:19|20)\d{2})\b", rest)
        if ym:
            result["year"] = int(ym.group(1))
        vim = re.search(r"(\d+)?\s*\(([^)]*)\)\s*:?\s*([\d\-+]*)", rest)
        if vim:
            if vim.group(1):
                result["volume"] = vim.group(1)
            result["issue"] = vim.group(2)
            result["pages"] = vim.group(3)
    return True


def parse_reference(ref_text: str) -> Dict[str, Any]:
    """Parse reference fields from a single reference string."""
    # Normalize: strip leading noise (. , ; excess spaces)
    normalized = ref_text.strip()
    normalized = re.sub(r'^[\.\.,\s;；]+', '', normalized)
    normalized = re.sub(r'\s{2,}', ' ', normalized)
    normalized = re.sub(r'\[\s*J\s*\]', '[J]', normalized, flags=re.IGNORECASE)
    normalized = re.sub(r'\[\s*M\s*\]', '[M]', normalized, flags=re.IGNORECASE)
    normalized = re.sub(r'\[\s*D\s*\]', '[D]', normalized, flags=re.IGNORECASE)
    normalized = re.sub(r'［\s*J\s*］', '[J]', normalized, flags=re.IGNORECASE)
    normalized = re.sub(r'［\s*M\s*］', '[M]', normalized, flags=re.IGNORECASE)
    normalized = re.sub(r',\s*(\d{2})\s*\(', r', \1(', normalized)  # fix "2020,35(" -> "2020, 35("

    result: Dict[str, Any] = {
        "raw": ref_text,
        "title": "",
        "authors": [],
        "year": None,
        "journal": "",
        "doi": extract_doi(normalized),
        "volume": "",
        "issue": "",
        "pages": "",
        "url": "",
    }

    clean_text = re.sub(r"^\[?\d+\]?\s*\.?\s*", "", normalized.strip())

    # Try GB/T 7714 first
    for pat in REF_PATTERNS:
        m = pat.search(ref_text.strip())
        if m:
            groups = m.groupdict()
            if groups.get("title"):
                result["title"] = groups["title"].strip().rstrip(".")
            if groups.get("authors"):
                authors_str = groups["authors"].strip()
                if ";" in authors_str:
                    result["authors"] = [a.strip() for a in authors_str.split(";") if a.strip()]
                elif "," in authors_str and any("一" <= c <= "鿿" for c in authors_str[:3]):
                    result["authors"] = [a.strip() for a in authors_str.split(",") if a.strip()]
                else:
                    result["authors"] = [authors_str]
            if groups.get("year"):
                try:
                    result["year"] = int(groups["year"])
                except (ValueError, TypeError):
                    pass
            if groups.get("journal"):
                result["journal"] = groups["journal"].strip()
            if groups.get("volume"):
                result["volume"] = groups.get("volume", "")
            if groups.get("issue"):
                result["issue"] = groups.get("issue", "")
            if groups.get("pages"):
                result["pages"] = groups.get("pages", "")
            if groups.get("doi") and not result["doi"]:
                result["doi"] = groups["doi"].strip()
            break

    # 宽松解析：OCR / 年份卷期缺失时，严格 GB/T 模式可能未命中或把期刊页码并入标题
    if re.search(r"\[(?:J|M|D|C|N)\]\.?", normalized, re.IGNORECASE):
        cur = result.get("title", "") or ""
        dirty = (
            not cur
            or re.search(r"\[(?:J|M|D|C|N)\]", cur, re.IGNORECASE)
            or re.search(r"[，,]{1,2}\s*\d*\s*\(\d+\)", cur)
            or re.search(r"\)\s*:\s*[\d\-+]+", cur)
            or re.search(r"^[A-Z]\.?\s", cur)  # 英文标题被切成作者缩写
        )
        if dirty:
            head = re.split(r"\[(?:J|M|D|C|N)\]", normalized, 1)[0]
            if re.search(r"[\u4e00-\u9fff]", head):
                _parse_loose_chinese(normalized, result)
            else:
                _parse_english_gbt(normalized, result)

    # Fallback: APA / generic "Author. Title." pattern
    if not result["title"]:
        # Match: Author(s). Title. [Rest...]
        m = re.match(
            r"(?P<authors>[^\.]{2,60})\."
            r"\s*(?P<title>.{5,200}?)(?:\.\s*(?P<rest>.+))?$",
            clean_text,
        )
        if m:
            groups = m.groupdict()
            if groups.get("title"):
                t = groups["title"].strip().rstrip(".")
                if not re.match(r"^\d{4}$", t):  # avoid year-only
                    result["title"] = t
            if groups.get("authors") and not result["authors"]:
                a = re.sub(r"^\[?\d+\]?\s*", "", groups["authors"].strip().rstrip("."))
                if a:
                    result["authors"] = [a]
            rest = groups.get("rest", "")
            if rest:
                # Year anywhere in rest
                ym = re.search(r"\b((?:19|20)\d{2})\b", rest)
                if ym:
                    try:
                        result["year"] = int(ym.group(1))
                    except ValueError:
                        pass
                # Publisher/Journal
                pub_m = re.search(
                    r"([^.,]+(?:Press|Routledge|Springer|Wiley|Elsevier|Sage|Taylor|Francis)[^.,]*)",
                    rest, re.IGNORECASE,
                )
                if pub_m:
                    result["journal"] = pub_m.group(1).strip()
                elif not result["journal"]:
                    first = rest.split(",")[0].strip()
                    if len(first) > 3 and not first.isdigit():
                        result["journal"] = first

    # Try quoted title
    if not result["title"]:
        qm = re.findall(r'["""]([^"""]{5,})["\"”]', ref_text)
        if qm:
            result["title"] = qm[0].strip()

    # Fallback: use longest segment as title
    if not result["title"]:
        parts = [
            p.strip() for p in clean_text.replace("\n", " ").split(".")
            if len(p.strip()) > 10 and not re.match(r"^\d+$", p.strip())
        ]
        if parts:
            result["title"] = parts[0][:200]

    # Fallback author extraction
    if not result["authors"]:
        result["authors"] = fallback_author_extraction(normalized)

    # Extract year from anywhere if missing
    if not result["year"]:
        ym = re.search(r"\b((?:19|20)\d{2})\b", ref_text)
        if ym:
            try:
                result["year"] = int(ym.group(1))
            except ValueError:
                pass

    # Extract URL
    um = re.search(r"https?://[^\s]+", ref_text)
    if um:
        result["url"] = um.group(0).rstrip(".")

    return result


# 常见英式 → 美式拼写归一（词级映射，避免误伤 four/course 等）
_UK_TO_US = {
    "behaviour": "behavior", "behavioural": "behavioral", "behaviouralist": "behavioralist",
    "behaviouralism": "behavioralism",
    "colour": "color", "coloured": "colored", "colouring": "coloring", "colours": "colors",
    "honour": "honor", "honourable": "honorable", "honours": "honors",
    "favour": "favor", "favourable": "favorable", "favourite": "favorite", "favours": "favors",
    "labour": "labor", "labourer": "laborer", "labours": "labors",
    "neighbour": "neighbor", "neighbourhood": "neighborhood", "neighbours": "neighbors",
    "endeavour": "endeavor", "vapour": "vapor", "tumour": "tumor", "rumour": "rumor",
    "harbour": "harbor", "humour": "humor", "odour": "odor", "savour": "savor",
    "splendour": "splendor", "valour": "valor", "parlour": "parlor",
    "organisation": "organization", "organisational": "organizational",
    "organise": "organize", "organised": "organized", "realise": "realize",
    "realised": "realized", "realising": "realizing", "analyse": "analyze",
    "analysed": "analyzed", "analysing": "analyzing", "modernise": "modernize",
    "recognise": "recognize", "recognised": "recognized", "normalise": "normalize",
    "standardise": "standardize", "specialise": "specialize", "emphasise": "emphasize",
    "summarise": "summarize", "utilise": "utilize", "maximise": "maximize",
    "minimise": "minimize", "optimise": "optimize", "prioritise": "prioritize",
    "visualise": "visualize", "conceptualise": "conceptualize",
    "centre": "center", "centres": "centers", "theatre": "theater", "metre": "meter",
    "litre": "liter", "fibre": "fiber", "calibre": "caliber",
    "catalogue": "catalog", "dialogue": "dialog", "analogue": "analog",
    "programme": "program", "programmes": "programs",
    "modelling": "modeling", "labelled": "labeled", "labelling": "labeling",
    "signalling": "signaling", "travelled": "traveled", "counselled": "counseled",
    "grey": "gray", "defence": "defense", "defences": "defenses", "offence": "offense",
    "offences": "offenses", "licence": "license", "pretence": "pretense",
    "judgement": "judgment", "ageing": "aging", "enquiry": "inquiry",
    "enrolment": "enrollment", "fulfil": "fulfill", "fulfilment": "fulfillment",
    "skilful": "skillful", "instalment": "installment", "distil": "distill",
}

# 标题相似度用的英文虚词（有序前缀判定时不计入实词数）
_TITLE_STOPWORDS = {
    "a", "an", "the", "of", "in", "on", "at", "to", "for", "and", "or", "with",
    "by", "from", "into", "onto", "via", "as", "is", "are", "was", "were", "be",
    "been", "being", "that", "this", "these", "those", "its", "their", "his",
    "her", "our", "your", "it", "we", "they", "based", "using", "toward", "towards",
}


def normalize_title_text(t: str) -> str:
    """标题归一化：小写、统一英美拼写、统一各种连字符/破折号、去 HTML 标签与标点，
    仅保留字母/数字/汉字。

    解决：Crossref 等返回的标题使用 Unicode 连字符（U+2010）、英美拼写差异
    （behavior/behaviour）、书评标题含 <i> 标签等导致的相似度被低估。
    """
    if not t:
        return ""
    t = t.lower()
    # 普通连字符、Unicode 各种连字符/破折号、全角减号、下划线 → 空格
    t = re.sub(r"[‐-―－\-_]", " ", t)
    # 去除 HTML 标签（如 <i>Street-Level Bureaucracy</i>）
    t = re.sub(r"<[^>]+>", " ", t)
    # 仅保留字母、数字、汉字，其余（含标点、变音符号组合、省略号）→ 空格
    t = re.sub(r"[^a-z0-9一-鿿]+", " ", t)
    t = re.sub(r"\s+", " ", t).strip()
    # 词级英美拼写归一
    words = [_UK_TO_US.get(w, w) for w in t.split()]
    return " ".join(words)


def title_similarity(t1: str, t2: str) -> float:
    """计算两个标题的相似度（0-1），综合字符序列、词集合，并识别搜索结果截断前缀。"""
    if not t1 or not t2:
        return 0.0
    n1, n2 = normalize_title_text(t1), normalize_title_text(t2)
    if not n1 or not n2:
        return 0.0
    seq = SequenceMatcher(None, n1, n2).ratio()
    w1, w2 = n1.split(), n2.split()
    s1, s2 = set(w1), set(w2)
    if s1 and s2:
        jac = len(s1 & s2) / len(s1 | s2)          # Jaccard 词重合
        contain = len(s1 & s2) / min(len(s1), len(s2))  # 短标题词被包含比例（抗缩写/全写）
        token = 0.5 * jac + 0.5 * contain
    else:
        token = 0.0
    best = max(seq, token)

    # 有序前缀匹配：搜索引擎/学术库返回的标题常被 "…" 截断，只保留主标题。
    # 若较短标题是较长标题的严格有序前缀（不是无序的主题相近），且实词足够多，
    # 说明命中的是同一篇的主标题，提升到可判真实的区间。
    if len(w1) <= len(w2):
        short, long_ = w1, w2
    else:
        short, long_ = w2, w1
    if long_[: len(short)] == short:
        prefix_ratio = len(short) / len(long_)
        content_n = sum(1 for w in short if w not in _TITLE_STOPWORDS and len(w) > 2)
        if content_n >= 6:
            best = max(best, 0.9)
        elif prefix_ratio >= 0.8:
            best = max(best, prefix_ratio)
    return best


def author_overlap(authors1: List[str], authors2: List[str]) -> float:
    """计算作者列表的重合度（0-1）。

    兼容两种姓名格式：参考文献常为“姓在前+名首字母”（如 “Bovens M.”），
    而开放数据库返回“名在前+姓”（如 “Mark Bovens”）。故对每个作者同时取
    首词与尾词作为姓氏候选，并过滤单字母首字母；中文姓名按连续汉字提取。
    """
    if not authors1 or not authors2:
        return 0.0

    def _surnames(authors: List[str]) -> set:
        out: set = set()
        for a in authors:
            a = (a or "").strip()
            if not a:
                continue
            for zh in re.findall(r"[一-鿿]{2,}", a):
                out.add(zh)
            words = re.findall(r"[A-Za-z]{2,}", a)
            if words:
                out.add(words[0].lower())
                out.add(words[-1].lower())
        return out

    s1, s2 = _surnames(authors1), _surnames(authors2)
    if not s1 or not s2:
        return 0.0
    return len(s1 & s2) / max(len(s1), len(s2))


def build_manual_check_links(title: str, is_zh: bool) -> List[Dict[str, str]]:
    """生成“一键人工核验”链接。

    中文期刊/学位论文的权威数据普遍在知网、万方、维普付费墙后，没有免费且高覆盖
    的自动核验 API；因此对开放渠道未能自动核验的文献，直接给出权威库/学术搜索的
    直达检索链接，用户点击即可在新标签页确认该文献是否真实存在。
    """
    from urllib.parse import quote_plus
    q = re.sub(r"\s*\[[JDMCRENSP]\]\s*$", "", (title or "").strip())
    q = q.strip(" ：:，,。.;；")
    if not q:
        return []
    if is_zh:
        return [
            {"name": "百度学术", "url": "https://xueshu.baidu.com/s?wd=" + quote_plus(q)},
            {"name": "知网", "url": "https://kns.cnki.net/kns8s/defaultresult/index?kw=" + quote_plus(q)},
            {"name": "万方", "url": "https://s.wanfangdata.com.cn/paper?q=" + quote_plus(q)},
            {"name": "谷歌学术", "url": "https://scholar.google.com/scholar?q=" + quote_plus(q) + "&hl=zh-CN"},
        ]
    return [
        {"name": "Google Scholar", "url": "https://scholar.google.com/scholar?q=" + quote_plus(q)},
        {"name": "Crossref", "url": "https://search.crossref.org/?q=" + quote_plus(q)},
        {"name": "Semantic Scholar", "url": "https://www.semanticscholar.org/search?q=" + quote_plus(q)},
    ]


class ReferenceAuthService:
    """参考文献真实性校验服务"""

    def __init__(self):
        pass

    def check_references(
        self, text: str, use_external_apis: bool = True
    ) -> Dict[str, Any]:
        """检查参考文献真实性"""
        raw_refs, reference_debug = extract_references_with_debug(text)
        if not raw_refs:
            return {
                "total_references": 0,
                "verified_count": 0,
                "suspicious_count": 0,
                "not_found_count": 0,
                "chinese_web_configured": bool(os.getenv("SERPER_API_KEY", "").strip()),
                "risk_level": "medium",
                "summary": "未检测到参考文献列表，请确认参考文献格式。",
                "items": [],
                "reference_debug": reference_debug,
                "disclaimer": (
                    "本系统已尝试通过 Crossref / OpenAlex / Semantic Scholar 检索，"
                    "但国际开放数据库对中文社科文献的收录不完整。建议结合 CNKI、万方、"
                    "维普、国家哲学社会科学文献中心或高校图书馆进行人工核验。"
                ),
            }

        items: List[Optional[Dict[str, Any]]] = [None] * len(raw_refs)

        def _process_one(idx: int, raw: str) -> Dict[str, Any]:
            parsed = parse_reference(raw)
            try:
                result = self._validate_reference(parsed, use_external_apis)
                if len(result) == 7:
                    status, confidence, matched_sources, mismatch_fields, risk_reason, suggestion, ref_provider_trace = result
                elif len(result) == 6:
                    status, confidence, matched_sources, mismatch_fields, risk_reason, suggestion = result
                    ref_provider_trace = []
                else:
                    raise ValueError(f"Unexpected result length: {len(result)}")
            except Exception as e:
                LOGGER.warning("Reference %d validation failed: %s", idx + 1, e)
                status = ReferenceStatus.PARSE_FAILED
                confidence = 0.0
                matched_sources = []
                mismatch_fields = []
                risk_reason = f"该条参考文献校验异常：{str(e)[:100]}"
                suggestion = "请人工核对该条参考文献。"
                ref_provider_trace = [{"provider": "error", "called": True, "status": "error", "error": str(e)[:100]}]

            # Add DOI lookup trace if missing
            doi = parsed.get("doi", "")
            if doi and use_external_apis and not any(t.get("provider") == "doi_lookup" for t in ref_provider_trace):
                dt = detect_doi_type(doi)
                ref_provider_trace.append({
                    "provider": "doi_lookup",
                    "called": dt not in ("cnki", "cnki_like"),
                    "query": doi,
                    "status": "matched" if matched_sources else "no_match",
                    "doi_type": dt,
                    "candidate_count": len(matched_sources),
                    "error": None if dt not in ("cnki", "cnki_like") else "CNKI-like DOI - skipped Crossref lookup",
                })

            # Compute format score and status label
            try:
                from backend.app.services.public_admin_academic_service import public_admin_academic_service as paas
                format_score = paas.compute_format_score(parsed)
                status_label = paas.format_reference_status(
                    status.value if isinstance(status, ReferenceStatus) else status
                )
            except Exception:
                format_score = 0.0
                status_label = str(status.value if isinstance(status, ReferenceStatus) else status)

            # Local match score from provider_trace
            local_match = 0.0
            chinese_match = 0.0
            for t in ref_provider_trace:
                if t.get("provider") == "local_public_admin_db" and t.get("top_candidates"):
                    local_match = t["top_candidates"][0].get("match_score", 0)
                if t.get("provider") == "chinese_social_science" and t.get("top_candidates"):
                    chinese_match = max(chinese_match, t["top_candidates"][0].get("match_score", 0))

            # Compute match_confidence from matched_sources
            match_conf = 0.0
            if matched_sources:
                match_conf = max(ms.get("score", 0) for ms in matched_sources)

            # Compute final_confidence: blend format_score and match_confidence
            final_conf = 0.35 * format_score + 0.55 * match_conf + 0.10 * (0.5 if matched_sources else 0)

            # Build confidence_explanation
            status_str = status.value if isinstance(status, ReferenceStatus) else str(status)
            if status_str == "verified":
                conf_expl = f"开放数据库高置信匹配（匹配度{match_conf:.0%}），文献真实可信。"
            elif status_str in ("likely_real", "likely_real_with_mismatch"):
                conf_expl = f"开放数据库/本地库发现相似文献（匹配度{match_conf:.0%}），但字段未完全一致，建议人工核对。"
            elif status_str == "insufficient_open_metadata":
                conf_expl = f"参考文献格式较完整（{format_score:.0%}），但国际开放数据库未获得高置信匹配（匹配度{match_conf:.0%}）。该结果不代表文献不存在。"
            else:
                conf_expl = f"格式完整度{format_score:.0%}，开放源匹配度{match_conf:.0%}。"

            is_zh_lang = any("一" <= c <= "鿿" for c in (parsed.get("title", "") + parsed.get("journal", "")))
            status_code = status.value if isinstance(status, ReferenceStatus) else str(status)

            # 组装可点击链接：
            # ① 判定为真实时，把命中库的“直达原文”置顶，每个数据源只取置信度最高的一条，
            #    避免把同主题但不同文献的弱相关候选（ts 0.6~0.7）也误标成“原文”；
            # ② 待人工核验/未命中时不显示“原文”，仅给学术搜索链接兜底；
            # 最终保证每一条文献都至少有一个可点击的检索/原文入口。
            verify_links: List[Dict[str, str]] = []
            seen_urls: set = set()
            if status_code in ("verified", "likely_real", "likely_real_with_mismatch") and matched_sources:
                def _ms_score(ms: Dict[str, Any]) -> float:
                    try:
                        return float(ms.get("score", 0) or 0)
                    except (TypeError, ValueError):
                        return 0.0

                ranked = sorted(matched_sources, key=_ms_score, reverse=True)
                providers_added: set = set()
                best_added = False
                for ms in ranked:
                    u = (ms.get("url") or "").strip()
                    if not u or u in seen_urls:
                        continue
                    pname = str(ms.get("provider") or "数据库").strip()
                    sc = _ms_score(ms)
                    # 置信度最高的一条直接作为原文；其余需不同数据源且标题高度一致（≥0.85）
                    if best_added and (pname in providers_added or sc < 0.85):
                        continue
                    verify_links.append({
                        "name": f"{pname}原文",
                        "label": f"{pname}原文",
                        "url": u,
                    })
                    seen_urls.add(u)
                    providers_added.add(pname)
                    best_added = True
                    if len(verify_links) >= 3:
                        break

            verify_links.extend(build_manual_check_links(parsed.get("title", ""), is_zh_lang))
            for ln in verify_links:
                ln.setdefault("label", ln.get("name", "核验"))

            return {
                "index": idx + 1,
                "raw_reference": raw,
                "parsed": {
                    "title": parsed["title"],
                    "authors": parsed["authors"],
                    "year": parsed["year"],
                    "journal": parsed["journal"],
                    "doi": parsed["doi"],
                    "volume": parsed["volume"],
                    "issue": parsed["issue"],
                    "pages": parsed["pages"],
                    "url": parsed["url"],
                },
                "status": status.value if isinstance(status, ReferenceStatus) else status,
                "status_label": status_label,
                "format_score": format_score,
                "local_match_score": round(local_match, 3),
                "chinese_source_match_score": round(chinese_match, 3),
                "confidence": round(confidence, 3),
                "match_confidence": round(match_conf, 3),
                "final_confidence": round(final_conf, 3),
                "confidence_explanation": conf_expl,
                "matched_sources": matched_sources,
                "mismatch_fields": mismatch_fields,
                "risk_reason": risk_reason,
                "suggestion": suggestion,
                "provider_trace": ref_provider_trace,
                "doi_type": detect_doi_type(doi) if doi else "none",
                "language": "zh" if is_zh_lang else "en",
                "manual_check_links": verify_links,
            }

        # 文献级并发核验：各条文献的联网核验相互独立，线程池并行可把总耗时由
        # “条数 × 单条耗时”降为约“ceil(条数/并发) × 单条耗时”。
        # 并发不宜过高：NCPSSD/NSTL/文津等免费接口对同 IP 并发敏感，过高会触发
        # 302/验证等限流，反而显著拖慢。3 路并发在速度与稳定性之间较平衡。
        from concurrent.futures import ThreadPoolExecutor, as_completed
        max_workers = min(3, max(1, len(raw_refs)))
        with ThreadPoolExecutor(max_workers=max_workers) as executor:
            future_map = {
                executor.submit(_process_one, i, raw): i for i, raw in enumerate(raw_refs)
            }
            for future in as_completed(future_map):
                i = future_map[future]
                items[i] = future.result()

        # 状态计数（item["status"] 为状态码字符串）
        verified = sum(1 for it in items if it["status"] in ("verified", "likely_real"))
        suspicious = sum(1 for it in items if it["status"] == "suspicious")
        not_found = sum(1 for it in items if it["status"] in ("not_found", "parse_failed"))

        # ---- Add local bibliography match (supplementary) ----
        local_verified = 0
        try:
            from backend.app.services.local_bibliography import match_reference as local_match
            for item in items:
                flat = {
                    "title": item["parsed"].get("title", ""),
                    "authors": "; ".join(item["parsed"].get("authors", [])) if isinstance(item["parsed"].get("authors"), list) else str(item["parsed"].get("authors", "")),
                    "year": item["parsed"].get("year"),
                    "journal": item["parsed"].get("journal", ""),
                    "doi": item["parsed"].get("doi", ""),
                }
                lm = local_match(flat)
                item["local_match_status"] = lm.get("local_match_status", "not_matched")
                item["local_match_score"] = lm.get("local_match_score", 0.0)
                item["local_match_reasons"] = lm.get("local_match_reasons", [])
                # Count local matches as verified too
                if lm.get("local_match_status") in ("verified_by_local_library", "likely_real_by_local_library"):
                    if item.get("status") not in (ReferenceStatus.VERIFIED.value, ReferenceStatus.LIKELY_REAL.value):
                        local_verified += 1
        except Exception as e:
            LOGGER.warning("Local bibliography matching failed: %s", e)
        verified += local_verified

        risk_level = self._compute_reference_risk_level(
            len(raw_refs), verified, suspicious, not_found
        )
        summary = self._build_reference_summary(
            len(raw_refs), verified, suspicious, not_found
        )

        return {
            "total_references": len(raw_refs),
            "verified_count": verified,
            "suspicious_count": suspicious,
            "not_found_count": not_found,
            "chinese_web_configured": bool(os.getenv("SERPER_API_KEY", "").strip()),
            "risk_level": risk_level,
            "summary": summary,
            "items": items,
            "reference_debug": reference_debug,
            "disclaimer": (
                "开放数据库未收录不等于文献不存在，"
                "中文文献需结合 CNKI、万方、维普或图书馆资源人工复核。"
            ),
        }

    def _validate_reference(
        self, parsed: Dict[str, Any], use_external_apis: bool
    ) -> tuple:
        """校验单条参考文献"""
        doi = parsed["doi"]
        title = parsed["title"]
        authors = parsed.get("authors", [])
        year = parsed.get("year")
        matched_sources: List[Dict[str, Any]] = []
        mismatch_fields: List[str] = []

        # Detect DOI type to handle CNKI-like differently
        doi_type = detect_doi_type(doi) if doi else "none"

        # Skip international API for Chinese references (rarely matched, wastes time)
        is_zh = any('一' <= c <= '鿿' for c in (parsed.get("title", "") + parsed.get("journal", "")))

        # DOI priority check - skip CNKI-like DOIs and Chinese refs for Crossref/OpenAlex
        if doi and use_external_apis and doi_type not in ("cnki", "cnki_like") and not is_zh:
            try:
                api_results = external_academic_client.search_doi(doi)
                if api_results:
                    best = api_results[0]
                    matched_sources.append({
                        "provider": best["provider"],
                        "matched_title": best["title"],
                        "matched_doi": best["doi"],
                        "matched_authors": best["authors"],
                        "matched_year": best["year"],
                        "url": best["url"],
                        "score": 0.95,
                        "raw": {},
                    })
                    if title and best["title"]:
                        ts = title_similarity(title, best["title"])
                        if ts < 0.6:
                            mismatch_fields.append("title")
                    if best["authors"] and authors:
                        ao = author_overlap(authors, best["authors"])
                        if ao < 0.3:
                            mismatch_fields.append("authors")
                    if year and best["year"] and abs(year - best["year"]) > 2:
                        mismatch_fields.append("year")
                    if mismatch_fields:
                        return (
                            ReferenceStatus.LIKELY_REAL_WITH_MISMATCH, 0.78,
                            matched_sources, mismatch_fields,
                            f"DOI可查但以下字段不一致：{'、'.join(mismatch_fields)}。",
                            "请核对原文 PDF 或数据库导出的标准引用格式。",
                            [],
                        )
                    return (
                        ReferenceStatus.VERIFIED, 0.95,
                        matched_sources, [],
                        "DOI 验证通过。", "该参考文献真实可信。",
                        [],
                    )
                else:
                    if bool(re.match(r"^10\.\d{4,}/", doi)):
                        return (
                            ReferenceStatus.SUSPICIOUS, 0.3, [], [],
                            "DOI 格式正确但多个开放数据库均未检索到，存在疑似伪造风险。",
                            "建议核对 DOI 是否输入正确，或通过出版商官网直接查询。",
                            [],
                        )
            except Exception as e:
                LOGGER.warning("DOI API validation error: %s", e)

        # Title/author search - skip international API for Chinese refs
        provider_trace: List[Dict[str, Any]] = []
        if use_external_apis and title and not is_zh:
            try:
                author_str = authors[0] if authors else ""
                api_results = external_academic_client.search_reference(
                    title=title, authors=author_str, year=year
                )
                # 对每个候选计算「归一化标题相似度」为主，作者姓氏/年份为辅的交叉信号
                scored = []
                for r in api_results:
                    cand_title = r.get("title", "") or ""
                    if not cand_title:
                        continue
                    ts = title_similarity(title, cand_title)
                    ao = author_overlap(authors, r.get("authors", []) or [])
                    try:
                        year_ok = bool(year and r.get("year") and abs(int(r["year"]) - int(year)) <= 2)
                    except (TypeError, ValueError):
                        year_ok = False
                    score = round(min(1.0, 0.75 * ts + 0.20 * ao + (0.05 if year_ok else 0)), 3)
                    provider_trace.append({
                        "provider": r["provider"],
                        "called": True,
                        "query": title[:80],
                        "status": "matched" if ts >= 0.75 else "no_match",
                        "candidate_count": 1,
                        "title_similarity": round(ts, 3),
                        "author_overlap": round(ao, 3),
                        "score": score,
                        "matched_title": cand_title[:100],
                        "url": r.get("url", ""),
                        "error": None,
                    })
                    scored.append((ts, ao, year_ok, score, r))

                if scored:
                    # 以标题相似度最高者为最佳候选
                    scored.sort(key=lambda x: x[0], reverse=True)
                    best_ts, best_ao, best_year_ok, best_score, best_result = scored[0]
                    # 保留标题较一致的候选用于溯源（含直达链接）
                    for ts, ao, yok, sc, r in scored:
                        if ts >= 0.6:
                            matched_sources.append({
                                "provider": r["provider"],
                                "matched_title": r.get("title", ""),
                                "matched_doi": r.get("doi", ""),
                                "matched_authors": r.get("authors", []),
                                "matched_year": r.get("year"),
                                "url": r.get("url", ""),
                                "score": round(ts, 3),
                                "raw": {},
                            })
                    # 判定真实性：①标题高度一致（≥0.85）；或②标题较一致且作者/年份可佐证。
                    # 以标题为主，避免同主题不同论文（ts 通常<0.75）造成假阳性。
                    title_hit = best_ts >= 0.85
                    corroborated = best_ts >= 0.75 and (best_ao >= 0.5 or best_year_ok)
                    if title_hit or corroborated:
                        try:
                            cy = best_result.get("year")
                            if year and cy and abs(int(cy) - int(year)) > 2:
                                mismatch_fields.append("year")
                        except (TypeError, ValueError):
                            pass
                        pname = best_result.get("provider", "开放数据库")
                        if mismatch_fields:
                            return (
                                ReferenceStatus.LIKELY_REAL_WITH_MISMATCH,
                                round(max(best_ts, best_score), 3),
                                matched_sources, mismatch_fields,
                                f"在{pname}检索到同一文献（标题相似度约{best_ts:.0%}），但年份等字段与"
                                "引用版本不一致（可能是再版/重印）。",
                                "请点开直达链接核对版本、年份与卷期页码。",
                                provider_trace,
                            )
                        return (
                            ReferenceStatus.LIKELY_REAL,
                            round(max(best_ts, best_score), 3),
                            matched_sources, [],
                            f"在{pname}检索到标题高度一致的文献（标题相似度约{best_ts:.0%}），"
                            "并附有可直达的原文链接，该文献真实存在。",
                            "可点击直达链接核对作者、年份、卷期页码；若为专著或再版，"
                            "年份可能与引用版本略有差异。",
                            provider_trace,
                        )

                # 官方免费库（Crossref/OpenAlex/S2）均未高置信命中 →
                # 网络搜索兜底：优先 Serper Google Scholar（专搜，按次付费）；
                # 未配置 key / 欠费 / 无结果时改用免费的 Tavily（1000 次/月）。
                # 两者都不可用或无结果时，自动降级为人工核验搜索链接。
                try:
                    web_results = external_academic_client.search_serper_scholar(
                        title=title, authors=author_str, year=year
                    )
                    if not web_results:
                        web_results = external_academic_client.search_tavily(
                            title=title, authors=author_str, year=year
                        )
                    web_scored = []
                    for r in web_results:
                        cand_title = r.get("title", "") or ""
                        if not cand_title:
                            continue
                        ts = title_similarity(title, cand_title)
                        ao = author_overlap(authors, r.get("authors", []) or [])
                        try:
                            year_ok = bool(year and r.get("year")
                                          and abs(int(r["year"]) - int(year)) <= 2)
                        except (TypeError, ValueError):
                            year_ok = False
                        score = round(min(1.0, 0.75 * ts + 0.20 * ao
                                          + (0.05 if year_ok else 0)), 3)
                        provider_trace.append({
                            "provider": r.get("provider", "WebSearch"),
                            "called": True,
                            "query": title[:80],
                            "status": "matched" if ts >= 0.75 else "no_match",
                            "candidate_count": 1,
                            "title_similarity": round(ts, 3),
                            "author_overlap": round(ao, 3),
                            "score": score,
                            "matched_title": cand_title[:100],
                            "url": r.get("url", ""),
                            "error": None,
                        })
                        web_scored.append((ts, ao, year_ok, score, r))

                    if web_scored:
                        web_scored.sort(key=lambda x: x[0], reverse=True)
                        best_ts, best_ao, best_year_ok, best_score, best_result = web_scored[0]
                        for ts, ao, yok, sc, r in web_scored:
                            if ts >= 0.6:
                                matched_sources.append({
                                    "provider": r.get("provider", "WebSearch"),
                                    "matched_title": r.get("title", ""),
                                    "matched_doi": "",
                                    "matched_authors": r.get("authors", []),
                                    "matched_year": r.get("year"),
                                    "url": r.get("url", ""),
                                    "score": round(ts, 3),
                                    "raw": {},
                                })
                        # 与官方库保持同一判定阈值，避免同主题不同论文造成假阳性。
                        # Tavily 无结构化作者，命中以标题高度一致（≥0.85）为准。
                        if best_ts >= 0.85 or (best_ts >= 0.75
                                               and (best_ao >= 0.5 or best_year_ok)):
                            try:
                                cy = best_result.get("year")
                                if year and cy and abs(int(cy) - int(year)) > 2:
                                    mismatch_fields.append("year")
                            except (TypeError, ValueError):
                                pass
                            prov_cn = ("Google Scholar"
                                       if best_result.get("provider") == "GoogleScholar"
                                       else "网络学术检索")
                            return (
                                ReferenceStatus.LIKELY_REAL,
                                round(max(best_ts, best_score), 3),
                                matched_sources, [],
                                f"在{prov_cn}检索到标题高度一致的文献（标题相似度约{best_ts:.0%}），"
                                "并附有可直达的原文链接，该文献真实存在。",
                                "该条由网络检索确认；可点击直达链接核对作者、年份、卷期页码。",
                                provider_trace,
                            )
                except Exception as e:
                    LOGGER.warning("Web search fallback error: %s", e)
                    provider_trace.append({
                        "provider": "WebSearch",
                        "called": True,
                        "query": title[:80],
                        "status": "error",
                        "candidate_count": 0,
                        "error": str(e)[:100],
                    })
            except Exception as e:
                LOGGER.warning("Reference search error: %s", e)
                provider_trace.append({
                    "provider": "search_reference",
                    "called": True,
                    "query": title[:80],
                    "status": "error",
                    "candidate_count": 0,
                    "error": str(e)[:100],
                })

        # 6. 本地公共管理题录库 + 中文权威库联网核验
        #    （国家哲社文献中心 / 知网 / 万方 / 维普，站内检索需配置 SERPER_API_KEY）
        local_results: List[Dict[str, Any]] = []
        chinese_results: List[Dict[str, Any]] = []
        zh_web_providers = {"ncpssd", "ncpssd_cn", "ncpssd_direct", "nstl_direct", "wenjin_direct", "tavily_web", "baidu_scholar", "cnki", "wanfang", "cqvip"}
        # 中文库（本地题录 + NCPSSD/NSTL/文津）只对中文文献调用：英文文献已由
        # Crossref/OpenAlex 等核验，再调中文库命中率低且会显著拖慢整体检测。
        if title and is_zh:
            try:
                from backend.app.services.public_admin_academic_service import public_admin_academic_service as paas
                author_str = authors[0] if authors else ""
                local_results = paas.search_local(
                    title=title, author=author_str, year=year,
                    journal=parsed.get("journal", ""), top_k=5,
                )

                # 中文核验按「快源优先、慢源兜底」编排，避免每条未命中文献都被慢的文津拖住：
                #  ① NCPSSD 社科官方库（快）
                #  ② Tavily 免费全网搜索（1–2 秒，覆盖 NCPSSD 未收录的期刊/学位论文）
                #  ③ 前两者均未高置信命中时，才跑 NSTL / 文津（慢，科技/图书兜底；文津有总预算）
                def _zh_high(providers: set, thr: float = 0.85) -> bool:
                    return any(
                        (cr.get("provider") in providers)
                        and (cr.get("title_similarity", 0) or 0) >= thr
                        for cr in chinese_results
                    )

                if title:
                    # ① NCPSSD 国家哲社
                    try:
                        chinese_results.extend(paas.search_ncpssd_direct(title))
                    except Exception as e:
                        LOGGER.warning("NCPSSD path error: %s", e)

                    # ② Tavily 快通道（NCPSSD 未高置信命中时）
                    if not _zh_high({"ncpssd_direct"}):
                        try:
                            for r in external_academic_client.search_tavily(
                                    title=title, authors=author_str, year=year):
                                ct = r.get("title", "") or ""
                                if not ct:
                                    continue
                                ts = title_similarity(title, ct)
                                if ts < 0.6:
                                    continue
                                chinese_results.append({
                                    "provider": "tavily_web",
                                    "provider_name": "网络学术检索",
                                    "found": True,
                                    "match_score": round(ts, 3),
                                    "title": ct,
                                    "source_url": r.get("url", ""),
                                    "snippet": (r.get("raw") or {}).get("snippet", ""),
                                    "title_similarity": round(ts, 3),
                                    "authors": r.get("authors", []),
                                    "year": r.get("year"),
                                })
                        except Exception as e:
                            LOGGER.warning("Tavily zh fast-path error: %s", e)

                    # ③ 慢通道：NCPSSD 与 Tavily 均未高置信命中时才跑
                    if not _zh_high({"ncpssd_direct", "tavily_web"}):
                        try:
                            chinese_results.extend(paas.search_nstl_direct(title))
                        except Exception as e:
                            LOGGER.warning("NSTL path error: %s", e)
                    if not _zh_high({"ncpssd_direct", "tavily_web", "nstl_direct"}):
                        try:
                            chinese_results.extend(paas.search_wenjin_direct(title))
                        except Exception as e:
                            LOGGER.warning("Wenjin path error: %s", e)
                    if not _zh_high({"ncpssd_direct", "tavily_web", "nstl_direct", "wenjin_direct"}):
                        try:
                            chinese_results.extend(paas._serper_site_search(title, author_str))
                        except Exception as e:
                            LOGGER.warning("Serper site path error: %s", e)

                # 6a. 本地题录库高相似命中
                for lr in local_results:
                    if (lr.get("_match_score", 0) or 0) >= 0.6:
                        matched_sources.append({
                            "provider": "本地公共管理中文文献库",
                            "matched_title": lr.get("title", ""),
                            "matched_doi": lr.get("doi", ""),
                            "matched_authors": [lr.get("first_author")] if lr.get("first_author") else [],
                            "matched_year": lr.get("year"),
                            "url": lr.get("source_url", ""),
                            "score": lr.get("_match_score", 0),
                            "raw": {"match_reason": "本地题录库命中"},
                        })

                # 6b. 中文权威库站内联网检索结果
                #     文津等会聚合多个数据库、同一篇文献可能以不同 doc_id 出现，且结果里
                #     常混入同主题的其他论文；故按数据源只保留「标题相似度最高」的一条。
                web_hits = [cr for cr in chinese_results if cr.get("provider") in zh_web_providers]
                best_by_provider: Dict[str, Dict[str, Any]] = {}
                for cr in web_hits:
                    if not cr.get("found"):
                        continue
                    ts = cr.get("title_similarity", 0) or 0
                    if ts < 0.6:
                        continue
                    p = cr.get("provider")
                    if (p not in best_by_provider
                            or ts > (best_by_provider[p].get("title_similarity", 0) or 0)):
                        best_by_provider[p] = cr
                for cr in best_by_provider.values():
                    ms = cr.get("match_score", 0) or 0
                    matched_sources.append({
                        "provider": cr.get("provider_name") or cr.get("provider", "中文权威库"),
                        "matched_title": cr.get("title", ""),
                        "matched_doi": "",
                        "matched_authors": [author_str] if author_str else [],
                        "matched_year": None,
                        "url": cr.get("source_url", ""),
                        "score": ms,
                        "raw": {
                            "snippet": cr.get("snippet", ""),
                            "title_similarity": cr.get("title_similarity"),
                            "provider_id": cr.get("provider"),
                        },
                    })

                # 6c. 高置信：中文库检索到标题高度一致（相似度≥85%）→ 较可能真实。
                #     直接用标题相似度而非复合分，避免同主题不同论文（相似度0.6~0.8）被误判。
                if best_by_provider:
                    best_web = max(best_by_provider.values(),
                                   key=lambda x: x.get("title_similarity", 0) or 0)
                    ts = best_web.get("title_similarity", 0) or 0
                    if ts >= 0.85:
                        pname = best_web.get("provider_name") or best_web.get("provider")
                        bw = best_web.get("match_score", 0) or 0
                        web_trace = [{
                            "provider": "chinese_social_science",
                            "called": True,
                            "status": "matched",
                            "query": title[:80],
                            "matched_title": best_web.get("title", "")[:120],
                            "source": best_web.get("provider"),
                            "source_name": pname,
                            "score": bw,
                            "title_similarity": ts,
                            "url": best_web.get("source_url", ""),
                        }]
                        return (
                            ReferenceStatus.LIKELY_REAL,
                            round(max(bw, ts), 2),
                            matched_sources,
                            [],
                            f"在{pname}检索到标题高度一致的文献（标题相似度约{ts:.0%}），"
                            f"该文献真实存在的可能性高。",
                            "中文文献以知网、万方、维普、国家哲学社会科学文献中心等权威中文数据库的"
                            "收录为准；如需完全确认，可点开来源链接核对作者、卷、期、页码。",
                            web_trace,
                        )

                # （Tavily 已在上方快通道②中调用，命中即随 6b/6c 统一判定，无需再兜底。）
            except Exception as e:
                LOGGER.warning("Local public admin search failed: %s", e)

        # Build detailed provider_trace
        try:
            from backend.app.services.public_admin_academic_service import public_admin_academic_service as paas
            provider_trace = paas.build_detailed_provider_trace(
                parsed, local_results, matched_sources, chinese_results
            )
        except Exception:
            pass  # provider_trace already defined, keep it

        # Rule-based fallback with Chinese confidence scoring
        status, risk_reason, suggestion = self._rule_based_check(parsed)
        confidence = compute_chinese_confidence(parsed, matched_sources)

        return (status, confidence, matched_sources, mismatch_fields, risk_reason, suggestion, provider_trace)

    def _rule_based_check(self, parsed: Dict[str, Any]) -> tuple:
        """基于规则的参考文献检查 — 增强中文文献支持"""
        title = parsed.get("title", "")
        authors = parsed.get("authors", [])
        year = parsed.get("year")
        doi = parsed.get("doi", "")
        journal = parsed.get("journal", "")
        publisher = parsed.get("publisher", "")
        is_chinese = any("一" <= c <= "鿿" for c in (title + journal + publisher))

        # DOI format check - distinguish CNKI-like DOI
        if doi:
            doi_type = detect_doi_type(doi)
            if doi_type in ("cnki", "cnki_like"):
                if title and authors and year:
                    return (
                        ReferenceStatus.INSUFFICIENT_OPEN_METADATA,
                        "检测到CNKI/中文学位论文类DOI。该DOI可能未被Crossref等国际数据库收录，"
                        "不能据此判定为伪造。建议通过CNKI、万方、维普或高校图书馆学位论文库进行人工核验。",
                        f"建议：1) 在CNKI博硕论文库中搜索题名「{title}」；"
                        f"2) 或直接访问 https://doi.org/{doi} 确认是否可解析。",
                    )
                return (
                    ReferenceStatus.INSUFFICIENT_OPEN_METADATA,
                    "检测到CNKI类DOI但参考文献字段不完整，无法完成自动化核验。",
                    "建议通过CNKI学位论文库搜索或访问DOI链接进行人工确认。",
                )
            if not re.match(r"^10\.\d{4,}/", doi):
                return (
                    ReferenceStatus.SUSPICIOUS,
                    "DOI 格式不正确，疑似伪造。",
                    "请检查 DOI 格式，标准格式为 10.xxxx/xxxx。",
                )

        # Year rationality
        if year:
            from datetime import datetime
            current_year = datetime.now().year
            if year > current_year + 1:
                return (
                    ReferenceStatus.SUSPICIOUS,
                    f"出版年份 {year} 晚于当前年份，明显不合理。",
                    "请检查引用年份是否正确。",
                )
            if year < 1900:
                return (
                    ReferenceStatus.SUSPICIOUS,
                    f"出版年份 {year} 异常。",
                    "请检查引用年份是否正确。",
                )

        # Title quality
        if title:
            if len(title) < 3:
                return (
                    ReferenceStatus.SUSPICIOUS,
                    "文献标题过短，信息不完整。",
                    "请补充完整的文献标题。",
                )
            has_cn = any("一" <= c <= "鿿" for c in title)
            has_en = bool(re.search(r"[a-zA-Z]{3,}", title))
            if has_cn and has_en and len(title) < 20:
                return (
                    ReferenceStatus.LIKELY_REAL_WITH_MISMATCH,
                    "标题存在中英文混杂，可能格式不规范。",
                    "请确认文献标题的原始语言。",
                )

        # Missing key fields
        missing = []
        if not title:
            missing.append("标题")
        if not authors:
            missing.append("作者")
        if not year and not doi:
            missing.append("年份")
        if missing:
            return (
                ReferenceStatus.PARSE_FAILED,
                f"参考文献解析不完整，缺少：{'、'.join(missing)}。",
                "请补充完整的参考文献信息（作者、题名、年份、期刊/出版社、卷期页码）。",
            )

        # Chinese-specific handling
        if is_chinese:
            venue = journal or publisher
            if venue and title and authors:
                return (
                    ReferenceStatus.INSUFFICIENT_OPEN_METADATA,
                    "已检索开放学术元数据源（Crossref/OpenAlex/SemanticScholar），"
                    "但该中文文献未获得高置信匹配。中文社科文献可能未被国际开放数据库完整收录。",
                    f"建议通过以下渠道人工核验：1) CNKI中国知网搜索题名「{title}」；"
                    f"2) 万方数据知识服务平台；3) 维普中文期刊服务平台；"
                    f"4) 国家哲学社会科学文献中心(ncpssd.org)；5) 高校图书馆数据库。",
                )

        return (
            ReferenceStatus.INSUFFICIENT_OPEN_METADATA,
            "已尝试开放学术元数据源（Crossref/OpenAlex/SemanticScholar）检索，"
            "但该中文文献未获得高置信匹配。中文社科文献可能未被国际开放数据库完整收录。"
            "建议通过以下渠道人工核验：1) 国家哲学社会科学文献中心(ncpssd.org)；"
            "2) 万方数据知识服务平台；3) 维普中文期刊服务平台；4) 知网CNKI；5) 高校图书馆数据库。",
            "建议补充文献的 DOI、ISBN 或官方 URL 以便系统自动核验。",
        )


    def _compute_reference_risk_level(
        self, total: int, verified: int, suspicious: int, not_found: int
    ) -> str:
        if total == 0:
            return "medium"
        sup_ratio = suspicious / total
        nf_ratio = not_found / total
        if sup_ratio > 0.3 or nf_ratio > 0.5:
            return "critical"
        elif sup_ratio > 0.15 or nf_ratio > 0.3:
            return "high"
        elif sup_ratio > 0.05 or nf_ratio > 0.15:
            return "medium"
        return "low"

    def _build_reference_summary(
        self, total: int, verified: int, suspicious: int, not_found: int
    ) -> str:
        parts = [f"共检测到 {total} 条参考文献。"]
        if verified > 0:
            parts.append(f"已核验 {verified} 条。")
        if suspicious > 0:
            parts.append(f"疑似伪造或 AI 生成 {suspicious} 条。")
        if not_found > 0:
            parts.append(f"开放数据库未检索到 {not_found} 条。")
        if suspicious > 0:
            parts.append("存在伪造参考文献风险，请重点核查。")
        elif not_found > total * 0.3:
            parts.append("较多文献无法在开放数据库中检索到，建议结合 CNKI 等中文数据库人工复核。")
        else:
            parts.append("参考文献整体可核验性较好。")
        return "".join(parts)


def use_external_apis_fallback() -> bool:
    return True


reference_auth_service = ReferenceAuthService()
