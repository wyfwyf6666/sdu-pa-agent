<div align="center">

# 📄 PaperCash v3

### 论文全流程辅助 AI Skill

**检索 · 规划 · 范例学习 · 风格迁移 · 写作矩阵 · 素材构建 · 润色 · 降AI率 · 查重 · 格式检查 · 审稿模拟 · LaTeX · 翻译包**

[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)
[![Version](https://img.shields.io/badge/version-3.0.0-green.svg)](https://github.com/540769599/papercash)
[![Python](https://img.shields.io/badge/python-3.10+-yellow.svg)](https://python.org)
[![Claude Code](https://img.shields.io/badge/Claude%20Code-compatible-purple.svg)](https://claude.ai/code)

[English](#english) · [中文](#中文)

</div>

---

## 中文

### 这是什么

PaperCash v3 是一个面向学术论文全流程的 AI Skill，覆盖从文献检索到投稿准备的完整工作流。融合了 PaperSpine 的写作矩阵、范例学习、风格迁移等核心方法论，以及 aigc-deslop 的降AI率诊断体系。

**核心特性：**

- 🔍 **8源论文检索** — Semantic Scholar、arXiv、CrossRef、百度学术、Google Scholar、PubMed、知网、万方
- 📚 **范例学习** — 从优秀论文中提取写作模式，创建学习档案
- 🎨 **风格画像** — 将语料转化为可复用的风格指南
- 📊 **写作矩阵** — 逐单元规划写作决策（核心方法，借鉴 PaperSpine）
- 📦 **素材构建** — 来源清单、证据库、图表资产图、声明登记
- ✍️ **学术润色** — Chinglish检测、弱动词替换、逻辑连贯性增强
- 🛡️ **降AI率改写** — 6维诊断+句长硬指标+自检清单（融合 aigc-deslop）
- 📝 **查重预检** — 逐句检索，标记高相似度句子
- 📋 **格式检查** — GB/T 7714-2015、大学模板检测
- 🎯 **审稿模拟** — 7维度35分评估
- 🔧 **LaTeX输出** — 完整LaTeX源文件+编译检查
- 🌐 **翻译包** — 中英文完整翻译+覆盖率追踪

### 架构

```
Phase 0: 战略规划 (Strategist)
  Step 0: 交互式配置 + 收集真实研究细节
  Step 1: 平台分析 → 风格指南
  Step 2: 文献调研 → 研究空白识别
  Step 3: 大纲优化 → 审稿人评估

Phase 1: 范例学习 (Learning)
  Step 4: 范例学习档案 → 从优秀论文中提取写作模式
  Step 5: 风格画像 → 将语料转化为可复用的风格指南
  Step 6: 写作矩阵 → 逐单元规划写作决策

Phase 2: 素材构建 (Build)
  Step 7: 素材清点 → 来源清单、证据库、图表资产图、声明登记
  Step 8: 逐章写作 → 每章质量门控（6维检查）
  Step 9: 逻辑迁移审计 → 验证逻辑在改写中是否保留

Phase 3: 润色打磨 (Polish)
  Step 10: 学术润色 → Chinglish检测、弱动词替换
  Step 11: 降AI率改写 → 6维诊断+句长硬指标+自检清单
  Step 12: 格式检查 → GB/T 7714、大学模板
  Step 13: 审稿模拟 → 7维度35分评估

Phase 4: 交付输出 (Delivery)
  Step 14: LaTeX输出 → main.tex + 编译检查
  Step 15: 翻译包 → 中英文完整翻译+覆盖率追踪
  Step 16: 产物检查 → 所有必需文件完整性验证
```

### 快速开始

#### 1. 安装

```bash
# 克隆仓库
git clone https://github.com/540769599/papercash.git
cd papercash

# 安装依赖
pip install -r requirements.txt
```

#### 2. 配置

```bash
# 运行配置向导
python scripts/papercash.py setup
```

#### 3. 使用

```bash
# 论文检索
python scripts/papercash.py search "深度学习在医学图像中的应用"

# 生成文献综述（含研究空白分析）
python scripts/papercash.py review "深度学习" --deep

# 范例学习
python scripts/papercash.py exemplar paper.pdf

# 风格画像
python scripts/papercash.py style corpus/

# 写作矩阵
python scripts/papercash.py matrix manuscript.md

# 素材清点
python scripts/papercash.py inventory materials/

# 降AI率改写
python scripts/papercash.py humanize your_paper.txt --mode 诊断
python scripts/papercash.py humanize your_paper.txt --mode 改写

# 审稿模拟
python scripts/papercash.py audit your_paper.txt

# 逻辑迁移审计
python scripts/papercash.py audit-logic original.md revised.md

# 格式检查
python scripts/papercash.py format your_paper.docx --template thuthesis

# LaTeX输出
python scripts/papercash.py latex manuscript.md

# 翻译包
python scripts/papercash.py translate paper.md --target zh
```

### 在 Claude Code / Codex 中使用

将 PaperCash 安装为 Skill：

```bash
cp -r papercash ~/.claude/skills/
# 或
npx skills add 540769599/papercash
```

然后在对话中直接说：

```
帮我从零写一篇关于大语言模型的论文
```

```
这段文字AI率太高，帮我降一下
```

```
帮我分析这篇论文的写作风格
```

### 降AI率方法论

融合 aigc-deslop 的6维诊断体系：

| 维度 | 健康指标 | AI高风险信号 |
|------|---------|------------|
| 句长波动 | 标准差>6 | 句长集中在15-30区间 |
| 套话密度 | 每千字≤2处 | "首先/其次/综上"频繁 |
| 排比成瘾度 | 无三项并列 | 多处"X、Y、Z" |
| 主体性密度 | 每500字≥1处第一人称 | 全段客观陈述 |
| 思维不规则度 | 有反问/质疑/自我修正 | 论证均衡无转折 |
| 风格一致性 | 学术半正式调性 | 网络口语+学术混搭 |

**禁忌清单（命中即失败）：**
- ❌ 破折号`——`：全文零容忍
- ❌ "这一X"、"这套X"、"那一X"
- ❌ 伪口语化网络词（脚印/天花板/折腾/扛得住）
- ❌ 三项排比（"X、Y、Z"并列结构）
- ❌ 同义词替换降重（检测器已识破）

### 命令一览

| 命令 | 说明 | 来源 |
|------|------|------|
| `search` | 论文检索（8源） | PaperCash |
| `review` | 文献综述（对话式） | PaperCash |
| `outline` | 生成大纲 | PaperCash |
| `exemplar` | 范例学习档案 | PaperSpine |
| `style` | 风格画像 | PaperSpine |
| `matrix` | 写作矩阵 | PaperSpine |
| `inventory` | 素材清点 | PaperSpine |
| `expand` | 段落扩写 | PaperCash |
| `polish` | 学术润色 | PaperCash |
| `humanize` | 降AI率改写 | aigc-deslop |
| `check` | 查重预检 | PaperCash |
| `format` | 格式检查 | PaperCash |
| `audit` | 审稿模拟 | PaperCash |
| `audit-logic` | 逻辑迁移审计 | PaperSpine |
| `latex` | LaTeX输出 | PaperSpine |
| `translate` | 翻译包 | PaperSpine |
| `check-artifacts` | 产物检查 | PaperSpine |
| `cite` | 参考文献格式化 | PaperCash |

### 数据源

| 数据源 | 覆盖范围 | 需要配置 |
|--------|---------|---------|
| Semantic Scholar | 2亿+论文 | 无需 |
| arXiv | STEM预印本 | 无需 |
| CrossRef | 1.4亿DOI | 无需 |
| 百度学术 | 中文论文 | 无需 |
| Google Scholar | 全领域 | 可选 |
| PubMed | 生物医学 | 可选 |
| 知网 CNKI | 中文核心 | 需Cookie |
| 万方 | 中文学术 | 需Cookie |

### 致谢

本项目的降AI率模块融合了以下开源项目的最佳实践：

- [**aigc-deslop**](https://github.com/huanghfzhufeng/aigc-deslop) — 6维诊断体系、本科生风格改写方法论，实测55%→11%
- [**cnki-aigc---skill**](https://github.com/qingshanliuci/cnki-aigc---skill) — 知网AIGC检测模式分析，实测20.6%→10.1%
- [**PaperSpine**](https://github.com/paperspine/paperspine) — 写作矩阵、范例学习、风格画像、素材构建、逻辑审计、翻译包
- [**academic-paper-skills**](https://github.com/lishix520/academic-paper-skills) — Strategist+Composer双阶段写作架构
- [**academic-writing-skills**](https://github.com/bahayonghang/academic-writing-skills) — 写后质量增强工具链、GB/T 7714格式验证
- [**codex-claude-academic-skills**](https://github.com/zLanqing/codex-claude-academic-skills) — 中文科研全流程支持

特别感谢 [**Jesseovo/PaperCash**](https://github.com/Jesseovo/PaperCash) 原始项目的架构设计和核心功能实现。

### 许可证

MIT License - 详见 [LICENSE](LICENSE)

---

## English

### What is this

PaperCash v3 is an AI Skill for the complete academic paper workflow, from literature search to submission preparation. It integrates PaperSpine's writing rationale matrix, exemplar learning, and style profiling, plus aigc-deslop's 6-dimension AI detection reduction methodology.

**Key Features:**

- 🔍 **8-Source Paper Search** — Semantic Scholar, arXiv, CrossRef, Baidu Scholar, Google Scholar, PubMed, CNKI, Wanfang
- 📚 **Exemplar Learning** — Extract writing patterns from excellent papers
- 🎨 **Style Profiling** — Convert corpus into reusable style guides
- 📊 **Writing Rationale Matrix** — Unit-by-unit writing decision planning
- 📦 **Material Build** — Source inventory, evidence bank, figure asset map, claim register
- ✍️ **Academic Polish** — Chinglish detection, weak verb replacement, logic coherence
- 🛡️ **AI Detection Reduction** — 6-dimension diagnosis, sentence length hard metrics
- 📝 **Plagiarism Pre-check** — Sentence-level academic database search
- 📋 **Format Check** — GB/T 7714-2015, university template detection
- 🎯 **Reviewer Simulation** — 7-dimension 35-point evaluation
- 🔧 **LaTeX Output** — Complete LaTeX source + compile check
- 🌐 **Translation Package** — Full bilingual translation + coverage tracking

### Quick Start

```bash
git clone https://github.com/540769599/papercash.git
cd papercash
pip install -r requirements.txt
python scripts/papercash.py setup
python scripts/papercash.py search "transformer in NLP"
```

### Credits

- [aigc-deslop](https://github.com/huanghfzhufeng/aigc-deslop) — 6-dimension AI detection diagnosis
- [cnki-aigc---skill](https://github.com/qingshanliuci/cnki-aigc---skill) — CNKI AIGC detection patterns
- [PaperSpine](https://github.com/paperspine/paperspine) — Writing rationale matrix, exemplar learning, style profiling
- [academic-paper-skills](https://github.com/lishix520/academic-paper-skills) — Strategist+Composer architecture
- [academic-writing-skills](https://github.com/bahayonghang/academic-writing-skills) — Post-writing quality enhancement
- [codex-claude-academic-skills](https://github.com/zLanqing/codex-claude-academic-skills) — Chinese academic workflow
- [Jesseovo/PaperCash](https://github.com/Jesseovo/PaperCash) — Original project architecture

### License

MIT License
