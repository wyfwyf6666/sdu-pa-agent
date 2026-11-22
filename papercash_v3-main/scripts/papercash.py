#!/usr/bin/env python3
"""PaperCash v3 - 论文全流程辅助引擎 CLI"""

import argparse
import importlib
import json
import sys
import os
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

if sys.platform == "win32":
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "lib"))

from schema import Paper, SearchResult
from query import extract_keywords, build_search_queries, is_chinese
from score import score_papers
from dedupe import dedupe_papers
from render import render_search, render_check_results
from env import diagnose
from ui import header, info, error, success, warning, diagnose_table, progress


def _search_all_sources(query: str, limit: int = 20,
                        sources: list[str] | None = None) -> SearchResult:
    """并行搜索所有可用数据源"""
    start = time.time()
    queries = build_search_queries(query)
    all_papers: list[Paper] = []
    sources_used: list[str] = []

    default_sources = ["semantic_scholar", "arxiv", "crossref", "baidu_xueshu"]

    from env import diagnose as env_diagnose
    status = env_diagnose()
    for extra in ["google_scholar", "pubmed", "cnki", "wanfang"]:
        if status.get(extra) is True:
            default_sources.append(extra)

    available = sources or default_sources

    _SOURCE_MAP = {
        "semantic_scholar": ("sources.semantic_scholar", "semantic_scholar", "Semantic Scholar"),
        "arxiv": ("sources.arxiv", "arxiv", "arXiv"),
        "crossref": ("sources.crossref", "crossref", "CrossRef"),
        "baidu_xueshu": ("sources.baidu_xueshu", "baidu_xueshu", "百度学术"),
        "google_scholar": ("sources.google_scholar", "original", "Google Scholar"),
        "pubmed": ("sources.pubmed", "semantic_scholar", "PubMed"),
        "cnki": ("sources.cnki", "baidu_xueshu", "知网"),
        "wanfang": ("sources.wanfang", "baidu_xueshu", "万方"),
    }

    def _search_one_source(src: str):
        module_path, query_key, display_name = _SOURCE_MAP[src]
        try:
            mod = importlib.import_module(module_path)
            search_query = queries.get(query_key, queries.get("original", query))
            papers = mod.search(search_query, limit=limit)
            return display_name, papers, None
        except Exception as e:
            return display_name, [], e

    to_run = [s for s in available if s in _SOURCE_MAP]
    with ThreadPoolExecutor(max_workers=4) as ex:
        futures = {ex.submit(_search_one_source, src): src for src in to_run}
        for fut in as_completed(futures):
            display_name, papers, err = fut.result()
            if err is not None:
                warning(f"{display_name} 搜索失败: {err}")
                continue
            if papers:
                all_papers.extend(papers)
                sources_used.append(display_name)

    scored = score_papers(all_papers, query)
    deduped = dedupe_papers(scored)
    elapsed = int((time.time() - start) * 1000)

    return SearchResult(
        query=query,
        papers=deduped[:limit],
        total_found=len(deduped),
        sources_used=sources_used,
        search_time_ms=elapsed,
    )


def cmd_search(args):
    """论文检索"""
    header("PaperCash 论文检索")
    info(f"查询: {args.query}")
    info(f"限制: {args.limit} 篇\n")

    sources = args.sources.split(",") if args.sources else None
    result = _search_all_sources(args.query, limit=args.limit, sources=sources)
    output = render_search(result, mode=args.emit)

    if args.emit == "json":
        print(output)
    else:
        print(output)

    if args.save_dir:
        _save_result(output, args.save_dir, args.query, args.emit)

    if args.export_docx is not None:
        from features.docx_export import export_search_to_docx
        out = args.export_docx or _default_docx_path(args.query, "search")
        msg = export_search_to_docx(result, out)
        if msg.startswith("[错误]"):
            error(msg)
        else:
            success(msg)


