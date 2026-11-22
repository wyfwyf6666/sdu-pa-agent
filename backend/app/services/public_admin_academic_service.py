"""公共管理中文学术元数据增强库

提供本地公共管理文献检索、provider source registry、弱匹配搜索。
不保存付费全文，只保存题录元数据。
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import re
import urllib.parse
from difflib import SequenceMatcher
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

LOGGER = logging.getLogger(__name__)

ROOT = Path(__file__).resolve().parents[3]
DATA_DIR = ROOT / "backend" / "data" / "public_admin_academic"
DATA_DIR.mkdir(parents=True, exist_ok=True)

# ---- NSTL 全局熔断（跨文献）----
# NSTL 的 302 是站点级全局限流（与具体查询无关）。单条文献内部的退避无法避免
# “每条文献都重新空耗两次会话”，故用模块级计数：进程内连续 N 次限流即整体熔断
# NSTL 一段时间，由 NCPSSD/文津兜底，避免大批量核验时在限流上空耗数十秒。
import time as _g_time

_NSTL_RL_COUNT = 0          # 连续限流次数
_NSTL_DISABLED_UNTIL = 0.0  # 熔断截止时间戳（秒）
_NSTL_RL_THRESHOLD = 4      # 连续 4 次限流触发熔断
_NSTL_DISABLE_SECONDS = 300  # 熔断 5 分钟

# ---- NCPSSD 全局熔断（跨文献）----
# NCPSSD 官网偶发整站不可达（建立会话的首页请求即超时，与具体查询无关）。若每条中文
# 文献都经历「首页超时 × 多变体 × 多重试」，单篇检测会被拖到几十分钟。用模块级状态：
# 连续若干次会话失败（超时/连接错误）即熔断 NCPSSD 一段时间，直接走 Tavily 兜底。
_NCPSSD_STATE = {"fails": 0, "disabled_until": 0.0}
_NCPSSD_FAIL_THRESHOLD = 2     # 连续 2 次会话失败即熔断
_NCPSSD_DISABLE_SECONDS = 300  # 熔断 5 分钟


def build_ncpssd_search_url(title: str) -> str:
    """构造国家哲学社会科学文献中心「站内检索结果页」链接（稳定可打开）。

    NCPSSD 的文献详情页 Literature/articleinfo?id= 长期间歇性返回
    HTTP 200 但正文为「内部服务器错误」（站点详情渲染故障），无法直达。
    改用与官网一致的 articlelist 检索页（参数经 base64 编码），浏览器打开后
    由其前端 JS 渲染出该题名的检索结果列表，用户可在列表中定位核对文献，
    始终可打开、不会 500。
    """
    title = (title or "").strip()
    if not title:
        return "https://www.ncpssd.org/"
    # 字段须与官网前端一致：题名/关键词（IKTE/IKPYTE/IKST/IKET/IKSE）
    expr = f'(IKTE="{title}" OR IKPYTE="{title}" OR IKST="{title}" OR IKET="{title}" OR IKSE="{title}")'
    search_name = f'题名/关键词="{title}"'

    def _b64q(s: str) -> str:
        b = base64.b64encode(s.encode("utf-8")).decode("ascii")
        # 注意：articlelist 前端路由要求 base64 中的 "+" 原样保留；若用 urlencode 把
        # "+" 编成 "%2B"，前端解码检索表达式会异常、返回「共 0 条记录」。仅转义 "/"、"="。
        return b.replace("/", "%2F").replace("=", "%3D")

    return (
        "https://www.ncpssd.org/Literature/articlelist?sType=0"
        + "&search=" + _b64q(expr)
        + "&searchname=" + _b64q(search_name)
        + "&nav=0&ajaxKeys=" + urllib.parse.quote(title, safe="")
    )


def build_wenjin_search_url(title: str) -> str:
    """构造国家图书馆「文津搜索」稳定的检索结果页 URL。

    详情页 showDocDetails 依赖会话 cookie，直接访问会被重定向回文津首页，无法核对；
    doSearch 是可直接访问的 GET 结果页，用文献标题作为检索词，打开即可看到该文献。
    """
    title = (title or "").strip()
    if not title:
        return "http://find.nlc.cn/"
    params = {
        "query": title,
        "secQuery": "",
        "actualQuery": title,
        "searchType": "2",
        "docType": "全部",
        "isGroup": "isGroup",
        "targetFieldLog": "全部字段",
        "orderBy": "RELATIVE",
        "fromHome": "true",
    }
    return "http://find.nlc.cn/search/doSearch?" + urllib.parse.urlencode(params)


# ============================================================================
# Source Registry
# ============================================================================

ACADEMIC_METADATA_SOURCES: List[Dict[str, Any]] = [
    {"id": "openalex", "name": "OpenAlex", "category": "international_scholarly_metadata",
     "fetch_mode": "api", "requires_auth": False, "priority": "high", "enabled": True},
    {"id": "crossref", "name": "Crossref", "category": "international_scholarly_metadata",
     "fetch_mode": "api", "requires_auth": False, "priority": "high", "enabled": True},
    {"id": "semantic_scholar", "name": "Semantic Scholar", "category": "international_scholarly_metadata",
     "fetch_mode": "api", "requires_auth": False, "priority": "medium", "enabled": True},
    {"id": "datacite", "name": "DataCite", "category": "international_scholarly_metadata",
     "fetch_mode": "api", "requires_auth": False, "priority": "medium", "enabled": bool(os.getenv("DATACITE_ENABLED", "true").lower() == "true")},
    {"id": "unpaywall", "name": "Unpaywall", "category": "international_scholarly_metadata",
     "fetch_mode": "api", "requires_auth": False, "priority": "medium", "enabled": True},
    {"id": "doaj", "name": "DOAJ", "category": "international_scholarly_metadata",
     "fetch_mode": "api", "requires_auth": False, "priority": "medium",
     "enabled": bool(os.getenv("DOAJ_ENABLED", "true").lower() == "true")},
    {"id": "ncpssd", "name": "国家哲学社会科学文献中心", "category": "chinese_social_science",
     "fetch_mode": "search_snippet", "requires_auth": False, "priority": "high", "enabled": True,
     "note": "无官方API时使用Serper公开搜索site:ncpssd.org弱匹配"},
    {"id": "wanfang_open", "name": "万方开放平台", "category": "chinese_scholarly_metadata",
     "fetch_mode": "api", "requires_auth": True, "priority": "high",
     "enabled": bool(os.getenv("WANFANG_APP_KEY", "")), "note": "需配置WANFANG_APP_KEY"},
    {"id": "cnki_snippet", "name": "CNKI公开检索", "category": "chinese_scholarly_metadata",
     "fetch_mode": "search_snippet", "requires_auth": False, "priority": "manual_check",
     "enabled": bool(os.getenv("CNKI_SNIPPET_SEARCH_ENABLED", "true").lower() == "true"),
     "note": "仅用搜素引擎公开结果弱匹配，不抓取付费页面"},
    {"id": "vip_snippet", "name": "维普公开检索", "category": "chinese_scholarly_metadata",
     "fetch_mode": "search_snippet", "requires_auth": False, "priority": "manual_check",
     "enabled": bool(os.getenv("VIP_SNIPPET_SEARCH_ENABLED", "true").lower() == "true"),
     "note": "仅用搜索引擎公开结果弱匹配"},
    {"id": "local_public_admin_db", "name": "本地公共管理中文文献库", "category": "public_admin_journal",
     "fetch_mode": "user_import", "requires_auth": False, "priority": "high", "enabled": True},
    {"id": "manual_cnki", "name": "CNKI（人工核验）", "category": "manual_check",
     "fetch_mode": "manual_only", "requires_auth": True, "priority": "manual_check", "enabled": True},
    {"id": "manual_wanfang", "name": "万方（人工核验）", "category": "manual_check",
     "fetch_mode": "manual_only", "requires_auth": True, "priority": "manual_check", "enabled": True},
    {"id": "manual_library", "name": "高校图书馆数据库", "category": "manual_check",
     "fetch_mode": "manual_only", "requires_auth": True, "priority": "manual_check", "enabled": True},
]


# ============================================================================
# Public Admin Journal Seed
# ============================================================================

PUBLIC_ADMIN_JOURNALS = [
    "公共管理学报", "中国行政管理", "行政论坛", "行政管理改革",
    "公共行政评论", "北京行政学院学报", "国家行政学院学报",
    "社会保障研究", "人口与发展", "人口与经济",
    "中国社会保障", "中国民政", "中国社会工作",
    "华中科技大学学报(社会科学版)", "浙江社会科学", "南京社会科学",
    "理论探索", "求实", "领导科学", "探索",
    "社会科学", "社会科学战线", "学术论坛",
    "东岳论丛", "学习与实践", "江汉论坛",
]

PUBLIC_ADMIN_TOPICS = [
    "公共管理", "城市治理", "数字政府", "智慧治理", "基层治理",
    "社区治理", "公共服务", "政府购买服务", "社会保障", "养老服务",
    "居家养老", "智慧养老", "医疗保障", "营商环境", "政务服务",
    "公共政策", "政策工具", "政策文本", "政策扩散", "协同治理",
    "风险治理", "应急管理", "社会治理", "城市社区",
]


# ============================================================================
# Local Academic Work DB
# ============================================================================

class PublicAdminAcademicDB:
    """本地公共管理中文文献题录库（JSON文件存储）"""

    def __init__(self):
        self._db_path = DATA_DIR / "works.json"
        self._works: Dict[str, Dict[str, Any]] = {}
        self._load()

    def _load(self):
        if self._db_path.exists():
            try:
                with open(self._db_path, "r", encoding="utf-8") as f:
                    self._works = json.load(f)
                LOGGER.info("Loaded %d public admin academic works", len(self._works))
            except Exception as e:
                LOGGER.warning("Failed to load works DB: %s", e)
                self._works = {}

    def _save(self):
        with open(self._db_path, "w", encoding="utf-8") as f:
            json.dump(self._works, f, ensure_ascii=False, indent=2)

    def _make_id(self, title: str, authors: str, year: Any) -> str:
        raw = f"{title}|{authors}|{year}"
        return hashlib.md5(raw.encode()).hexdigest()[:12]

    def add(self, work: Dict[str, Any]) -> str:
        wid = work.get("id") or self._make_id(
            work.get("title", ""),
            work.get("first_author", ""),
            work.get("year", ""),
        )
        work["id"] = wid
        work.setdefault("imported_at", datetime.now().isoformat())
        work.setdefault("metadata_quality_score", self._quality_score(work))
        self._works[wid] = work
        self._save()
        return wid

    def _quality_score(self, work: Dict[str, Any]) -> float:
        score = 0.0
        if work.get("title"): score += 0.25
        if work.get("authors_json") or work.get("first_author"): score += 0.20
        if work.get("year"): score += 0.15
        if work.get("journal") or work.get("publisher"): score += 0.15
        if work.get("doi") or work.get("source_url"): score += 0.15
        if work.get("abstract"): score += 0.05
        if work.get("keywords_json"): score += 0.05
        return round(min(1.0, score), 2)

    def search(self, title: str = "", author: str = "", year: Any = None,
               journal: str = "", top_k: int = 10) -> List[Dict[str, Any]]:
        """检索本地公共管理文献库"""
        results: List[tuple[float, Dict[str, Any]]] = []

        for work in self._works.values():
            score = 0.0
            wt = (work.get("title") or "").lower()
            wn = (work.get("normalized_title") or wt).lower()

            if title:
                qt = title.lower().strip().rstrip(".")
                # Exact match
                if qt == wt or qt == wn:
                    score += 0.60
                # Fuzzy match
                else:
                    sim = SequenceMatcher(None, qt[:100], wt[:100]).ratio()
                    score += 0.50 * sim

            if author and work.get("first_author"):
                if author.lower().strip() in (work.get("first_author") or "").lower():
                    score += 0.20

            if year and work.get("year"):
                try:
                    if abs(int(year) - int(work["year"])) <= 1:
                        score += 0.10
                except (ValueError, TypeError):
                    pass

            if journal and work.get("journal"):
                jsim = SequenceMatcher(None, journal.lower()[:60],
                                       (work["journal"] or "").lower()[:60]).ratio()
                score += 0.10 * jsim

            if score > 0.10:
                results.append((score, work))

        results.sort(key=lambda x: x[0], reverse=True)
        return [{**w, "_match_score": round(s, 3)} for s, w in results[:top_k]]

    def stats(self) -> Dict[str, Any]:
        return {"total_works": len(self._works)}


# ============================================================================
# Public Admin Academic Service
# ============================================================================

class PublicAdminAcademicService:
    """公共管理学术元数据增强服务"""

    def __init__(self):
        self.db = PublicAdminAcademicDB()
        self.serper_key = os.getenv("SERPER_API_KEY", "")
        self._sources = {s["id"]: s for s in ACADEMIC_METADATA_SOURCES}
        # 记录最近一次 Serper 调用的失败原因（额度不足/鉴权失败/网络），
        # 用于在 provider_trace 里向用户显式说明“为什么联网核验为 0”，而不是静默吞掉。
        self.last_serper_error: str = ""
        # 欠费 / 鉴权失败（400/401/403）后熔断：本进程不再发起 Serper 站内检索，
        # 避免每条未命中文献都空等多个站点，改由 Tavily 兜底。
        self._serper_dead: bool = False

    def get_sources(self) -> List[Dict[str, Any]]:
        return ACADEMIC_METADATA_SOURCES

    def search_local(self, title: str = "", author: str = "", year: Any = None,
                     journal: str = "", top_k: int = 10) -> List[Dict[str, Any]]:
        return self.db.search(title=title, author=author, year=year, journal=journal, top_k=top_k)

    def import_works(self, records: List[Dict[str, Any]]) -> Dict[str, Any]:
        """批量导入文献题录"""
        imported = 0
        duplicates = 0
        errors = 0

        for rec in records:
            try:
                title = rec.get("title", "").strip()
                authors = rec.get("authors", rec.get("authors_json", []))
                if isinstance(authors, str):
                    try:
                        authors = json.loads(authors)
                    except json.JSONDecodeError:
                        authors = [a.strip() for a in authors.split(";") if a.strip()]

                work = {
                    "title": title,
                    "normalized_title": title.lower().strip().rstrip("."),
                    "authors_json": json.dumps(authors, ensure_ascii=False),
                    "first_author": authors[0] if authors else "",
                    "year": rec.get("year"),
                    "journal": rec.get("journal", ""),
                    "publisher": rec.get("publisher", ""),
                    "volume": rec.get("volume", ""),
                    "issue": rec.get("issue", ""),
                    "pages": rec.get("pages", ""),
                    "doi": rec.get("doi", ""),
                    "keywords_json": json.dumps(rec.get("keywords", []), ensure_ascii=False),
                    "abstract": rec.get("abstract", ""),
                    "source_url": rec.get("source_url", ""),
                    "source_platform": rec.get("source_platform", "manual_import"),
                }

                wid = self.db.add(work)
                if wid:
                    imported += 1
                else:
                    duplicates += 1
            except Exception as e:
                LOGGER.warning("Import error: %s", e)
                errors += 1

        return {"imported": imported, "duplicates": duplicates, "errors": errors}

    def search_chinese_social_science(self, title: str, author: str = "") -> List[Dict[str, Any]]:
        """搜索中文文献（本地库 + NCPSSD社科 + NSTL科技 + Serper站内搜索）"""
        results = []

        # 1. Local DB first
        local = self.db.search(title=title, author=author, top_k=3)
        for w in local:
            results.append({
                "provider": "local_public_admin_db",
                "found": True,
                "match_score": w.get("_match_score", 0),
                "title": w.get("title", ""),
                "authors": json.loads(w.get("authors_json", "[]")),
                "year": w.get("year"),
                "journal": w.get("journal", ""),
                "source_url": w.get("source_url", ""),
                "match_reason": "本地公共管理文献库匹配" if w.get("_match_score", 0) > 0.5 else "本地库弱匹配",
            })

        def _high_confirmed(provider_id: str, threshold: float = 0.85) -> bool:
            return any(
                r.get("provider") == provider_id
                and (r.get("title_similarity", 0) or 0) >= threshold
                for r in results
            )

        # 2. NCPSSD 官方接口直连（免费、无需 key，中文人文社科期刊命中率高）
        if title:
            results.extend(self.search_ncpssd_direct(title))

        # 3. NSTL 官方接口直连（免费、无需 key，覆盖科技/医学/工程期刊、学位论文、图书）。
        #    NCPSSD 已高置信命中时跳过，避免重复串行拖慢。
        if title and not _high_confirmed("ncpssd_direct"):
            results.extend(self.search_nstl_direct(title))

        # 4. 国家图书馆文津搜索（免费、无需 key，馆藏中文图书 + 聚合期刊）。
        #    文津最慢（多变体×多重试），仅当 NCPSSD/NSTL 均未高置信命中时才查，
        #    用于补学位论文/图书盲区。
        if title and not (_high_confirmed("ncpssd_direct")
                          or _high_confirmed("nstl_direct")):
            results.extend(self.search_wenjin_direct(title))

        # 5. Serper site search（需 key，补充知网/万方/维普/百度学术）。
        # 仅当官方库未高置信命中、且 Serper 未熔断（欠费/鉴权失败）时才调用。
        official_providers = {"ncpssd_direct", "nstl_direct", "wenjin_direct"}
        official_ok = any(
            r.get("provider") in official_providers
            and r.get("title_similarity", 0) >= 0.8
            for r in results
        )
        if self.serper_key and title and not official_ok and not self._serper_dead:
            snippet_results = self._serper_site_search(title, author)
            results.extend(snippet_results)

        return results

    # =========================================================================
    # 选题综述用：按主题关键词检索「相关」中文文献（非精确标题核验）
    # =========================================================================
    def search_related_chinese(self, keywords: List[str], limit: int = 8) -> List[Dict[str, Any]]:
        """按主题关键词在中文官方库检索相关文献，返回统一结构（供选题综述使用）。

        并行检索 NCPSSD（题名包含）、文津（全部字段）、NSTL（题名，限流即跳过），
        按“结果标题覆盖了多少个关键词”打分、按标题去重，取最相关的 limit 条。
        """
        import httpx
        from concurrent.futures import ThreadPoolExecutor

        kws: List[str] = []
        for k in (keywords or []):
            k = (k or "").strip()
            if k and k not in kws:
                kws.append(k[:20])
        if not kws:
            return []

        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

        def norm(t: str) -> str:
            return re.sub(r"[\s《》<>「」\"'.,:;·（）()\[\]，。、？?！!]", "", t or "")

        def clean(s: str) -> str:
            s = re.sub(r"<[^>]+>", " ", s or "")
            return re.sub(r"\s+", " ", s).strip()

        def coverage(title: str) -> int:
            nt = norm(title)
            return sum(1 for k in kws if norm(k) and norm(k) in nt)

        def mk(p: Dict[str, Any], title: str) -> Dict[str, Any]:
            p["title"] = title
            p.setdefault("authors", [])
            p.setdefault("year", None)
            p.setdefault("journal", "")
            p.setdefault("abstract", "")
            p.setdefault("doi", "")
            p.setdefault("url", "")
            p["language"] = "zh"
            p["_cov"] = coverage(title)
            return p

        # ---- NCPSSD：题名包含检索 ----
        def from_ncpssd() -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            try:
                with httpx.Client(headers={"User-Agent": ua}, timeout=15,
                                  follow_redirects=True) as c:
                    c.get("https://www.ncpssd.org/index.aspx")
                    for kw in kws[:3]:
                        payload = {
                            "search": f'(IKTE="{kw}")',
                            "pageNum": "1", "pageSize": "8",
                            "sort": "synUpdateType|DESC,date|DESC,id|DESC",
                            "sType": "0", "ajaxKeys": kw,
                        }
                        r = c.post("https://www.ncpssd.org/searchHandler/search",
                                   data=payload,
                                   headers={"Referer": "https://www.ncpssd.org/Literature/articlelist"})
                        if r.status_code != 200:
                            continue
                        for row in ((r.json().get("data") or {}).get("rows") or [])[:8]:
                            t = row.get("title") or ""
                            if not t:
                                continue
                            yrs = str(row.get("years") or "").strip()
                            did = row.get("data_id") or row.get("id") or ""
                            out.append(mk({
                                "authors": [x.strip() for x in
                                            re.split(r"[;；]", row.get("creator") or "")
                                            if x.strip()],
                                "year": int(yrs) if yrs.isdigit() else None,
                                "journal": row.get("cbw_name") or "",
                                "abstract": (row.get("remark") or "")[:300],
                                # 详情页 articleinfo 长期故障，改用稳定的站内检索结果页
                                "url": build_ncpssd_search_url(t),
                                "source": "国家哲学社会科学文献中心",
                            }, t))
            except Exception as e:
                LOGGER.debug("related ncpssd failed: %s", e)
            return out

        # ---- 文津：全部字段检索 ----
        def from_wenjin() -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            try:
                with httpx.Client(headers={"User-Agent": ua}, timeout=20,
                                  follow_redirects=True) as c:
                    c.get("http://find.nlc.cn/")
                    for kw in kws[:3]:
                        params = {
                            "query": kw, "secQuery": "", "actualQuery": kw,
                            "searchType": "2", "docType": "全部", "isGroup": "isGroup",
                            "targetFieldLog": "全部字段", "orderBy": "RELATIVE",
                            "fromHome": "true",
                        }
                        r = c.get("http://find.nlc.cn/search/doSearch", params=params)
                        if r.status_code != 200:
                            continue
                        for chunk in re.split(r'<div class="article_item">', r.text)[1:][:8]:
                            tm = re.search(
                                r'<a\s+id="(-?\d+)"\s+isTitle="true"[^>]*>(.*?)</a>',
                                chunk, re.S)
                            if not tm:
                                continue
                            t = clean(tm.group(2))
                            fields: Dict[str, str] = {}
                            for lab, val in re.findall(
                                    r'<div class="book_type">\s*([^：<]+)：(.*?)</div>',
                                    chunk, re.S):
                                fields[lab.strip()] = clean(val)
                            ym = re.search(r"(?:19|20)\d{2}", fields.get("出版年份", ""))
                            am = re.search(
                                r"makeDetailUrl\(\s*this,\s*'([^']*)',\s*'(-?\d+)',\s*'([^']*)'",
                                chunk)
                            ds = am.group(3) if am else ""
                            out.append(mk({
                                "authors": [x.strip() for x in
                                            re.split(r"[;；,，]", fields.get("著者", ""))
                                            if x.strip()],
                                "year": int(ym.group(0)) if ym else None,
                                "journal": fields.get("来源", ""),
                                # showDocDetails 详情页依赖会话、直接访问会跳回首页，改用稳定检索页
                                "url": build_wenjin_search_url(t),
                                "source": "国家图书馆文津搜索",
                            }, t))
            except Exception as e:
                LOGGER.debug("related wenjin failed: %s", e)
            return out

        # ---- NSTL：题名检索，限流（302）即整体跳过 ----
        def from_nstl() -> List[Dict[str, Any]]:
            out: List[Dict[str, Any]] = []
            list_url = ("https://www.nstl.gov.cn/api/service/nstl/web/execute"
                        "?target=nstl4.search4&function=paper/pc/list/pl")
            types = ["JournalPaper", "ProceedingsPaper", "DegreePaper", "Book", "Report"]

            def fld(rec: Dict[str, Any], name: str):
                for f in rec.get("f", []):
                    if f.get("f") == name:
                        return f.get("v")
                return None

            def scalar(v):
                if isinstance(v, list):
                    return v[0] if v else ""
                return v if v else ""

            try:
                with httpx.Client(headers={"User-Agent": ua}, timeout=12,
                                  follow_redirects=False) as c:
                    h0 = c.get("https://www.nstl.gov.cn/")
                    if h0.status_code in (301, 302, 303, 307, 308):
                        loc = h0.headers.get("location", "")
                        if loc:
                            c.get(loc if loc.startswith("http")
                                  else "https://www.nstl.gov.cn" + loc)
                    for kw in kws[:2]:
                        query = {
                            "c": 10, "st": "0", "f": [], "p": "",
                            "q": [{"k": "tit", "v": kw, "e": 1, "o": "AND", "a": 0}],
                            "op": "AND", "s": ["nstl"], "t": types,
                        }
                        payload = {
                            "query": json.dumps(query, ensure_ascii=False),
                            "webDisplayId": "11", "sl": "1",
                            "searchWordId": "s", "searchId": "s",
                            "facetRelation": "[]", "pageSize": "8", "pageNumber": "1",
                        }
                        r = c.post(list_url, data=payload,
                                   headers={"Referer": "https://www.nstl.gov.cn/search.html"})
                        if r.status_code in (301, 302, 303, 307, 308):
                            break  # 限流，NSTL 整体跳过
                        if r.status_code != 200:
                            continue
                        j = r.json() or {}
                        if str(j.get("code")) != "0":
                            continue
                        for rec in (j.get("data") or [])[:8]:
                            t = re.sub(r"</?em>", "", scalar(fld(rec, "tit")))
                            if not t:
                                continue
                            authors = []
                            for a in (fld(rec, "hasAut") or []):
                                n = scalar(a.get("v") if isinstance(a, dict) else a)
                                if n:
                                    authors.append(n)
                            yv = scalar(fld(rec, "yea"))
                            out.append(mk({
                                "authors": authors,
                                "year": int(yv) if str(yv).isdigit() else None,
                                "journal": scalar(fld(rec, "hasSo")),
                                "abstract": re.sub(r"</?em>", "",
                                                   scalar(fld(rec, "abs")))[:300],
                                "doi": scalar(fld(rec, "doi")),
                                "url": f"https://www.nstl.gov.cn/search.html?q={kw}",
                                "source": "国家科技图书文献中心",
                            }, t))
            except Exception as e:
                LOGGER.debug("related nstl failed: %s", e)
            return out

        with ThreadPoolExecutor(max_workers=3) as pool:
            f1 = pool.submit(from_ncpssd)
            f2 = pool.submit(from_wenjin)
            f3 = pool.submit(from_nstl)
            cand = f1.result() + f2.result() + f3.result()

        # 按标题去重（保留覆盖度更高的一条），再按覆盖度降序
        ded: Dict[str, Dict[str, Any]] = {}
        for p in cand:
            key = norm(p.get("title", ""))
            if not key:
                continue
            if key not in ded or p.get("_cov", 0) > ded[key].get("_cov", 0):
                ded[key] = p
        items = sorted(ded.values(), key=lambda x: (-x.get("_cov", 0), x.get("source", "")))
        for p in items:
            p.pop("_cov", None)
        return items[:limit]

    def search_ncpssd_direct(self, title: str) -> List[Dict[str, Any]]:
        """国家哲学社会科学文献中心（NCPSSD）官方检索接口直连。

        免费、无需 API key：先访问首页取会话 cookie，再 POST /searchHandler/search。
        先清理标题（去末尾类型标记、去中文字符间 OCR 空格），完整标题零结果时降级
        用核心标题（破折号/冒号前），并对返回标题做相似度校验，避免“主题相近但非同一篇”。
        对中文社科期刊文章命中率高；只取题录元数据，不抓取付费全文。
        """
        if not title:
            return []
        if _g_time.time() < _NCPSSD_STATE["disabled_until"]:
            return []  # NCPSSD 整站不可达熔断中，直接走 Tavily / 其他源

        import httpx

        def _clean_title(t: str) -> str:
            t = t[:90]
            # 去末尾文献类型标记 [J] [M] [D] [C] [N] 等
            t = re.sub(r"\s*\[[JDMCRENSP]{1,2}\]\s*$", "", t)
            # 去中文字符间的 OCR 空格（如 “相 结合”“理论 与实践”）
            t = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", t)
            # OCR 把破折号/冒号识别为 ? 或 .?（“之间.?多任务”“创新?—基层”），归一化为主副标题分隔
            t = re.sub(r"[.．。]?\s*[?？]\s*[—–\-]*", "——", t)
            t = re.sub(r"\s{2,}", " ", t)
            return t.strip()

        full = _clean_title(title)
        if not full:
            return []
        core = re.split(r"[—–\-:：]", full)[0].strip()
        # 检索变体：完整标题优先，零结果时降级核心标题
        variants: List[str] = []
        for v in (full, core):
            if v and v not in variants:
                variants.append(v)

        def norm(t: str) -> str:
            # 主副标题分隔符统一截断：破折号/中英文冒号/问号（OCR 可能把冒号识别成 ? 或 .?）
            t = re.split(r"[\-_–—|:：?？.．【\u3014]", t or "")[0]
            return re.sub(r"[\s《》<>「」\"'.,:;·（）()\[\]，。、？?！!]", "", t)

        def tsim(a: str, b: str) -> float:
            ca, cb = norm(a), norm(b)
            if not ca or not cb:
                return 0.0
            return SequenceMatcher(None, ca, cb).ratio()

        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
        import time as _time

        def _one_attempt(variant: str):
            """一次完整会话（首页取 cookie + 检索 + 解析），返回命中列表。

            每次用全新 client：免费接口由多个检索节点提供，同节点偶发返回不完整
            结果集，换新会话更可能命中正确节点。
            """
            hits: List[Dict[str, Any]] = []
            try:
                with httpx.Client(headers={"User-Agent": ua}, timeout=6,
                                  follow_redirects=True) as client:
                    # 先访问首页取会话 cookie（否则被云防护 WAF 拦截）
                    home = client.get("https://www.ncpssd.org/index.aspx")
                    if home.status_code == 200:
                        _NCPSSD_STATE["fails"] = 0  # 站点可达，重置失败计数
                    # 题名检索：IKTE 中文题名 / IKPYTE 拼音题名 / IKET 英文题名
                    expr = (f'(IKTE="{variant}" OR IKPYTE="{variant}" '
                            f'OR IKET="{variant}")')
                    payload = {
                        "search": expr,
                        "pageNum": "1",
                        "pageSize": "5",
                        "sort": "synUpdateType|DESC,date|DESC,id|DESC",
                        "sType": "0",
                        "ajaxKeys": variant,
                        "customShowCondition": f'题名="{variant}"',
                    }
                    resp = client.post(
                        "https://www.ncpssd.org/searchHandler/search",
                        data=payload,
                        headers={"Referer": "https://www.ncpssd.org/Literature/articlelist"},
                    )
                    if resp.status_code != 200:
                        return hits
                    data = (resp.json() or {}).get("data") or {}
                    for row in (data.get("rows") or [])[:5]:
                        hit_title = row.get("title") or ""
                        # 始终与完整标题比对，避免核心标题短词引入主题相近的误配
                        ts = tsim(full, hit_title)
                        if ts < 0.6:
                            continue
                        data_id = row.get("data_id") or row.get("id") or ""
                        # 文献详情页 articleinfo 长期故障（HTTP200 但正文为“内部服务器错误”），
                        # 统一改用稳定的站内检索结果页，供用户在结果列表中定位核对该文献。
                        source_url = build_ncpssd_search_url(hit_title)
                        score = round(min(0.95, 0.6 + 0.35 * ts), 3)
                        source = (
                            f"《{row.get('cbw_name') or ''}》{row.get('years') or ''}年"
                            + (f"第{row.get('num')}期" if row.get("num") else "")
                            + (f"{row.get('beginpage')}-{row.get('endpage')}页"
                               if row.get("beginpage") else "")
                        )
                        authors = [x.strip() for x in
                                   re.split(r"[;；]", (row.get("creator") or "")) if x.strip()]
                        hits.append({
                            "_id": data_id,
                            "provider": "ncpssd_direct",
                            "provider_name": "国家哲学社会科学文献中心",
                            "found": True,
                            "match_score": score,
                            "title": hit_title,
                            "source_url": source_url,
                            "snippet": (row.get("remark") or "")[:200],
                            "title_similarity": round(ts, 3),
                            "match_reason": f"国家哲社文献中心官方库检索到题名（相似度{ts:.0%}，{source}）",
                            "authors": authors,
                            "year": row.get("years"),
                            "journal": row.get("cbw_name"),
                        })
            except Exception as e:
                if isinstance(e, (httpx.TimeoutException, httpx.TransportError)):
                    # 站点不可达（超时/连接错误）：累加并在达到阈值后全局熔断，
                    # 避免每条中文文献都在 NCPSSD 上空等多个变体×重试。
                    _NCPSSD_STATE["fails"] += 1
                    if (_NCPSSD_STATE["fails"] >= _NCPSSD_FAIL_THRESHOLD
                            and _NCPSSD_STATE["disabled_until"] < _g_time.time()):
                        _NCPSSD_STATE["disabled_until"] = _g_time.time() + _NCPSSD_DISABLE_SECONDS
                        LOGGER.warning(
                            "NCPSSD 连续 %d 次会话失败（站点不可达），全局熔断 %d 秒，改由 Tavily 兜底",
                            _NCPSSD_STATE["fails"], _NCPSSD_DISABLE_SECONDS)
                LOGGER.debug("NCPSSD attempt error: %s", e)
            return hits

        out: List[Dict[str, Any]] = []
        seen_ids = set()
        _ncp_t0 = _g_time.time()
        _NCP_BUDGET = 8.0  # 单题 NCPSSD 总预算（秒），熔断尚未触发前也不允许多次空等
        for variant in variants:
            if _g_time.time() - _ncp_t0 > _NCP_BUDGET or _g_time.time() < _NCPSSD_STATE["disabled_until"]:
                break
            for attempt in range(2):  # 重试 3→2，配合短超时
                if _g_time.time() - _ncp_t0 > _NCP_BUDGET or _g_time.time() < _NCPSSD_STATE["disabled_until"]:
                    break
                hits = _one_attempt(variant)
                good = [h for h in hits if h.get("title_similarity", 0) >= 0.6]
                if good:
                    for h in good:
                        did = h.get("_id") or h.get("title")
                        if did in seen_ids:
                            continue
                        seen_ids.add(did)
                        h.pop("_id", None)
                        out.append(h)
                    break
                # 该会话未返回目标文献，退避后换新会话重试（仅最后一次前等待）
                if attempt < 1:
                    _time.sleep(0.6)
        return out

    def search_nstl_direct(self, title: str) -> List[Dict[str, Any]]:
        """国家科技图书文献中心（NSTL）官方检索接口直连。

        免费、无需 API key：先访问首页取会话 cookie，再 POST
        /api/service/nstl/web/execute?target=nstl4.search4&function=paper/pc/list/pl。
        覆盖科技/医学/工程类期刊、学位论文、会议论文、图书、报告、标准，与 NCPSSD
        （人文社科）互补。searchWordId/searchId 仅用于检索日志，服务端不严格校验。
        先清理标题、完整标题零结果时降级核心标题，并对返回标题做相似度校验。
        """
        if not title:
            return []

        # 全局熔断：NSTL 站点持续限流（302 与查询无关）时，本周期内直接跳过，
        # 由 NCPSSD/文津兜底，避免每条文献都在限流上空耗两次会话。
        global _NSTL_RL_COUNT, _NSTL_DISABLED_UNTIL
        if _g_time.time() < _NSTL_DISABLED_UNTIL:
            return []

        import httpx

        def _clean_title(t: str) -> str:
            t = t[:90]
            # 去末尾文献类型标记 [J] [M] [D] [C] [N] 等
            t = re.sub(r"\s*\[[JDMCRENSP]{1,2}\]\s*$", "", t)
            # 去中文字符间的 OCR 空格
            t = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", t)
            # OCR 把破折号/冒号识别为 ? 或 .?，归一化为主副标题分隔
            t = re.sub(r"[.．。]?\s*[?？]\s*[—–\-]*", "——", t)
            t = re.sub(r"\s{2,}", " ", t)
            return t.strip()

        full = _clean_title(title)
        if not full:
            return []
        core = re.split(r"[—–\-:：]", full)[0].strip()
        variants: List[str] = []
        for v in (full, core):
            if v and v not in variants:
                variants.append(v)

        def norm(t: str) -> str:
            # 主副标题分隔符统一截断：破折号/中英文冒号/问号（OCR 可能把冒号识别成 ? 或 .?）
            t = re.split(r"[\-_–—|:：?？.．【\u3014]", t or "")[0]
            return re.sub(r"[\s《》<>「」\"'.,:;·（）()\[\]，。、？?！!]", "", t)

        def tsim(a: str, b: str) -> float:
            ca, cb = norm(a), norm(b)
            if not ca or not cb:
                return 0.0
            return SequenceMatcher(None, ca, cb).ratio()

        def field(rec: List[Dict[str, Any]], name: str) -> Any:
            for f in rec:
                if f.get("f") == name:
                    return f.get("v")
            return None

        def scalar(v: Any) -> str:
            if isinstance(v, list):
                return v[0] if v else ""
            return v if v is not None else ""

        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
        list_url = ("https://www.nstl.gov.cn/api/service/nstl/web/execute"
                    "?target=nstl4.search4&function=paper/pc/list/pl")
        types = ["JournalPaper", "ProceedingsPaper", "DegreePaper", "Book",
                 "Report", "StandardLiterature", "CorpusCompile", "Survey", "Patent"]
        import time as _time

        def _one_attempt(variant: str):
            """一次完整会话（首页取 cookie + 检索 + 解析），返回 (命中列表, 是否限流)。"""
            hits: List[Dict[str, Any]] = []
            rate_limited = False
            try:
                with httpx.Client(headers={"User-Agent": ua}, timeout=15,
                                  follow_redirects=False) as client:
                    # 先访问首页取会话 cookie（首页可能 302，手动跟随一次）
                    h0 = client.get("https://www.nstl.gov.cn/")
                    if h0.status_code in (301, 302, 303, 307, 308):
                        loc = h0.headers.get("location", "")
                        if loc:
                            client.get(loc if loc.startswith("http")
                                       else "https://www.nstl.gov.cn" + loc)
                    query = {
                        "c": 10, "st": "0", "f": [], "p": "",
                        "q": [{"k": "tit", "v": variant, "e": 1, "o": "AND", "a": 0}],
                        "op": "AND",
                        "s": ["nstl", "haveAbsAuK:desc", "yea:desc", "score"],
                        "t": types,
                    }
                    payload = {
                        "query": json.dumps(query, ensure_ascii=False),
                        "webDisplayId": "11", "sl": "1",
                        "searchWordId": "diagsw", "searchId": "diagsi",
                        "facetRelation": "[]", "pageSize": "10", "pageNumber": "1",
                    }
                    resp = client.post(
                        list_url, data=payload,
                        headers={"Referer": "https://www.nstl.gov.cn/search.html"},
                    )
                    # 302/307 等重定向是站点限流特征，标记给外层做更长退避
                    if resp.status_code in (301, 302, 303, 307, 308):
                        return hits, True
                    if resp.status_code != 200:
                        return hits, False
                    j = resp.json() or {}
                    if str(j.get("code")) != "0":
                        return hits, False
                    for rec in (j.get("data") or [])[:8]:
                        hit_title = re.sub(r"</?em>", "", scalar(field(rec, "tit")))
                        ts = tsim(full, hit_title)
                        if ts < 0.6:
                            continue
                        rec_id = scalar(field(rec, "id")) or hit_title
                        authors = []
                        for a in (field(rec, "hasAut") or []):
                            n = scalar(field(a, "nam"))
                            if n:
                                authors.append(n)
                        journal = ""
                        sources = field(rec, "hasSo") or []
                        if sources:
                            journal = scalar(field(sources[0], "tit"))
                        year = scalar(field(rec, "yea"))
                        vol = scalar(field(rec, "vol"))
                        iss = scalar(field(rec, "iss"))
                        start = scalar(field(rec, "stpa"))
                        pcount = scalar(field(rec, "paco"))
                        doi = scalar(field(rec, "doi"))
                        source = (f"《{journal}》" if journal else "")
                        if year:
                            source += f"{year}年"
                        if vol:
                            source += f"第{vol}卷"
                        if iss:
                            source += f"第{iss}期"
                        if start:
                            source += f"第{start}页"
                        if pcount:
                            source += f"（共{pcount}页）"
                        score = round(min(0.95, 0.6 + 0.35 * ts), 3)
                        hits.append({
                            "_id": rec_id,
                            "provider": "nstl_direct",
                            "provider_name": "国家科技图书文献中心",
                            "found": True,
                            "match_score": score,
                            "title": hit_title,
                            "source_url": (f"https://www.nstl.gov.cn/search.html?q="
                                           + variant),
                            "snippet": (scalar(field(rec, "abs")) or "")[:200],
                            "title_similarity": round(ts, 3),
                            "match_reason": f"国家科技图书文献中心官方库检索到（相似度{ts:.0%}，{source}）",
                            "authors": authors,
                            "year": year,
                            "journal": journal,
                            "doi": doi,
                            "doc_type": scalar(field(rec, "type")),
                        })
            except Exception as e:
                LOGGER.debug("NSTL attempt error: %s", e)
            return hits, rate_limited

        out: List[Dict[str, Any]] = []
        seen_ids = set()
        consecutive_rl = 0  # 跨 variant/attempt 的连续限流计数
        for variant in variants:
            if consecutive_rl >= 2 or _g_time.time() < _NSTL_DISABLED_UNTIL:
                # 站点持续限流（302 是全局限流，与查询无关）或已触发全局熔断，放弃 NSTL，
                # 由 NCPSSD / 文津兜底，避免在限流上空耗。
                break
            for attempt in range(2):
                hits, rate_limited = _one_attempt(variant)
                good = [h for h in hits if h.get("title_similarity", 0) >= 0.6]
                if good:
                    for h in good:
                        did = h.get("_id") or h.get("title")
                        if did in seen_ids:
                            continue
                        seen_ids.add(did)
                        h.pop("_id", None)
                        out.append(h)
                    consecutive_rl = 0
                    break
                if rate_limited:
                    consecutive_rl += 1
                    # 跨文献的全局熔断计数：NSTL 持续 302 时整体熔断一段时间
                    _NSTL_RL_COUNT += 1
                    if _NSTL_RL_COUNT >= _NSTL_RL_THRESHOLD:
                        _NSTL_DISABLED_UNTIL = _g_time.time() + _NSTL_DISABLE_SECONDS
                        LOGGER.warning(
                            "NSTL 连续 %d 次限流，全局熔断 %d 秒（改由 NCPSSD/文津兜底）",
                            _NSTL_RL_COUNT, _NSTL_DISABLE_SECONDS,
                        )
                        break
                    if consecutive_rl >= 2:
                        break
                    _time.sleep(2.0)  # 给服务端恢复时间
                else:
                    consecutive_rl = 0
                    _NSTL_RL_COUNT = 0  # 正常响应（200），重置全局计数
                    if attempt < 1:
                        _time.sleep(0.7)
        return out

    def search_wenjin_direct(self, title: str) -> List[Dict[str, Any]]:
        """国家图书馆“文津搜索”（find.nlc.cn）官方检索直连。

        免费、无需 API key：GET /search/doSearch，服务端渲染。以国家图书馆馆藏中文
        图书为核心（可补 NCPSSD/NSTL 的图书盲区），并聚合维普/万方/知网的期刊元数据。
        文津默认全部字段检索，结果可能主题相关但非同一篇，故对返回标题做严格相似度校验。
        完整标题零结果时降级核心标题（破折号/冒号前）。
        """
        if not title:
            return []

        import httpx

        def _clean_title(t: str) -> str:
            t = t[:90]
            t = re.sub(r"\s*\[[JDMCRENSP]{1,2}\]\s*$", "", t)
            t = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", t)
            # OCR 把破折号/冒号识别为 ? 或 .?（“之间.?多任务”“创新?—基层”），归一化为主副标题分隔
            t = re.sub(r"[.．。]?\s*[?？]\s*[—–\-]*", "——", t)
            t = re.sub(r"\s{2,}", " ", t)
            return t.strip()

        full = _clean_title(title)
        if not full:
            return []
        core = re.split(r"[—–\-:：]", full)[0].strip()
        variants: List[str] = []
        for v in (full, core):
            if v and v not in variants:
                variants.append(v)

        def norm(t: str) -> str:
            # 主副标题分隔符统一截断：破折号/中英文冒号/问号（OCR 可能把冒号识别成 ? 或 .?）
            t = re.split(r"[\-_–—|:：?？.．【\u3014]", t or "")[0]
            return re.sub(r"[\s《》<>「」\"'.,:;·（）()\[\]，。、？?！!]", "", t)

        def tsim(a: str, b: str) -> float:
            ca, cb = norm(a), norm(b)
            if not ca or not cb:
                return 0.0
            return SequenceMatcher(None, ca, cb).ratio()

        def clean(s: str) -> str:
            s = re.sub(r"<[^>]+>", " ", s)
            return re.sub(r"\s+", " ", s).strip()

        ua = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
              "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")
        import time as _time
        _t_start = _time.monotonic()
        _WENJIN_BUDGET = 12.0  # 文津整题总预算（秒），超时即返回已有结果，避免拖慢整批检测

        def _one_attempt(variant: str):
            """一次完整会话（首页建立 cookie + doSearch + 解析），返回命中列表。

            文津由多个检索节点提供，同查询偶发只返回不完整结果集（不含目标），
            故不能只看是否含 article_item，必须解析出与目标高相似的条目才算命中。
            """
            hits: List[Dict[str, Any]] = []
            try:
                with httpx.Client(headers={"User-Agent": ua}, timeout=8,
                                  follow_redirects=True) as client:
                    # 先访问首页建立会话 cookie
                    client.get("http://find.nlc.cn/")
                    params = {
                        "query": variant, "secQuery": "", "actualQuery": variant,
                        "searchType": "2", "docType": "全部", "isGroup": "isGroup",
                        "targetFieldLog": "全部字段", "orderBy": "RELATIVE", "fromHome": "true",
                    }
                    resp = client.get("http://find.nlc.cn/search/doSearch", params=params)
                    if resp.status_code != 200:
                        return hits
                    html = resp.text
                    chunks = re.split(r'<div class="article_item">', html)[1:]
                    for chunk in chunks[:10]:
                        am = re.search(
                            r"makeDetailUrl\(\s*this,\s*'([^']*)',\s*'(-?\d+)',\s*'([^']*)'",
                            chunk)
                        tm = re.search(
                            r'<a\s+id="(-?\d+)"\s+isTitle="true"[^>]*>(.*?)</a>',
                            chunk, re.S)
                        if not tm:
                            continue
                        doc_id = tm.group(1)
                        hit_title = clean(tm.group(2))
                        ts = tsim(full, hit_title)
                        if ts < 0.6:
                            continue
                        fields = {}
                        for lab, val in re.findall(
                                r'<div class="book_type">\s*([^：<]+)：(.*?)</div>',
                                chunk, re.S):
                            fields[lab.strip()] = clean(val)
                        doc_type = fields.get("文献类型", "")
                        authors = [x.strip() for x in
                                   re.split(r"[;；,，]", fields.get("著者", "")) if x.strip()]
                        year_raw = fields.get("出版年份", "")
                        ym = re.search(r"(?:19|20)\d{2}", year_raw)
                        year = ym.group(0) if ym else None
                        journal = fields.get("来源", "")
                        pm = re.search(r"出版社\s*([^\s,，]+)", year_raw)
                        publisher = pm.group(1) if pm else ""
                        data_source = am.group(3) if am else ""
                        # showDocDetails 详情页依赖会话、直接访问会跳回首页，改用稳定检索页
                        source_url = build_wenjin_search_url(hit_title)
                        score = round(min(0.95, 0.6 + 0.35 * ts), 3)
                        where = (f"《{journal}》" if journal else
                                 (publisher + "出版社" if publisher else ""))
                        hits.append({
                            "_id": doc_id,
                            "provider": "wenjin_direct",
                            "provider_name": "国家图书馆文津搜索",
                            "found": True,
                            "match_score": score,
                            "title": hit_title,
                            "source_url": source_url,
                            "snippet": "",
                            "title_similarity": round(ts, 3),
                            "match_reason": (f"国家图书馆文津搜索检索到{doc_type}（相似度"
                                             f"{ts:.0%}，{where}{year or ''}）"),
                            "authors": authors,
                            "year": year,
                            "journal": journal or publisher,
                            "doc_type": doc_type,
                        })
            except Exception as e:
                LOGGER.debug("Wenjin attempt error: %s", e)
            return hits

        out: List[Dict[str, Any]] = []
        seen_ids = set()
        for variant in variants:
            if _time.monotonic() - _t_start > _WENJIN_BUDGET:
                break  # 超出文津总预算，停止后续变体/重试
            high_hit = False
            # 每个变体最多 2 次会话重试（原 3 次），压低文津长尾耗时
            for attempt in range(2):
                if _time.monotonic() - _t_start > _WENJIN_BUDGET:
                    break
                hits = _one_attempt(variant)
                good = [h for h in hits if h.get("title_similarity", 0) >= 0.6]
                if good:
                    for h in good:
                        did = h.get("_id")
                        if did in seen_ids:
                            continue
                        seen_ids.add(did)
                        h.pop("_id", None)
                        out.append(h)
                    if any(h.get("title_similarity", 0) >= 0.85 for h in good):
                        high_hit = True
                    break
                # 该节点未返回目标文献，退避后换新会话重试
                if attempt < 1:
                    _time.sleep(0.6)
            # 完整标题已高置信命中，无需再降级搜核心标题变体
            if high_hit:
                break
        return out

    def _serper_site_search(self, title: str, author: str = "") -> List[Dict[str, Any]]:
        """通过 Serper 在权威中文学术库站内检索，按真实标题相似度打分。

        检索国家哲社文献中心、知网、万方、维普；查询用引号精确短语，
        仅采信返回标题与目标标题高度一致的结果，避免“主题相近但非同一篇”的误配。
        需配置 SERPER_API_KEY（serper.dev，注册即送免费额度）。
        """
        if self._serper_dead or not (self.serper_key and title):
            return []

        import http.client

        sites: List[tuple] = [
            ("ncpssd", "国家哲学社会科学文献中心", "site:ncpssd.org"),
            ("ncpssd_cn", "国家哲学社会科学文献中心", "site:ncpssd.cn"),
            # 百度学术对中文期刊/学位论文收录最广，优先检索
            ("baidu_scholar", "百度学术", "site:xueshu.baidu.com"),
        ]
        if os.getenv("CNKI_SNIPPET_SEARCH_ENABLED", "true").lower() == "true":
            sites.append(("cnki", "中国知网", "site:cnki.net"))
        sites.append(("wanfang", "万方数据", "site:wanfangdata.com.cn"))
        if os.getenv("VIP_SNIPPET_SEARCH_ENABLED", "true").lower() == "true":
            sites.append(("cqvip", "维普中文期刊", "site:cqvip.com"))

        # 清理 OCR 噪声：去类型标记、去中文间空格、.? 归一化为主副标题分隔
        _t = re.sub(r"\s*\[[JDMCRENSP]{1,2}\]\s*$", "", title[:90])
        _t = re.sub(r"(?<=[\u4e00-\u9fff])\s+(?=[\u4e00-\u9fff])", "", _t)
        _t = re.sub(r"[.．。]?\s*[?？]\s*[—–\-]*", "——", _t)
        _t = re.sub(r"\s{2,}", " ", _t).strip()
        title_short = _t
        # 核心主标题（在破折号/冒号/问号处截断）——OCR 噪声最少、最独特
        title_core = re.split(r"[—–\-:：?？]", _t)[0].strip()[:40]
        # 谷歌查询用：标点归一化为空格，避免精确短语被标点/破折号差异卡掉
        title_google = re.sub(r"[—–\-:：?？.．，。、；;]+", " ", title_short)
        title_google = re.sub(r"\s+", " ", title_google).strip()
        author_short = author[:20] if author else ""

        def clean(t: str) -> str:
            # 搜索结果标题常带 “- 中国知网”“_万方数据” 等站点尾巴；并在主副标题处统一截断
            t = re.split(r"[\-_–—|:：?？.．【\u3014]", t or "")[0]
            return re.sub(r"[\s《》<>「」\"'.,:;·（）()\[\]，。、？?！!]", "", t)

        def tsim(a: str, b: str) -> float:
            ca, cb = clean(a), clean(b)
            if not ca or not cb:
                return 0.0
            return SequenceMatcher(None, ca, cb).ratio()

        def _post(query):
            """发一次 Serper 查询，返回 (http_status, organic_list)。
            非 200（额度不足/鉴权失败/限流）时把原因记到 self.last_serper_error，
            让上层能向用户解释“联网核验为何为 0”，而不是静默吞掉。"""
            try:
                conn = http.client.HTTPSConnection("google.serper.dev", timeout=8)
                payload = json.dumps({"q": query[:300], "gl": "cn", "hl": "zh-cn"})
                headers = {"X-API-KEY": self.serper_key, "Content-Type": "application/json"}
                conn.request("POST", "/search", payload, headers)
                resp = conn.getresponse()
                raw = resp.read().decode("utf-8", "replace")
                status = resp.status
                conn.close()
                if status != 200:
                    try:
                        msg = json.loads(raw).get("message", raw)[:120]
                    except Exception:
                        msg = raw[:120]
                    self.last_serper_error = f"Serper HTTP {status}: {msg}"
                    # 400 欠费、401/403 鉴权失败为永久错误 → 熔断，本进程不再调用
                    if status in (400, 401, 403):
                        self._serper_dead = True
                    return status, []
                return 200, json.loads(raw).get("organic", [])
            except Exception as e:
                self.last_serper_error = f"Serper 请求异常: {e}"
                return -1, []

        def _one_site(site_tuple):
            provider_id, provider_name, site_prefix = site_tuple
            out: List[Dict[str, Any]] = []
            # 第一轮：主标题精确短语（最干净、最独特，避开 OCR 副标题噪声）
            queries = []
            if title_core:
                queries.append(f'{site_prefix} "{title_core}"')
            # 第二轮：完整标题（标点已归一化为空格）精确短语
            if title_google and title_google != title_core:
                queries.append(f'{site_prefix} "{title_google}"')
            # 第三轮：主标题不加引号（精确短语零结果时的降级，主标题需足够长以免误配）
            if title_core and len(title_core) >= 8:
                queries.append(f"{site_prefix} {title_core}")
            organic: List[Dict[str, Any]] = []
            for q in queries:
                _, organic = _post(q)
                # 一旦出现高相似结果即停止，避免多余请求消耗免费额度
                if any(tsim(title, it.get("title", "") or "") >= 0.45 for it in organic[:3]):
                    break
            for item in organic[:3]:
                hit_title = item.get("title", "") or ""
                link = item.get("link", "") or ""
                ts = tsim(title, hit_title)
                if ts < 0.45:  # 引号精确检索下仍要求标题高度一致
                    continue
                score = round(min(0.95, 0.55 + 0.40 * ts), 3)  # 0.45→0.73, 1.0→0.95
                out.append({
                    "provider": provider_id,
                    "provider_name": provider_name,
                    "found": True,
                    "match_score": score,
                    "title": hit_title,
                    "source_url": link,
                    "snippet": item.get("snippet", ""),
                    "title_similarity": round(ts, 3),
                    "match_reason": f"{provider_name}站内检索到高度一致题名（标题相似度{ts:.0%}）",
                    "_key": link or hit_title,
                })
            return out

        # 各站点并发检索，避免串行累积超时（中文文献较多时，单条最坏延迟由 ~5×8s 降到 ~12s）
        from concurrent.futures import ThreadPoolExecutor, as_completed, TimeoutError as FuturesTimeout
        candidates: List[Dict[str, Any]] = []
        pool = ThreadPoolExecutor(max_workers=max(1, len(sites)))
        try:
            futures = [pool.submit(_one_site, s) for s in sites]
            for fut in as_completed(futures, timeout=12):
                try:
                    candidates.extend(fut.result(timeout=1))
                except Exception:
                    pass
        except FuturesTimeout:
            pass  # 个别站点超时：保留已完成站点的结果
        finally:
            pool.shutdown(wait=False)

        results: List[Dict[str, Any]] = []
        seen = set()
        for r in candidates:
            key = r.pop("_key", "")
            if not key or key in seen:
                continue
            seen.add(key)
            results.append(r)
        results.sort(key=lambda r: r.get("match_score", 0), reverse=True)
        return results

    def build_detailed_provider_trace(self, ref: Dict[str, Any],
                                      local_results: List[Dict[str, Any]],
                                      api_results: List[Dict[str, Any]],
                                      chinese_results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """构建详细的 provider_trace"""
        trace = []

        # Local DB
        trace.append({
            "provider": "local_public_admin_db",
            "called": True,
            "status": "matched" if any(r.get("match_score", 0) > 0.5 for r in local_results) else "no_match",
            "candidate_count": len(local_results),
            "top_candidates": [
                {"title": r.get("title", "")[:60], "match_score": r.get("match_score", 0)}
                for r in local_results[:2]
            ],
            "error": None,
        })

        # Chinese social science search（国家哲社/百度学术/知网/万方/维普 站内检索）
        zh_web = {"ncpssd", "ncpssd_cn", "baidu_scholar", "cnki", "wanfang", "cqvip"}
        zh_hits = [r for r in chinese_results if r.get("provider") in zh_web]
        if zh_hits:
            zh_status = "matched"
            zh_error = None
        elif self.last_serper_error:
            zh_status = "error"
            zh_error = self.last_serper_error
        elif self.serper_key:
            zh_status = "no_match"
            zh_error = None
        else:
            zh_status = "not_configured"
            zh_error = "SERPER_API_KEY not configured"
        trace.append({
            "provider": "chinese_social_science",
            "called": bool(self.serper_key),
            "status": zh_status,
            "candidate_count": len(zh_hits),
            "top_candidates": [
                {"title": r.get("title", "")[:60], "source": r.get("provider", "")}
                for r in zh_hits[:2]
            ],
            "error": zh_error,
        })

        # International sources
        for provider in ["crossref", "openalex", "semantic_scholar"]:
            norm = provider.replace("_", "")
            provider_results = [
                r for r in api_results
                if (r.get("provider", "") or "").lower().replace("_", "") == norm
            ]
            best = max(provider_results, key=lambda r: r.get("score", r.get("match_score", 0)), default=None)
            trace.append({
                "provider": provider,
                "called": True,
                "status": "matched" if best and best.get("score", best.get("match_score", 0)) >= 0.75 else "no_match",
                "candidate_count": len(provider_results),
                "top_candidates": [
                    {
                        "title": (r.get("title") or r.get("matched_title", ""))[:60],
                        "match_score": r.get("match_score", r.get("score", 0)),
                        "url": r.get("url", ""),
                    }
                    for r in provider_results[:2]
                ],
                "error": None,
            })

        return trace

    def format_reference_status(self, status: str) -> str:
        """将后端状态码转为前端展示中文"""
        mapping = {
            "verified": "已核验",
            "likely_real": "较可能真实",
            "likely_real_with_mismatch": "字段不一致",
            "insufficient_open_metadata": "格式完整但开放元数据不足",
            "not_found": "未检索到",
            "suspicious": "疑似异常",
            "parse_failed": "解析失败",
            "check_failed": "校验异常",
        }
        return mapping.get(status, status)

    def compute_format_score(self, parsed: Dict[str, Any]) -> float:
        """计算参考文献格式完整度（0-1）"""
        score = 0.0
        if parsed.get("title") and len(parsed["title"]) > 5: score += 0.30
        if parsed.get("authors") and len(parsed["authors"]) > 0: score += 0.25
        if parsed.get("year") and 1900 < parsed["year"] < 2030: score += 0.15
        if parsed.get("journal") or parsed.get("publisher"): score += 0.15
        if parsed.get("doi") or parsed.get("url"): score += 0.10
        if parsed.get("volume") or parsed.get("pages"): score += 0.05
        return round(min(1.0, score), 2)


# Global instance
public_admin_academic_service = PublicAdminAcademicService()
