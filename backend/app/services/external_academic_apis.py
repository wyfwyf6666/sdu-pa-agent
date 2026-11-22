"""外部学术API客户端封装

封装 Crossref、OpenAlex、Semantic Scholar、Unpaywall 等开放学术API。
特性：超时控制、速率限制、重试机制、结果缓存、统一返回格式。
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from typing import Any, Dict, List, Optional
from urllib.parse import quote

import httpx

LOGGER = logging.getLogger(__name__)

DEFAULT_TIMEOUT = float(os.getenv("ACADEMIC_CHECK_TIMEOUT_SECONDS", "8"))
CACHE_TTL_HOURS = int(os.getenv("ACADEMIC_CHECK_CACHE_TTL_HOURS", "24"))


# =============================================================================
# 缓存
# =============================================================================

class SimpleCache:
    """简单内存缓存"""

    def __init__(self, ttl_hours: int = CACHE_TTL_HOURS):
        self._store: Dict[str, tuple[Any, float]] = {}
        self.ttl = ttl_hours * 3600

    def _key(self, *args: Any) -> str:
        raw = json.dumps(args, sort_keys=True, default=str)
        return hashlib.md5(raw.encode()).hexdigest()

    def get(self, *args: Any) -> Optional[Any]:
        key = self._key(*args)
        entry = self._store.get(key)
        if entry is None:
            return None
        value, ts = entry
        if time.time() - ts > self.ttl:
            del self._store[key]
            return None
        return value

    def set(self, value: Any, *args: Any) -> None:
        key = self._key(*args)
        self._store[key] = (value, time.time())


_cache = SimpleCache()


# =============================================================================
# 速率限制器
# =============================================================================

class RateLimiter:
    """简单的令牌桶速率限制"""

    def __init__(self, calls_per_second: float = 1.0):
        self.rate = calls_per_second
        self._last_call = 0.0

    def wait(self) -> None:
        now = time.time()
        elapsed = now - self._last_call
        wait_time = max(0, 1.0 / self.rate - elapsed)
        if wait_time > 0:
            time.sleep(wait_time)
        self._last_call = time.time()


# 进程级限流熔断：label -> 熔断截止的 monotonic 时间。
# 免费匿名接口（尤其 Semantic Scholar / OpenAlex）按 IP 限流，一旦 429，短时间内对
# 后续所有文献仍会 429；若每条文献都退避重试，会把整批检测拖到几十分钟。熔断后直接
# 跳过该源，改由 Serper/Tavily 等联网兜底。
_RATE_LIMITED_UNTIL: Dict[str, float] = {}
# 匿名限流严格、配额按 IP 计的源：首次 429 即熔断（短窗口），重试几乎无意义。
_FAST_FAIL_LABELS = {"SemanticScholar", "OpenAlex"}
_FAST_FAIL_WINDOW = 180.0   # 首次 429 熔断 3 分钟
_GENERAL_CB_WINDOW = 300.0  # 其他源重试耗尽后熔断 5 分钟


def http_get_with_retry(
    client: httpx.Client,
    url: str,
    headers: Optional[Dict[str, str]] = None,
    max_retries: int = 3,
    max_wait: float = 10.0,
    label: str = "",
):
    """带 429 退避与进程级熔断的 GET。

    - 返回正常响应（含 4xx/5xx 非 429）；
    - label 处于熔断窗口内 → 立即返回 None；
    - Semantic Scholar/OpenAlex 首次 429 → 立即熔断（匿名限流不会马上恢复）；
    - 其他源 429 且 Retry-After 合理 → 短暂退避后重试；
    - 429 且 Retry-After 过大（如 OpenAlex 匿名限流返回数小时）或重试耗尽 → 熔断并返回 None。
    """
    if label and _RATE_LIMITED_UNTIL.get(label, 0.0) > time.monotonic():
        return None
    for attempt in range(max_retries + 1):
        resp = client.get(url, headers=headers or {})
        if resp.status_code == 429:
            try:
                ra = float(resp.headers.get("retry-after", "5"))
            except Exception:
                ra = 5.0
            if label in _FAST_FAIL_LABELS:
                # 匿名限流严格：首次 429 即熔断，不再对每条文献空等重试
                _RATE_LIMITED_UNTIL[label] = time.monotonic() + _FAST_FAIL_WINDOW
                LOGGER.info(
                    "%s 429 限流（Retry-After=%.0fs），熔断 %.0fs，后续文献直接走联网兜底",
                    label, ra, _FAST_FAIL_WINDOW,
                )
                return None
            if ra > max_wait * 3 or attempt >= max_retries:
                if label:
                    _RATE_LIMITED_UNTIL[label] = time.monotonic() + _GENERAL_CB_WINDOW
                LOGGER.info(
                    "%s 429 限流（Retry-After=%.0fs，第%d次），熔断 %.0fs 跳过该源",
                    label, ra, attempt + 1, _GENERAL_CB_WINDOW,
                )
                return None
            # 第二次仍 429 也熔断，避免单条文献反复退避
            if label and attempt >= 1:
                _RATE_LIMITED_UNTIL[label] = time.monotonic() + _GENERAL_CB_WINDOW
                LOGGER.info("%s 连续 429，熔断 %.0fs", label, _GENERAL_CB_WINDOW)
                return None
            time.sleep(min(ra, max_wait) + 0.5)
            continue
        return resp
    return None


# =============================================================================
# 统一返回结构
# =============================================================================

def make_api_result(
    provider: str,
    found: bool,
    title: str = "",
    authors: Optional[List[str]] = None,
    year: Optional[int] = None,
    journal: str = "",
    doi: str = "",
    url: str = "",
    raw: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    return {
        "provider": provider,
        "found": found,
        "title": title or "",
        "authors": authors or [],
        "year": year,
        "journal": journal or "",
        "doi": doi or "",
        "url": url or "",
        "raw": raw or {},
    }


# =============================================================================
# Crossref Client
# =============================================================================

class CrossrefClient:
    """Crossref API 客户端"""

    BASE_URL = "https://api.crossref.org"

    def __init__(self, mailto: str = ""):
        self.mailto = mailto or os.getenv("CROSSREF_MAILTO", "")
        self._limiter = RateLimiter(calls_per_second=1.0)
        self._client = httpx.Client(timeout=DEFAULT_TIMEOUT)

    @property
    def available(self) -> bool:
        return True  # Crossref 免费可用，无需 API key

    def _headers(self) -> Dict[str, str]:
        h = {"User-Agent": f"AcademicIntegrityChecker/1.0 (mailto:{self.mailto})"}
        return h

    def search_by_doi(self, doi: str) -> Dict[str, Any]:
        """通过 DOI 查询 Crossref"""
        doi = doi.strip()
        if not doi:
            return make_api_result("Crossref", False)

        cached = _cache.get("crossref_doi", doi)
        if cached is not None:
            return cached

        self._limiter.wait()
        try:
            url = f"{self.BASE_URL}/works/{quote(doi, safe='')}"
            resp = self._client.get(url, headers=self._headers())
            if resp.status_code == 404:
                result = make_api_result("Crossref", False, doi=doi)
                _cache.set(result, "crossref_doi", doi)
                return result
            resp.raise_for_status()
            data = resp.json()
            msg = data.get("message", {})
            authors = [
                f"{a.get('given', '')} {a.get('family', '')}".strip()
                for a in msg.get("author", [])
            ]
            title_list = msg.get("title", [])
            title = title_list[0] if title_list else ""
            year = None
            published = msg.get("published-print", {}) or msg.get("published-online", {}) or {}
            date_parts = published.get("date-parts", [[None]])[0]
            if date_parts and date_parts[0]:
                year = date_parts[0]

            journal = ""
            container = msg.get("container-title", [])
            if container:
                journal = container[0] if isinstance(container, list) else str(container)

            result = make_api_result(
                "Crossref", True,
                title=title, authors=authors, year=year,
                journal=journal, doi=msg.get("DOI", doi),
                url=msg.get("URL", ""), raw=msg,
            )
            _cache.set(result, "crossref_doi", doi)
            return result
        except Exception as e:
            LOGGER.warning("Crossref DOI search error: %s", e)
            return make_api_result("Crossref", False, doi=doi)

    def search_by_bibliographic(self, query: str) -> Dict[str, Any]:
        """通过文献信息查询（返回最佳的一条，兼容旧调用）"""
        items = self.search_by_bibliographic_list(query, rows=5)
        return items[0] if items else make_api_result("Crossref", False)

    def search_by_bibliographic_list(self, query: str, rows: int = 5) -> List[Dict[str, Any]]:
        """通过文献信息查询，返回多条候选，交由上层按标题/作者相似度挑选最佳。"""
        if not query.strip():
            return []
        cached = _cache.get("crossref_bib_list", query, rows)
        if cached is not None:
            return cached

        self._limiter.wait()
        try:
            url = f"{self.BASE_URL}/works?query.bibliographic={quote(query)}&rows={rows}"
            resp = http_get_with_retry(self._client, url, self._headers(),
                                       max_retries=2, max_wait=8, label="Crossref")
            if resp is None:
                return []
            resp.raise_for_status()
            data = resp.json()
            items = data.get("message", {}).get("items", [])
            results = [self._parse_work_item("Crossref", it) for it in items]
            results = [r for r in results if r.get("title")]
            _cache.set(results, "crossref_bib_list", query, rows)
            return results
        except Exception as e:
            LOGGER.warning("Crossref bibliographic search error: %s", e)
            return []

    def search_by_title_author_year(
        self, title: str, author: str = "", year: Optional[int] = None
    ) -> Dict[str, Any]:
        """通过标题 + 作者 + 年份查询"""
        parts = [title]
        if author:
            parts.append(author)
        query = " ".join(parts)
        result = self.search_by_bibliographic(query)
        # 如果返回结果，用年份做二次过滤
        if result["found"] and year and result["year"] and abs(result["year"] - year) > 2:
            result["found"] = False
        return result

    def search_by_title_authors_list(
        self, title: str, authors: str = "", year: Optional[int] = None, rows: int = 10
    ) -> List[Dict[str, Any]]:
        """按标题字段检索（Crossref query.title 相关性排序更准），返回多条候选。

        作者与年份仅作为 URL 辅助条件，不做硬性过滤，避免漏检再版/在线优先版本；
        最终标题相似度、作者/年份校验由上层完成。
        """
        if not title.strip():
            return []
        cached = _cache.get("crossref_tay_list", title, authors, year, rows)
        if cached is not None:
            return cached

        self._limiter.wait()
        try:
            url = f"{self.BASE_URL}/works?query.title={quote(title)}&rows={rows}"
            if authors:
                url += f"&query.author={quote(authors)}"
            resp = http_get_with_retry(self._client, url, self._headers(),
                                       max_retries=2, max_wait=8, label="Crossref")
            if resp is None:
                return []
            resp.raise_for_status()
            data = resp.json()
            items = data.get("message", {}).get("items", [])
            results = [self._parse_work_item("Crossref", it) for it in items]
            results = [r for r in results if r.get("title")]
            _cache.set(results, "crossref_tay_list", title, authors, year, rows)
            return results
        except Exception as e:
            LOGGER.warning("Crossref title-authors search error: %s", e)
            return []

    def _parse_work_item(self, provider: str, item: Dict[str, Any]) -> Dict[str, Any]:
        authors = [
            f"{a.get('given', '')} {a.get('family', '')}".strip()
            for a in item.get("author", [])
        ]
        title_list = item.get("title", [])
        title = title_list[0] if title_list else ""
        year = None
        published = item.get("published-print", {}) or item.get("published-online", {}) or {}
        date_parts = published.get("date-parts", [[None]])[0]
        if date_parts and date_parts[0]:
            year = date_parts[0]
        container = item.get("container-title", [])
        journal = container[0] if container else ""
        doi = item.get("DOI", "")
        # 直达链接优先用 https://doi.org/{doi}，可直接跳转到出版方页面
        url = f"https://doi.org/{doi}" if doi else (item.get("URL", "") or "")
        result = make_api_result(
            provider, True,
            title=title, authors=authors, year=year,
            journal=journal, doi=doi,
            url=url, raw=item,
        )
        return result


# =============================================================================
# OpenAlex Client
# =============================================================================

class OpenAlexClient:
    """OpenAlex API 客户端（免费、无需 API key）"""

    BASE_URL = "https://api.openalex.org"

    def __init__(self):
        self._limiter = RateLimiter(calls_per_second=0.8)  # OpenAlex 有速率限制
        self._client = httpx.Client(timeout=DEFAULT_TIMEOUT)

    @property
    def available(self) -> bool:
        return True

    def _headers(self) -> Dict[str, str]:
        return {"User-Agent": "AcademicIntegrityChecker/1.0 (mailto:research@example.com)"}

    def search_work_by_doi(self, doi: str) -> Dict[str, Any]:
        """通过 DOI 查询 OpenAlex"""
        doi = doi.strip()
        if not doi:
            return make_api_result("OpenAlex", False)

        cached = _cache.get("openalex_doi", doi)
        if cached is not None:
            return cached

        self._limiter.wait()
        try:
            url = f"{self.BASE_URL}/works/doi:{quote(doi, safe='')}"
            resp = self._client.get(url, headers=self._headers())
            if resp.status_code == 404:
                result = make_api_result("OpenAlex", False, doi=doi)
                _cache.set(result, "openalex_doi", doi)
                return result
            resp.raise_for_status()
            data = resp.json()
            return self._parse_work("OpenAlex", data)
        except Exception as e:
            LOGGER.warning("OpenAlex DOI search error: %s", e)
            return make_api_result("OpenAlex", False, doi=doi)

    def search_works(self, query: str) -> List[Dict[str, Any]]:
        """搜索作品"""
        if not query.strip():
            return []
        # Safety: truncate overly long queries
        if len(query) > 500:
            query = query[:500]
        cached = _cache.get("openalex_search", query)
        if cached is not None:
            return cached

        self._limiter.wait()
        try:
            url = f"{self.BASE_URL}/works?search={quote(query)}&per_page=5&mailto=research@example.com"
            resp = http_get_with_retry(self._client, url, self._headers(),
                                       max_retries=2, max_wait=8, label="OpenAlex")
            if resp is None:
                return []  # 长限流/重试耗尽，优雅跳过（由 Crossref/S2 兜底）
            resp.raise_for_status()
            data = resp.json()
            results = [self._parse_work("OpenAlex", w) for w in data.get("results", [])]
            _cache.set(results, "openalex_search", query)
            return results
        except Exception as e:
            LOGGER.warning("OpenAlex search error: %s", e)
            return []

    def search_by_title(self, title: str) -> Dict[str, Any]:
        """通过标题搜索"""
        results = self.search_works(title)
        if results:
            return results[0]
        return make_api_result("OpenAlex", False)

    def _parse_work(self, provider: str, data: Dict[str, Any]) -> Dict[str, Any]:
        authors = [
            a.get("author", {}).get("display_name", "")
            for a in data.get("authorships", [])
        ]
        title = data.get("title", "")
        year = data.get("publication_year")
        journal = data.get("primary_location", {}).get("source", {}).get("display_name", "")
        doi = data.get("doi", "").replace("https://doi.org/", "") if data.get("doi") else ""
        return make_api_result(
            provider, True,
            title=title, authors=authors, year=year,
            journal=journal, doi=doi,
            url=data.get("id", ""), raw=data,
        )


# =============================================================================
# Semantic Scholar Client
# =============================================================================

class SemanticScholarClient:
    """Semantic Scholar API 客户端"""

    BASE_URL = "https://api.semanticscholar.org/graph/v1"

    def __init__(self, api_key: str = ""):
        self.api_key = api_key or os.getenv("SEMANTIC_SCHOLAR_API_KEY", "")
        self._limiter = RateLimiter(calls_per_second=1.0 if self.api_key else 0.5)
        self._client = httpx.Client(timeout=DEFAULT_TIMEOUT)

    @property
    def available(self) -> bool:
        return True  # Semantic Scholar 免费可用，有 API key 速率更高

    def _headers(self) -> Dict[str, Any]:
        h = {}
        if self.api_key:
            h["x-api-key"] = self.api_key
        return h

    def search_paper_by_doi(self, doi: str) -> Dict[str, Any]:
        """通过 DOI 查询"""
        doi = doi.strip()
        if not doi:
            return make_api_result("SemanticScholar", False)

        cached = _cache.get("s2_doi", doi)
        if cached is not None:
            return cached

        self._limiter.wait()
        try:
            url = f"{self.BASE_URL}/paper/DOI:{quote(doi, safe='')}?fields=title,authors,year,journal,externalIds,url"
            resp = self._client.get(url, headers=self._headers())
            if resp.status_code == 404:
                result = make_api_result("SemanticScholar", False, doi=doi)
                _cache.set(result, "s2_doi", doi)
                return result
            resp.raise_for_status()
            data = resp.json()
            result = self._parse_paper("SemanticScholar", data)
            _cache.set(result, "s2_doi", doi)
            return result
        except Exception as e:
            LOGGER.warning("SemanticScholar DOI search error: %s", e)
            return make_api_result("SemanticScholar", False, doi=doi)

    def search_paper_by_title(self, title: str) -> Dict[str, Any]:
        """通过标题搜索（返回最佳一条，兼容旧调用）"""
        papers = self.search_papers_by_title_list(title, limit=3)
        return papers[0] if papers else make_api_result("SemanticScholar", False)

    def search_papers_by_title_list(self, title: str, limit: int = 3) -> List[Dict[str, Any]]:
        """通过标题搜索，返回多条候选（S2 匿名限流时按 Retry-After 短退避重试）。"""
        if not title.strip():
            return []
        if len(title) > 500:
            title = title[:500]

        cached = _cache.get("s2_title_list", title, limit)
        if cached is not None:
            return cached

        self._limiter.wait()
        try:
            url = (f"{self.BASE_URL}/paper/search?query={quote(title)}&limit={limit}"
                   f"&fields=title,authors,year,journal,externalIds,url")
            resp = http_get_with_retry(self._client, url, self._headers(),
                                       max_retries=3, max_wait=8, label="SemanticScholar")
            if resp is None:
                return []
            data = resp.json()
            papers = data.get("data", [])
            results = [self._parse_paper("SemanticScholar", p) for p in papers if p.get("title")]
            _cache.set(results, "s2_title_list", title, limit)
            return results
        except Exception as e:
            LOGGER.warning("SemanticScholar title search error: %s", e)
            return []

    def _parse_paper(self, provider: str, data: Dict[str, Any]) -> Dict[str, Any]:
        authors = [a.get("name", "") for a in data.get("authors", [])]
        title = data.get("title", "")
        year = data.get("year")
        journal = data.get("journal", {}).get("name", "") if isinstance(data.get("journal"), dict) else ""
        external_ids = data.get("externalIds", {})
        doi = external_ids.get("DOI", "")
        return make_api_result(
            provider, True,
            title=title, authors=authors, year=year,
            journal=journal, doi=doi,
            url=data.get("url", ""), raw=data,
        )


# =============================================================================
# Serper Google Scholar Client（付费，官方免费库未收录时的兜底）
# =============================================================================

class SerperScholarClient:
    """Serper 的 Google Scholar 检索客户端（需配置 SERPER_API_KEY，按次计费）。

    用途：Crossref / OpenAlex / Semantic Scholar 等免费官方库未收录的文献
    （如部分拉美 SciELO、非英文区期刊、专著章节），通过 Serper 调用 Google
    Scholar，返回候选标题与可直达原文链接，由上层做归一化标题相似度判定。

    未配置 key 或额度不足（HTTP 400 Not enough credits）时安全返回 []，
    不影响其它数据源；不缓存失败结果，以便充值后立即恢复。
    """

    ENDPOINT = "https://google.serper.dev/scholar"

    def __init__(self, api_key: str = ""):
        self.api_key = api_key or os.getenv("SERPER_API_KEY", "")
        self._client = httpx.Client(timeout=min(DEFAULT_TIMEOUT, 12))
        # 欠费 / 鉴权失败（400/401/403）后熔断：本进程内不再发起请求，避免每条文献都空等。
        self._dead = False

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def search_scholar_list(self, title: str, limit: int = 5) -> List[Dict[str, Any]]:
        """通过 Google Scholar 搜索，返回多条候选；无 key / 失败 / 欠费时返回 []。"""
        if self._dead:
            return []
        if not (self.api_key and title.strip()):
            return []
        if len(title) > 300:
            title = title[:300]

        cached = _cache.get("serper_scholar", title, limit)
        if cached is not None:
            return cached

        try:
            resp = self._client.post(
                self.ENDPOINT,
                headers={"X-API-KEY": self.api_key, "Content-Type": "application/json"},
                json={"q": title, "gl": "us", "hl": "en", "num": limit},
            )
            if resp.status_code != 200:
                # 400 多为额度不足、401/403 为鉴权失败（永久错误）→ 熔断，本进程不再调用，
                # 上层随即改用免费的 Tavily 兜底；429 为临时限流，不熔断。
                if resp.status_code in (400, 401, 403):
                    self._dead = True
                    LOGGER.warning(
                        "Serper Scholar HTTP %s（欠费/鉴权失败，已熔断，后续改用 Tavily）: %s",
                        resp.status_code, resp.text[:120])
                else:
                    LOGGER.warning("Serper Scholar HTTP %s: %s",
                                   resp.status_code, resp.text[:160])
                return []
            data = resp.json()
            organic = data.get("organic", []) or []
            results: List[Dict[str, Any]] = []
            for item in organic[:limit]:
                t = (item.get("title") or "").strip()
                if not t:
                    continue
                # 作者：Serper 通常给出 authors=[{name,link},...]；兼容字符串与 publicationSummary
                authors: List[str] = []
                for a in item.get("authors", []) or []:
                    if isinstance(a, dict) and a.get("name"):
                        authors.append(str(a["name"]))
                    elif isinstance(a, str) and a.strip():
                        authors.append(a.strip())
                # 年份：优先 year 字段，其次从 publicationSummary 里提取四位年份
                year = item.get("year")
                if year is None:
                    m = re.search(r"(?:19|20)\d{2}",
                                  str(item.get("publicationSummary") or ""))
                    year = int(m.group(0)) if m else None
                else:
                    m = re.search(r"(?:19|20)\d{2}", str(year))
                    year = int(m.group(0)) if m else None
                url = item.get("link") or item.get("url") or ""
                results.append(make_api_result(
                    "GoogleScholar", True,
                    title=t, authors=authors, year=year,
                    journal="", doi="",
                    url=url, raw=item,
                ))
            if results:
                _cache.set(results, "serper_scholar", title, limit)
            return results
        except Exception as e:
            LOGGER.warning("Serper Scholar search error: %s", e)
            return []


_WEB_SITE_TAIL_RE = re.compile(
    r"\s*[|\-_–—]\s*"
    r"(?:百度学术|中国知网|知网|万方数据|万方|维普网|维普|中国科技期刊|国家哲学社会科学文献中心|"
    r"Google Scholar|Google 学术|Google Books|SciELO|Semantic Scholar|ResearchGate|PubMed|"
    r"ScienceDirect|SpringerLink|Wiley Online Library|Wiley|Taylor & Francis(?: Online)?|SAGE "
    r"Journals?|SAGE|JSTOR|MDPI|Frontiers|IEEE Xplore|ACM Digital Library|CrossRef|Crossref|"
    r"CORE|BASE|Nature\.com|Oxford Academic|Cambridge Core|Science\.org|PubMed Central).*$",
    re.IGNORECASE,
)


def _clean_web_title(t: str) -> str:
    """温和清理搜索结果标题：去掉 " | / _ / - 站点名" 形式的站点尾巴；
    论文自身的副标题（冒号、破折号但后接正文）不受影响。"""
    if not t:
        return t
    t = _WEB_SITE_TAIL_RE.sub("", t).strip()
    # 仍含竖线分隔时，取前面足够长的首段
    if "|" in t:
        first = t.split("|", 1)[0].strip()
        if len(first) >= 20:
            return first
    return t


class TavilySearchClient:
    """Tavily 全网搜索客户端（免费 1000 次/月，需配置 TAVILY_API_KEY）。

    官方学术库与 Serper Google Scholar 均未命中时的免费兜底：用完整标题做
    全网搜索，返回出版方 / 学术库（SciELO、Semantic Scholar、期刊官网等）页面，
    由上层按归一化标题相似度判定。无 key / 额度不足时安全返回 []。
    获取：https://app.tavily.com 注册（无需信用卡）。
    """

    ENDPOINT = "https://api.tavily.com/search"

    def __init__(self, api_key: str = ""):
        self.api_key = api_key or os.getenv("TAVILY_API_KEY", "")
        self._client = httpx.Client(timeout=min(DEFAULT_TIMEOUT, 15))
        # key 无效（401/403）或免费额度用尽（429）后熔断，避免每条文献空等。
        self._dead = False

    @property
    def available(self) -> bool:
        return bool(self.api_key)

    def search_web_list(self, title: str, limit: int = 8) -> List[Dict[str, Any]]:
        """用完整标题做全网搜索，返回候选；无 key / 失败 / 额度不足时返回 []。"""
        if self._dead:
            return []
        if not (self.api_key and title.strip()):
            return []
        q = title.strip()[:300]

        cached = _cache.get("tavily_web", q, limit)
        if cached is not None:
            return cached

        try:
            resp = self._client.post(
                self.ENDPOINT,
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                },
                json={
                    "query": q,
                    "search_depth": "basic",      # 1 credit/次
                    "max_results": limit,
                    "topic": "general",
                    "include_answer": False,
                    "include_raw_content": False,
                },
            )
            if resp.status_code != 200:
                # 401/403 key 无效、429 免费额度用尽 → 熔断
                if resp.status_code in (401, 403, 429):
                    self._dead = True
                    LOGGER.warning(
                        "Tavily HTTP %s（key 无效/额度用尽，已熔断）: %s",
                        resp.status_code, resp.text[:120])
                else:
                    LOGGER.warning("Tavily search HTTP %s: %s",
                                   resp.status_code, resp.text[:160])
                return []
            data = resp.json()
            results: List[Dict[str, Any]] = []
            for item in (data.get("results") or [])[:limit]:
                raw_title = (item.get("title") or "").strip()
                if not raw_title:
                    continue
                content = item.get("content", "") or ""
                year = None
                m = re.search(r"(?:19|20)\d{2}", content[:400])
                if m:
                    year = int(m.group(0))
                results.append(make_api_result(
                    "Tavily", True,
                    title=_clean_web_title(raw_title),
                    authors=[], year=year,
                    journal="", doi="",
                    url=item.get("url", ""),
                    raw={"raw_title": raw_title, "snippet": content[:300]},
                ))
            if results:
                _cache.set(results, "tavily_web", q, limit)
            return results
        except Exception as e:
            LOGGER.warning("Tavily search error: %s", e)
            return []


# =============================================================================
# Unpaywall Client
# =============================================================================

class UnpaywallClient:
    """Unpaywall API 客户端（用于验证 DOI 是否存在）"""

    BASE_URL = "https://api.unpaywall.org/v2"

    def __init__(self, email: str = ""):
        self.email = email or os.getenv("UNPAYWALL_EMAIL", "")
        self._limiter = RateLimiter(calls_per_second=0.5)
        self._client = httpx.Client(timeout=DEFAULT_TIMEOUT)

    @property
    def available(self) -> bool:
        return True  # 可以有礼貌地使用（需要 email）

    def search_by_doi(self, doi: str) -> Dict[str, Any]:
        """通过 DOI 查询"""
        doi = doi.strip()
        if not doi:
            return make_api_result("Unpaywall", False)

        cached = _cache.get("unpaywall_doi", doi)
        if cached is not None:
            return cached

        self._limiter.wait()
        try:
            email_param = quote(self.email) if self.email else "research@example.com"
            url = f"{self.BASE_URL}/{quote(doi, safe='')}?email={email_param}"
            resp = self._client.get(url)
            if resp.status_code == 404:
                result = make_api_result("Unpaywall", False, doi=doi)
                _cache.set(result, "unpaywall_doi", doi)
                return result
            resp.raise_for_status()
            data = resp.json()
            authors = [
                f"{a.get('given', '')} {a.get('family', '')}".strip()
                for a in data.get("z_authors", [])
            ]
            title = data.get("title", "")
            year = data.get("year")
            journal = data.get("journal_name", "")
            result = make_api_result(
                "Unpaywall", True,
                title=title, authors=authors, year=year,
                journal=journal, doi=data.get("doi", doi),
                url=data.get("best_oa_location", {}).get("url", "") if data.get("best_oa_location") else "",
                raw=data,
            )
            _cache.set(result, "unpaywall_doi", doi)
            return result
        except Exception as e:
            LOGGER.warning("Unpaywall DOI search error: %s", e)
            return make_api_result("Unpaywall", False, doi=doi)


# =============================================================================
# 聚合客户端
# =============================================================================

class ExternalAcademicAPIClient:
    """外部学术API聚合客户端，统一调用各个provider"""

    def __init__(self):
        self.crossref = CrossrefClient()
        self.openalex = OpenAlexClient()
        self.semantic_scholar = SemanticScholarClient()
        self.serper_scholar = SerperScholarClient()
        self.tavily = TavilySearchClient()
        self.unpaywall = UnpaywallClient()

    def search_doi(self, doi: str) -> List[Dict[str, Any]]:
        """在所有可用 provider 中查询 DOI"""
        results: List[Dict[str, Any]] = []
        providers = [
            ("Crossref", self.crossref.search_by_doi),
            ("OpenAlex", self.openalex.search_work_by_doi),
            ("SemanticScholar", self.semantic_scholar.search_paper_by_doi),
            ("Unpaywall", self.unpaywall.search_by_doi),
        ]
        for name, func in providers:
            try:
                result = func(doi)
                if result["found"]:
                    results.append(result)
            except Exception as e:
                LOGGER.warning("Provider %s failed for DOI %s: %s", name, doi, e)
        return results

    def search_reference(
        self, title: str = "", authors: str = "", year: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """通过文献元数据搜索，聚合 Crossref / OpenAlex / Semantic Scholar 的多条候选。

        各源按标题相关度排序的候选一并返回，由上层做归一化标题相似度 + 作者/年份
        交叉校验后挑选最佳，避免只取某一源第一条导致的漏判。
        """
        results: List[Dict[str, Any]] = []

        # Crossref（期刊/会议论文为主，通常稳定可用）：
        # 同时用 query.title（标题字段）与 query.bibliographic（全文元数据）两路检索，
        # 合并去重，避免单一排序方式对长标题/小众期刊漏召回；最终由上层做相似度排序。
        seen_dois: set = set()
        try:
            author_str = authors or ""
            cr_candidates = list(
                self.crossref.search_by_title_authors_list(title, author_str, year, rows=10)
            )
            cr_candidates.extend(
                self.crossref.search_by_bibliographic_list(
                    " ".join(p for p in [title, author_str] if p), rows=10
                )
            )
            for r in cr_candidates:
                key = r.get("doi") or r.get("url") or r.get("title")
                if key and key not in seen_dois:
                    seen_dois.add(key)
                    results.append(r)
        except Exception as e:
            LOGGER.warning("Crossref reference search error: %s", e)

        # OpenAlex（覆盖专著、预印本等；匿名限流时优雅跳过）
        try:
            for r in self.openalex.search_works(title):
                if r.get("found"):
                    results.append(r)
        except Exception as e:
            LOGGER.warning("OpenAlex reference search error: %s", e)

        # Semantic Scholar（覆盖专著与跨学科文献；429 短退避重试）
        try:
            results.extend(self.semantic_scholar.search_papers_by_title_list(title, limit=3))
        except Exception as e:
            LOGGER.warning("SemanticScholar reference search error: %s", e)

        return results

    def search_serper_scholar(
        self, title: str, authors: str = "", year: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """仅在官方免费库未高置信命中时调用的 Google Scholar 兜底（付费，按次）。

        用标题（必要时附加第一作者/年份提高精度）检索 Google Scholar，返回候选；
        由上层按归一化标题相似度判定，避免把同主题不同论文误判为真实。
        未配置 SERPER_API_KEY 或额度不足时返回 []。
        """
        if not self.serper_scholar.available or not title.strip():
            return []
        query = title.strip()
        # 长标题截断；标题过短时附上第一作者以提高区分度
        if len(query) < 30 and authors:
            query = f"{query} {authors.strip()}"
        try:
            return self.serper_scholar.search_scholar_list(query, limit=5)
        except Exception as e:
            LOGGER.warning("Serper Scholar fallback error: %s", e)
            return []

    def search_tavily(
        self, title: str, authors: str = "", year: Optional[int] = None
    ) -> List[Dict[str, Any]]:
        """Tavily 全网搜索兜底（免费 1000 次/月，需 TAVILY_API_KEY）。

        与 search_serper_scholar 同样返回候选，由上层做归一化标题相似度判定；
        未配置 key 或额度不足时返回 []。
        """
        if not self.tavily.available or not title.strip():
            return []
        base = title.strip()
        # 中文文献追加“知网”可显著提高中文学术页命中率（实测能把精确转载/题录页排到前面）；
        # 英文短标题才追加作者。
        is_zh = any('一' <= c <= '鿿' for c in base)
        if is_zh:
            query = f"{base} 知网"
        elif len(base) < 30 and authors:
            query = f"{base} {authors.strip()}"
        else:
            query = base
        try:
            return self.tavily.search_web_list(query, limit=8)
        except Exception as e:
            LOGGER.warning("Tavily fallback error: %s", e)
            return []


# 全局实例
external_academic_client = ExternalAcademicAPIClient()