def cmd_review(args):
    """文献综述生成"""
    header("PaperCash 文献综述生成")
    info(f"主题: {args.topic}")

    result = _search_all_sources(args.topic, limit=30)

    if not result.papers:
        error("未找到相关论文，请尝试调整搜索词。")
        return

    review = _generate_review(result, args.format)
    print(review)

    if args.save_dir:
        _save_result(review, args.save_dir, args.topic, "md")

    if args.export_docx is not None:
        from features.docx_export import export_review_to_docx
        out = args.export_docx or _default_docx_path(args.topic, "review")
        msg = export_review_to_docx(review, out, title=args.topic)
        if msg.startswith("[错误]"):
            error(msg)
        else:
            success(msg)


def _generate_review(result: SearchResult, cite_format: str = "gb7714") -> str:
    """生成结构化文献综述"""
    papers = result.papers
    if not papers:
        return "未找到相关文献。"

    lines = [f"# 文献综述：{result.query}\n"]

    lines.append("## 研究背景与现状\n")
    lines.append("（基于检索到的文献综合分析）\n")

    lines.append("## 核心文献\n")
    for i, p in enumerate(papers[:10], 1):
        authors_str = ", ".join(p.authors[:3]) if p.authors else "未知"
        cite = f"[{authors_str}, {p.year}]" if p.year else f"[{authors_str}]"
        lines.append(f"{i}. **{p.title}** {cite}")
        if p.venue:
            lines.append(f"   - 期刊/会议: {p.venue}")
        lines.append("")

    lines.append("## 研究方法分类\n")
    lines.append("（基于检索结果的方法论分类分析）\n")

    lines.append("## 研究空白与不足\n")
    lines.append("### 共识区\n（该领域公认的观点）\n")
    lines.append("### 分歧区\n（学者们的不同立场）\n")
    lines.append("### 局限区\n（现有研究的不足）\n")
    lines.append("### 空白区\n（尚未被充分研究的问题）\n")
    lines.append("### 本文切入点\n（如何填补这个空白）\n")

    return "\n".join(lines)


def cmd_outline(args):
    """生成论文大纲"""
    header("PaperCash 论文大纲生成")
    info(f"题目: {args.title}\n")

    result = _search_all_sources(args.title, limit=10)

    outline = f"# 论文大纲：{args.title}\n\n"
    outline += "## 摘要\n- 研究背景\n- 研究方法\n- 主要发现\n- 结论与贡献\n\n"
    outline += "## 第一章 绪论\n"
    outline += "### 1.1 研究背景与意义\n"
    outline += "### 1.2 研究问题\n"
    outline += "### 1.3 研究方法\n"
    outline += "### 1.4 论文结构\n\n"
    outline += "## 第二章 文献综述\n"
    outline += "### 2.1 核心概念\n"
    outline += "### 2.2 国内外研究现状\n"
    outline += "### 2.3 研究空白\n\n"
    outline += "## 第三章 研究设计\n"
    outline += "### 3.1 研究框架\n"
    outline += "### 3.2 数据来源\n"
    outline += "### 3.3 分析方法\n\n"
    outline += "## 第四章 实证分析\n"
    outline += "### 4.1 描述性统计\n"
    outline += "### 4.2 实证结果\n"
    outline += "### 4.3 稳健性检验\n\n"
    outline += "## 第五章 结论\n"
    outline += "### 5.1 主要结论\n"
    outline += "### 5.2 政策建议\n"
    outline += "### 5.3 研究局限与展望\n\n"
    outline += "## 参考文献\n\n"

    if result.papers:
        outline += "## 相关文献\n"
        for p in result.papers[:5]:
            authors_str = ", ".join(p.authors[:2]) if p.authors else "未知"
            outline += f"- {p.title} [{authors_str}, {p.year}]\n"

    print(outline)


def cmd_exemplar(args):
    """范例学习档案"""
    header("PaperCash 范例学习")
    text = _read_input(args.input)
    info(f"输入文本长度: {len(text)} 字符\n")

    dossier = "# 范例学习档案\n\n"
    dossier += "## 语料库\n"
    dossier += "| ID | 论文 | 期刊/年份 | 角色 | 为什么值得学习 |\n"
    dossier += "|---|---|---|---|---|\n\n"
    dossier += "## 这些论文为什么写得好\n"
    dossier += "| 维度 | 观察到的模式 | 为什么有效 | 对我们论文的迁移规则 |\n"
    dossier += "|---|---|---|---|\n"
    dossier += "| 动机构建 | | | |\n"
    dossier += "| 空白构建 | | | |\n"
    dossier += "| 贡献框架 | | | |\n"
    dossier += "| 方法解释 | | | |\n"
    dossier += "| 结果解读 | | | |\n"
    dossier += "| 讨论闭环 | | | |\n\n"
    dossier += "## 关键问题\n"
    dossier += "- 论文如何让读者关心？\n"
    dossier += "- 如何从领域问题收窄到具体空白？\n"
    dossier += "- Introduction每段的功能是什么？\n"
    dossier += "- Methods如何论证选择而非罗列步骤？\n"
    dossier += "- Results如何将测量转化为声明？\n"
    dossier += "- Discussion如何关闭Introduction打开的环？\n"

    print(dossier)


def cmd_style(args):
    """风格画像"""
    header("PaperCash 风格画像")
    info(f"语料: {args.corpus}\n")

    profile = "# 风格画像\n\n"
    profile += "## 语料库\n"
    profile += "| ID | 标题 | 期刊/年份 | 角色 | 为什么选择 |\n"
    profile += "|---|---|---|---|---|\n\n"
    profile += "## 全局风格\n"
    profile += "- 典型论文弧线：\n"
    profile += "- 假设的读者专业度：\n"
    profile += "- 声明强度：\n"
    profile += "- 技术密度：\n"
    profile += "- 引用风格：\n"
    profile += "- 图表侧重：\n\n"
    profile += "## 分节画像\n"
    profile += "### Introduction\n"
    profile += "- 典型动作序列：\n"
    profile += "- 段落数：\n"
    profile += "- 文献引用密度：\n\n"
    profile += "### Methods\n"
    profile += "- 组织逻辑：\n"
    profile += "- 术语密度：\n\n"
    profile += "### Results\n"
    profile += "- 证据-声明比例：\n"
    profile += "- 图表使用模式：\n\n"
    profile += "### Discussion\n"
    profile += "- 开头策略：\n"
    profile += "- 局限性处理：\n"
    profile += "- 结尾模式：\n"

    print(profile)


def cmd_matrix(args):
    """写作矩阵"""
    header("PaperCash 写作矩阵")
    text = _read_input(args.input)
    info(f"输入文本长度: {len(text)} 字符\n")

    matrix = "# 写作矩阵\n\n"
    matrix += "| 行ID | 稿件单元 | 当前问题或计划功能 | 动机链接 | 参考/SOTA模式学习 | 目标场景或期刊规范 | 用户证据或引用锚点 | 计划变更/文本移动 | 最终文本检查 |\n"
    matrix += "|---|---|---|---|---|---|---|---|---|\n"
    matrix += "| 1 | 全篇框架 | | | | | | | |\n"

    print(matrix)


def cmd_inventory(args):
    """素材清点"""
    header("PaperCash 素材清点")
    info(f"素材目录: {args.materials_dir}\n")

    inventory = "# 素材清单\n\n"
    inventory += "## 来源清单\n"
    inventory += "| 文件ID | 文件名 | 类型 | 内容摘要 | 可用证据 |\n"
    inventory += "|---|---|---|---|---|\n\n"
    inventory += "## 证据库\n"
    inventory += "| 证据ID | 来源文件 | 支持的声明 | 图表链接 | 需要验证 |\n"
    inventory += "|---|---|---|---|---|\n\n"
    inventory += "## 图表资产图\n"
    inventory += "| 图ID | 来源图片 | 计划标题 | 目标位置 | LaTeX标签 |\n"
    inventory += "|---|---|---|---|---|\n\n"
    inventory += "## 声明登记\n"
    inventory += "| 声明 | 证据ID | 强度 | 允许的措辞 | 避免 |\n"
    inventory += "|---|---|---|---|---|\n"

    print(inventory)


def cmd_expand(args):
    """段落扩写"""
    header("PaperCash 段落扩写")
    text = _read_input(args.text)
    info(f"输入文本长度: {len(text)} 字符\n")

    expanded = f"## 扩写结果\n\n**原文：**\n{text}\n\n**扩写版：**\n\n"
    expanded += "（Agent将基于原文进行学术化扩写，附带文献支撑）\n"

    print(expanded)


def cmd_polish(args):
    """学术润色"""
    header("PaperCash 学术润色")
    text = _read_input(args.text)
    info(f"输入文本长度: {len(text)} 字符\n")

    polished = f"## 润色结果\n\n**原文：**\n{text}\n\n**润色版：**\n\n"
    polished += "（Agent将基于原文进行学术化润色）\n"

    print(polished)


def cmd_check(args):
    """查重预检"""
    header("PaperCash 查重预检")
    text = _read_input(args.input)
    info(f"输入文本长度: {len(text)} 字符\n")

    result = "## 查重预检结果\n\n"
    result += "⚠️ **重要提示**：这是预检工具，不替代知网/维普等正式查重。\n\n"
    result += "**分析结果：**\n"
    result += "- 高风险句子（相似度>70%）：待分析\n"
    result += "- 中风险句子（相似度50-70%）：待分析\n"
    result += "- 低风险句子（相似度<50%）：待分析\n"

    print(result)


def cmd_humanize(args):
    """降AI率改写"""
    header("PaperCash 降AI率改写 v3")
    text = _read_input(args.input)
    info(f"输入文本长度: {len(text)} 字符\n")

    if args.mode == "诊断":
        result = _diagnose_ai(text)
    elif args.mode == "自检":
        result = _self_check(text)
    else:
        result = _humanize_text(text)

    print(result)


def _diagnose_ai(text: str) -> str:
    """6维AI诊断"""
    paragraphs = [p.strip() for p in text.split("\n\n") if p.strip()]

    report = "# AIGC 诊断报告\n\n"
    report += "**全文整体AI味预估**：待分析\n\n"
    report += "## 分段诊断（6维评分）\n\n"
    report += "| 段号 | 首句节选 | 句长波动 | 套话 | 排比 | 主体性 | 思维不规则 | 风格一致 | 总分 | 星级 |\n"
    report += "|------|---------|--------|-----|-----|------|----------|--------|-----|-----|\n"

    for i, para in enumerate(paragraphs[:10], 1):
        preview = para[:20] + "..." if len(para) > 20 else para
        report += f"| §{i} | {preview} | ? | ? | ? | ? | ? | ? | ? | ? |\n"

    report += "\n> 维度打分：0 = 健康，1 = 部分命中，2 = 严重命中\n"
    report += "\n**下一步**：请确认要处理哪些段落？\n"
    report += "(a) 只改★★★★以上 (b) 全部★★★以上 (c) 我指定 (d) 全文都改\n"

    return report


def _self_check(text: str) -> str:
    """自检清单"""
    report = "# 自检清单\n\n"
    report += "| 检查项 | 标准 | 结果 |\n"
    report += "|--------|------|------|\n"
    report += "| 句长标准差 | >6 | 待分析 |\n"
    report += "| 短句 | 每段≥1个5-10字 | 待分析 |\n"
    report += "| 长句 | 每段≥1个35字+ | 待分析 |\n"
    report += "| 三项排比 | 全段0处 | 待分析 |\n"
    report += "| AI高频词 | 每段≤2个 | 待分析 |\n"
    report += "| 套话 | 全段0处 | 待分析 |\n"
    report += "| 研究者主体性 | 含'笔者认为'等 | 待分析 |\n"
    report += "| 泛化结尾 | 全文0处 | 待分析 |\n"

    return report


def _humanize_text(text: str) -> str:
    """降AI率改写"""
    result = "## 降AI率改写结果\n\n"
    result += "**原文：**\n"
    result += text[:500] + "...\n\n" if len(text) > 500 else text + "\n\n"
    result += "**改写版：**\n\n"
    result += "（Agent将基于 aigc-down-skill 方法论进行改写）\n\n"
    result += "### 改写策略\n"
    result += "- 6维诊断：句长波动、套话密度、排比成瘾度、主体性、思维不规则度、风格一致性\n"
    result += "- 句长硬指标：标准差>6、短句5-10字、长句35+字\n"
    result += "- 禁忌清单：破折号、这一X、伪口语化、三项排比\n"
    result += "- 自检清单：8项硬性检查\n"

    return result


def cmd_cite(args):
    """参考文献格式化"""
    header("PaperCash 参考文献格式化")
    dois = args.doi.split()
    info(f"DOI数量: {len(dois)}\n")

    for doi in dois:
        info(f"DOI: {doi}")
        info(f"格式: {args.style}")
        result = f"## 引用条目\n\n"
        result += f"- **DOI**: {doi}\n"
        result += f"- **格式**: {args.style}\n"
        result += f"- **状态**: 待在线校验（CrossRef/Semantic Scholar）\n\n"
        print(result)


def cmd_format(args):
    """格式检查"""
    header("PaperCash 格式检查")
    info(f"文件: {args.file}\n")

    result = f"## 格式检查报告\n\n"
    result += f"**文件**: {args.file}\n\n"
    result += "### 检查项\n"
    result += "| 检查项 | 状态 | 说明 |\n"
    result += "|--------|------|------|\n"
    result += "| 字体字号 | 待检查 | |\n"
    result += "| 行距页边距 | 待检查 | |\n"
    result += "| 参考文献格式 | 待检查 | GB/T 7714-2015 |\n"
    result += "| 三线表 | 待检查 | |\n"
    result += "| 摘要结构 | 待检查 | |\n"
    result += "| 标题层级 | 待检查 | |\n"
    result += "| 图表标题 | 待检查 | |\n"
    result += "| 术语一致性 | 待检查 | |\n"

    print(result)


def cmd_audit(args):
    """审稿模拟"""
    header("PaperCash 审稿模拟")
    text = _read_input(args.file)
    info(f"输入文本长度: {len(text)} 字符\n")

    report = "# 审稿模拟报告\n\n"
    report += "## 7维度评估（35分制）\n\n"
    report += "| 维度 | 分值 | 评估内容 |\n"
    report += "|------|------|----------|\n"
    report += "| 研究问题 | /5 | 是否清晰、有创新性 |\n"
    report += "| 文献覆盖 | /5 | 是否覆盖核心文献、研究空白是否明确 |\n"
    report += "| 方法论 | /5 | 是否合理、可重复 |\n"
    report += "| 论证质量 | /5 | 逻辑是否严密、证据是否充分 |\n"
    report += "| 写作质量 | /5 | 语言是否准确、结构是否清晰 |\n"
    report += "| 格式规范 | /5 | 是否符合目标平台要求 |\n"
    report += "| 创新贡献 | /5 | 贡献是否明确、有价值 |\n"
    report += "| **总分** | **/35** | |\n\n"
    report += "## 投稿就绪度\n\n"
    report += "- [ ] 研究问题清晰\n"
    report += "- [ ] 文献综述完整\n"
    report += "- [ ] 方法论合理\n"
    report += "- [ ] 论证充分\n"
    report += "- [ ] 写作规范\n"
    report += "- [ ] 格式符合要求\n"
    report += "- [ ] 创新点明确\n\n"
    report += "## 修改建议\n\n"
    report += "（Agent将基于文本内容提供具体修改建议）\n"

    print(report)


def cmd_audit_logic(args):
    """逻辑迁移审计"""
    header("PaperCash 逻辑迁移审计")
    original = _read_input(args.original)
    revised = _read_input(args.revised)
    info(f"原稿长度: {len(original)} 字符")
    info(f"改写稿长度: {len(revised)} 字符\n")

    audit = "# 逻辑迁移审计报告\n\n"
    audit += "## 审计检查项\n\n"
    audit += "| 检查项 | 状态 | 说明 |\n"
    audit += "|--------|------|------|\n"
    audit += "| 声明保留 | 待检查 | 每个原始声明在改写稿中是否有对应？ |\n"
    audit += "| 证据锚点 | 待检查 | 每个证据锚点是否保留？ |\n"
    audit += "| 动机线索 | 待检查 | 动机线索是否贯穿全文？ |\n"
    audit += "| 新增内容 | 待检查 | 是否有新增的未声明内容？ |\n"
    audit += "| 遗漏内容 | 待检查 | 是否有遗漏的原始内容？ |\n"

    print(audit)


def cmd_latex(args):
    """LaTeX输出"""
    header("PaperCash LaTeX输出")
    text = _read_input(args.input)
    info(f"输入文本长度: {len(text)} 字符\n")

    latex = "## LaTeX输出\n\n"
    latex += "**状态**: 待生成\n\n"
    latex += "Agent将基于稿件生成完整的LaTeX源文件。\n"
    latex += "产出：`final_paper/main.tex` + `paper.pdf`（如果TeX引擎可用）\n"

    print(latex)


def cmd_translate(args):
    """翻译包"""
    header("PaperCash 翻译包")
    text = _read_input(args.input)
    info(f"输入文本长度: {len(text)} 字符")
    info(f"目标语言: {args.target}\n")

    pkg = "## 翻译包\n\n"
    pkg += "**产出文件**:\n"
    pkg += "- `translation_zh/writing_rationale_matrix.zh.md` — 写作矩阵逐行翻译\n"
    pkg += "- `translation_zh/full_paper_translation.zh.md` — 完整翻译\n"
    pkg += "- `translation_zh/translation_coverage.md` — 覆盖率追踪\n\n"
    pkg += "**关键规则**:\n"
    pkg += "- 保留引用键、标签、公式、文件路径、原始数值\n"
    pkg += "- 部分翻译 = 审计失败\n"

    print(pkg)


def cmd_check_artifacts(args):
    """产物检查"""
    header("PaperCash 产物检查")
    info(f"输出目录: {args.output_dir}\n")

    check = "## 产物检查报告\n\n"
    check += "| 文件 | 状态 | 说明 |\n"
    check += "|------|------|------|\n"
    check += "| 写作矩阵 | 待检查 | writing_rationale_matrix.md |\n"
    check += "| 证据库 | 待检查 | evidence_bank.md |\n"
    check += "| 最终论文 | 待检查 | final_paper/main.tex 或 .md |\n"
    check += "| 翻译包 | 待检查 | translation_zh/ |\n"
    check += "| 图表文件 | 待检查 | figures/ |\n"
    check += "| 参考文献 | 待检查 | references.bib |\n"

    print(check)


def cmd_diagnose(args):
    """诊断数据源配置"""
    header("PaperCash 数据源诊断")
    status = diagnose()
    diagnose_table(status)


def cmd_setup(args):
    """配置向导"""
    header("PaperCash 配置向导")
    info("请按照提示完成配置。\n")
    info("配置文件位于: ~/.papercash/config.env\n")
    info("支持的数据源: Semantic Scholar, arXiv, CrossRef, 百度学术, Google Scholar, PubMed, 知网, 万方\n")


def _read_input(path_or_text: str) -> str:
    """读取文件或直接返回文本"""
    if os.path.isfile(path_or_text):
        with open(path_or_text, "r", encoding="utf-8") as f:
            return f.read()
    return path_or_text


_EMIT_TO_EXT = {"compact": "txt", "json": "json", "md": "md", "context": "md"}


def _default_docx_path(topic: str, kind: str) -> str:
    safe = "".join(c if c.isalnum() or c in "._- " else "_" for c in topic)[:50]
    return os.path.join(os.getcwd(), f"papercash_{kind}_{safe}.docx")


def _save_result(content: str, save_dir: str, topic: str, ext: str):
    """保存结果到文件"""
    os.makedirs(save_dir, exist_ok=True)
    safe_name = "".join(c if c.isalnum() or c in "._- " else "_" for c in topic)[:50]
    file_ext = _EMIT_TO_EXT.get(ext, ext)
    path = os.path.join(save_dir, f"papercash_{safe_name}.{file_ext}")
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    success(f"已保存到: {path}")


def main():
    parser = argparse.ArgumentParser(
        prog="papercash",
        description="PaperCash v3 - 论文全流程辅助引擎",
    )
    parser.add_argument("--diagnose", action="store_true", help="诊断数据源配置")
    parser.add_argument("--version", action="version", version="PaperCash 3.0.0")

    sub = parser.add_subparsers(dest="command")

    # search
    p_search = sub.add_parser("search", help="论文检索")
    p_search.add_argument("query", help="搜索查询")
    p_search.add_argument("--limit", type=int, default=20, help="结果数量限制")
    p_search.add_argument("--emit", default="compact",
                          choices=["compact", "json", "md", "context"],
                          help="输出格式")
    p_search.add_argument("--sources", default=None, help="指定数据源（逗号分隔）")
    p_search.add_argument("--save-dir", default=None, help="保存结果目录")
    p_search.add_argument("--export-docx", nargs="?", const="", default=None,
                          help="导出检索结果为 Word")
    p_search.set_defaults(func=cmd_search)

    # review
    p_review = sub.add_parser("review", help="文献综述生成")
    p_review.add_argument("topic", help="研究主题")
    p_review.add_argument("--format", default="gb7714",
                          choices=["gb7714", "apa"], help="引用格式")
    p_review.add_argument("--emit", default="md",
                          choices=["md", "json", "context"], help="输出格式")
    p_review.add_argument("--deep", action="store_true", help="深度综述")
    p_review.add_argument("--save-dir", default=None, help="保存结果目录")
    p_review.add_argument("--export-docx", nargs="?", const="", default=None,
                          help="导出综述为 Word")
    p_review.set_defaults(func=cmd_review)

    # outline
    p_outline = sub.add_parser("outline", help="生成论文大纲")
    p_outline.add_argument("title", help="论文题目")
    p_outline.add_argument("--words", type=int, default=8000, help="目标总字数")
    p_outline.add_argument("--type", default="学位", choices=["期刊", "学位"], help="论文类型")
    p_outline.add_argument("--scene", default="journal",
                          choices=["journal", "conference", "report", "competition"],
                          help="目标场景")
    p_outline.set_defaults(func=cmd_outline)

    # exemplar (新增)
    p_exemplar = sub.add_parser("exemplar", help="范例学习档案")
    p_exemplar.add_argument("input", help="论文PDF或文本文件路径")
    p_exemplar.add_argument("--corpus", default=None, help="语料目录")
    p_exemplar.set_defaults(func=cmd_exemplar)

    # style (新增)
    p_style = sub.add_parser("style", help="风格画像")
    p_style.add_argument("corpus", help="语料目录或论文列表")
    p_style.set_defaults(func=cmd_style)

    # matrix (新增)
    p_matrix = sub.add_parser("matrix", help="写作矩阵")
    p_matrix.add_argument("input", help="稿件或素材文件路径")
    p_matrix.add_argument("--scene", default="journal",
                         choices=["journal", "conference", "report", "competition"],
                         help="目标场景")
    p_matrix.set_defaults(func=cmd_matrix)

    # inventory (新增)
    p_inventory = sub.add_parser("inventory", help="素材清点")
    p_inventory.add_argument("materials_dir", help="素材目录路径")
    p_inventory.set_defaults(func=cmd_inventory)

    # expand
    p_expand = sub.add_parser("expand", help="段落扩写")
    p_expand.add_argument("text", help="待扩写文本或文件路径")
    p_expand.set_defaults(func=cmd_expand)

    # polish
    p_polish = sub.add_parser("polish", help="学术润色")
    p_polish.add_argument("text", help="待润色文本或文件路径")
    p_polish.add_argument("--level", default="中度", choices=["轻度", "中度", "重度"],
                         help="润色程度")
    p_polish.set_defaults(func=cmd_polish)

    # check
    p_check = sub.add_parser("check", help="查重预检")
    p_check.add_argument("input", help="文件路径或文本内容")
    p_check.add_argument("--emit", default="compact",
                         choices=["compact", "json"], help="输出格式")
    p_check.set_defaults(func=cmd_check)

    # humanize
    p_human = sub.add_parser("humanize", help="降AI率改写")
    p_human.add_argument("input", help="文件路径或文本内容")
    p_human.add_argument("--mode", default="改写", choices=["诊断", "改写", "自检"],
                         help="工作模式")
    p_human.add_argument("--emit", default="compact",
                         choices=["compact", "md", "json"], help="输出格式")
    p_human.set_defaults(func=cmd_humanize)

    # cite
    p_cite = sub.add_parser("cite", help="参考文献格式化")
    p_cite.add_argument("doi", help="DOI（多个用空格分隔）")
    p_cite.add_argument("--style", default="gb7714",
                        choices=["gb7714", "apa", "mla", "chicago", "bibtex", "ieee"],
                        help="引用格式")
    p_cite.set_defaults(func=cmd_cite)

    # format
    p_format = sub.add_parser("format", help="格式检查")
    p_format.add_argument("file", help="Word 文件路径")
    p_format.add_argument("--template", default="通用",
                          choices=["通用", "thuthesis", "pkuthss", "ustcthesis", "fduthesis"],
                          help="大学模板")
    p_format.add_argument("--emit", default="compact",
                         choices=["compact", "json"], help="输出格式")
    p_format.set_defaults(func=cmd_format)

    # audit
    p_audit = sub.add_parser("audit", help="审稿模拟")
    p_audit.add_argument("file", help="论文文件路径或文本内容")
    p_audit.set_defaults(func=cmd_audit)

    # audit-logic (新增)
    p_audit_logic = sub.add_parser("audit-logic", help="逻辑迁移审计")
    p_audit_logic.add_argument("original", help="原稿文件路径")
    p_audit_logic.add_argument("revised", help="改写稿文件路径")
    p_audit_logic.set_defaults(func=cmd_audit_logic)

    # latex (新增)
    p_latex = sub.add_parser("latex", help="LaTeX输出")
    p_latex.add_argument("input", help="稿件文件路径")
    p_latex.add_argument("--template", default="generic",
                          choices=["generic", "thuthesis", "pkuthss"],
                          help="LaTeX模板")
    p_latex.set_defaults(func=cmd_latex)

    # translate (新增)
    p_translate = sub.add_parser("translate", help="翻译包")
    p_translate.add_argument("input", help="稿件文件路径")
    p_translate.add_argument("--target", default="zh", choices=["zh", "en"],
                            help="目标语言")
    p_translate.set_defaults(func=cmd_translate)

    # check-artifacts (新增)
    p_check_art = sub.add_parser("check-artifacts", help="产物检查")
    p_check_art.add_argument("output_dir", help="输出目录路径")
    p_check_art.set_defaults(func=cmd_check_artifacts)

    # setup
    p_setup = sub.add_parser("setup", help="配置向导")
    p_setup.set_defaults(func=cmd_setup)

    args = parser.parse_args()

    if args.diagnose:
        cmd_diagnose(args)
        return

    if not args.command:
        parser.print_help()
        return

    args.func(args)


if __name__ == "__main__":
    main()
