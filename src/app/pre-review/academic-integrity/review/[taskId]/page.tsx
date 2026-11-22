"use client"

import React, { useState, useEffect, useCallback, useMemo } from "react"
import { Spin, Alert, Button, Space, Typography } from "antd"
import { ArrowLeftOutlined, ExportOutlined } from "@ant-design/icons"
import { useRouter } from "next/navigation"
import MainLayout from "@/components/layout/MainLayout"
import ContentLayout from "@/components/layout/ContentLayout"
import PdfManuscript from "@/components/pre-review/PdfManuscript"
import { isAuthenticated } from "@/lib/api"
import {
  CheckCircle2,
  AlertTriangle,
  XCircle,
  HelpCircle,
  ExternalLink,
  BookOpen,
  ShieldCheck,
  Copy,
  FileSearch,
} from "lucide-react"
import type { Annotation } from "@/types/pre-review"

const { Title } = Typography
const API_BASE = "/api/v1"

interface RefItem {
  index: number
  status: string
  status_label: string
  page?: number | null
  language: string
  raw_reference: string
  parsed: {
    title: string
    authors: string[]
    year: string
    journal: string
    doi: string
    volume: string
    issue: string
    pages: string
    url: string
  }
  confidence: number
  risk_reason: string
  suggestion: string
  manual_check_links?: { label?: string; name?: string; url: string }[]
  matched_sources?: { provider?: string; matched_title?: string; url?: string; score?: number }[]
  provider_trace?: any[]
}

interface PlagSeg {
  index: number
  similarity_score: number
  risk_level: string
  reason: string
  text: string
  start_char: number
  end_char: number
}

type RightTab = "references" | "plagiarism"
type RefFilter = "all" | "ok" | "check"

const STATUS_META: Record<string, { icon: any; cls: string; dot: string; label: string }> = {
  verified: { icon: CheckCircle2, cls: "text-emerald-700 bg-emerald-50 border-emerald-200", dot: "bg-emerald-500", label: "已核验" },
  likely_real: { icon: CheckCircle2, cls: "text-emerald-700 bg-emerald-50 border-emerald-200", dot: "bg-emerald-500", label: "真实可信" },
  likely_real_with_mismatch: { icon: HelpCircle, cls: "text-blue-700 bg-blue-50 border-blue-200", dot: "bg-blue-500", label: "基本匹配" },
  insufficient_open_metadata: { icon: HelpCircle, cls: "text-slate-600 bg-slate-50 border-slate-200", dot: "bg-slate-400", label: "待人工核验" },
  suspicious: { icon: XCircle, cls: "text-red-700 bg-red-50 border-red-200", dot: "bg-red-500", label: "疑似异常" },
  parse_failed: { icon: AlertTriangle, cls: "text-red-700 bg-red-50 border-red-200", dot: "bg-red-500", label: "解析失败" },
  not_found: { icon: HelpCircle, cls: "text-slate-600 bg-slate-50 border-slate-200", dot: "bg-slate-400", label: "未检索到" },
}

export default function ReviewPreviewPage({ params }: { params: { taskId: string } }) {
  const { taskId } = params
  const router = useRouter()
  const [docTitle, setDocTitle] = useState("")
  const [pdfUrl, setPdfUrl] = useState("")
  const [refs, setRefs] = useState<RefItem[]>([])
  const [plagSegs, setPlagSegs] = useState<PlagSeg[]>([])
  const [pdfExtract, setPdfExtract] = useState<any>(null)
  const [activeRef, setActiveRef] = useState<number | null>(null)
  const [rightTab, setRightTab] = useState<RightTab>("references")
  const [refFilter, setRefFilter] = useState<RefFilter>("all")
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState("")
  const [pdfJump, setPdfJump] = useState<{ page: number; annId: number | null } | null>(null)

  const apiFetch = useCallback(async (url: string, opts?: RequestInit) => {
    const token = typeof window !== "undefined" ? localStorage.getItem("token") : null
    const res = await fetch(url, { ...opts, headers: { "Content-Type": "application/json", ...(token ? { Authorization: `Bearer ${token}` } : {}), ...opts?.headers } })
    if (res.status === 401) { localStorage.removeItem("token"); router.push("/login"); throw new Error("未登录") }
    return res.json()
  }, [router])

  useEffect(() => {
    if (typeof window !== "undefined" && !isAuthenticated()) { router.push("/login"); return }
    loadData()
  }, [taskId])

  const loadData = async () => {
    setLoading(true)
    try {
      const result = await apiFetch(`${API_BASE}/pre-review/academic-integrity/${taskId}`)
      if (result.pdf_url) setPdfUrl(result.pdf_url)
      const r = result.result
      if (r?.references?.items) {
        setRefs(r.references.items)
        setDocTitle(r.references.summary ? "" : "")
      }
      if (r?.plagiarism?.segments) setPlagSegs(r.plagiarism.segments)
      if (r?.pdf_extract) setPdfExtract(r.pdf_extract)
      if (r?.summary) setDocTitle("")
    } catch (e: any) { setError(e.message || "加载失败") }
    finally { setLoading(false) }
  }

  // 计数
  const counts = useMemo(() => {
    const ok = refs.filter((x) => ["verified", "likely_real", "likely_real_with_mismatch"].includes(x.status)).length
    const check = refs.filter((x) => ["insufficient_open_metadata", "not_found", "parse_failed", "suspicious"].includes(x.status)).length
    return { total: refs.length, ok, check }
  }, [refs])

  const filteredRefs = useMemo(() => {
    if (refFilter === "ok") return refs.filter((x) => ["verified", "likely_real", "likely_real_with_mismatch"].includes(x.status))
    if (refFilter === "check") return refs.filter((x) => ["insufficient_open_metadata", "not_found", "parse_failed", "suspicious"].includes(x.status))
    return refs
  }, [refs, refFilter])

  // 点击参考文献 -> 左侧 PDF 跳转到对应页
  const jumpToRef = (item: RefItem) => {
    setActiveRef(item.index)
    if (item.page && item.page > 0) {
      setPdfJump({ page: item.page, annId: null })
    }
  }

  // 导出 HTML 报告（fetch 带鉴权后落地为下载，避免 window.open 不带 token 导致 401）
  const handleExport = async () => {
    try {
      const token = localStorage.getItem("token")
      const res = await fetch(`${API_BASE}/pre-review/academic-integrity/${taskId}/export?format=html`, {
        headers: { Authorization: `Bearer ${token}` },
      })
      if (!res.ok) throw new Error("导出失败")
      const blob = await res.blob()
      const url = URL.createObjectURL(blob)
      const a = document.createElement("a")
      a.href = url
      a.download = "学术诚信检测报告.html"
      document.body.appendChild(a)
      a.click()
      a.remove()
      URL.revokeObjectURL(url)
    } catch (e: any) {
      setError(e.message || "导出失败")
    }
  }

  if (loading) {
    return <MainLayout><ContentLayout><div className="flex items-center justify-center h-96"><Spin size="large" tip="加载中..." /></div></ContentLayout></MainLayout>
  }

  return (
    <MainLayout>
      <ContentLayout>
        <div className="flex flex-col h-[calc(100vh-80px)]">
          {/* 顶部栏 */}
          <div className="flex items-center justify-between px-4 py-2.5 border-b border-[#eadbbf] bg-[#fbf8f0]">
            <Space>
              <Button icon={<ArrowLeftOutlined />} onClick={() => router.push("/pre-review/academic-integrity")}>返回</Button>
              <Title level={5} style={{ margin: 0, color: "#8a4f00" }}>学术诚信检测报告</Title>
              {pdfExtract && (
                <span className="text-[11px] text-slate-500">
                  （{pdfExtract.method === "ocr" ? `扫描件·已 OCR ${pdfExtract.ocr_pages}/${pdfExtract.pages} 页` : "文本版 PDF"}）
                </span>
              )}
            </Space>
            <Button icon={<ExportOutlined />} onClick={handleExport}>导出报告</Button>
          </div>
          {error && <Alert type="error" message={error} closable className="mx-2 mt-2" onClose={() => setError("")} />}

          {/* 两栏 */}
          <div className="flex-1 flex overflow-hidden">
            {/* 左：原始 PDF */}
            <div className="w-[62%] border-r border-[#eadbbf] overflow-hidden p-3 bg-[#f7f4ec]">
              {pdfUrl ? (
                <PdfManuscript
                  pdfPath={pdfUrl}
                  title="论文原始 PDF"
                  annotations={[] as Annotation[]}
                  activeAnn={null}
                  jump={pdfJump}
                  onMarkClick={() => {}}
                  viewportHeight="calc(100vh - 140px)"
                />
              ) : (
                <div className="flex items-center justify-center h-full text-slate-400 text-sm">PDF 不可用</div>
              )}
            </div>

            {/* 右：意见（独立滚动） */}
            <div className="w-[38%] flex flex-col overflow-hidden bg-white">
              {/* 统计 */}
              <div className="px-4 pt-3 pb-2 border-b border-[#f0eadc]">
                <div className="flex items-center gap-3 mb-2.5">
                  <div className="flex items-center gap-1.5">
                    <ShieldCheck className="h-5 w-5 text-[#d06a00]" />
                    <span className="text-sm font-semibold text-slate-800">参考文献真实性核验</span>
                  </div>
                </div>
                <div className="flex items-center gap-2 text-xs">
                  <div className="flex-1 rounded-lg bg-emerald-50 border border-emerald-200 px-2.5 py-1.5 text-center">
                    <div className="text-lg font-bold text-emerald-700 leading-5">{counts.ok}</div>
                    <div className="text-[10px] text-emerald-600">已核验/真实</div>
                  </div>
                  <div className="flex-1 rounded-lg bg-slate-50 border border-slate-200 px-2.5 py-1.5 text-center">
                    <div className="text-lg font-bold text-slate-600 leading-5">{counts.check}</div>
                    <div className="text-[10px] text-slate-500">待人工核验</div>
                  </div>
                  <div className="flex-1 rounded-lg bg-amber-50 border border-amber-200 px-2.5 py-1.5 text-center">
                    <div className="text-lg font-bold text-amber-700 leading-5">{counts.total}</div>
                    <div className="text-[10px] text-amber-600">文献总数</div>
                  </div>
                </div>
              </div>

              {/* Tabs */}
              <div className="flex items-center gap-1 border-b border-[#f0eadc] px-3">
                <button
                  onClick={() => setRightTab("references")}
                  className={`inline-flex items-center gap-1.5 border-b-2 px-3 py-2 text-xs font-medium transition ${rightTab === "references" ? "border-[#ef7d00] text-[#d56d00]" : "border-transparent text-slate-500 hover:text-slate-700"}`}
                >
                  <BookOpen className="h-3.5 w-3.5" />参考文献 ({refs.length})
                </button>
                <button
                  onClick={() => setRightTab("plagiarism")}
                  className={`inline-flex items-center gap-1.5 border-b-2 px-3 py-2 text-xs font-medium transition ${rightTab === "plagiarism" ? "border-[#ef7d00] text-[#d56d00]" : "border-transparent text-slate-500 hover:text-slate-700"}`}
                >
                  <Copy className="h-3.5 w-3.5" />查重 ({plagSegs.length})
                </button>
              </div>

              {/* 列表区（独立滚动） */}
              <div className="flex-1 overflow-y-auto bg-[#fffdf8]">
                {rightTab === "references" && (
                  <>
                    {/* 筛选 */}
                    <div className="flex items-center gap-1.5 px-3 py-2 sticky top-0 bg-[#fffdf8] border-b border-[#f3ecdd] z-10">
                      {([["all", "全部"], ["ok", "已核验"], ["check", "待核验"]] as [RefFilter, string][]).map(([k, name]) => (
                        <button
                          key={k}
                          onClick={() => setRefFilter(k)}
                          className={`rounded-full px-3 py-0.5 text-[11px] transition ${refFilter === k ? "bg-[#ef7d00] text-white" : "bg-slate-100 text-slate-600 hover:bg-slate-200"}`}
                        >
                          {name}
                        </button>
                      ))}
                    </div>

                    {filteredRefs.length === 0 ? (
                      <div className="p-10 text-center text-sm text-slate-400">该分类下暂无文献</div>
                    ) : (
                      <div className="divide-y divide-[#f3ecdd]">
                        {filteredRefs.map((item) => {
                          const meta = STATUS_META[item.status] || STATUS_META.not_found
                          const Icon = meta.icon
                          const active = activeRef === item.index
                          const title = item.parsed?.title || item.raw_reference
                          const authors = item.parsed?.authors || []
                          return (
                            <div
                              key={item.index}
                              className={`p-3 cursor-pointer transition-colors hover:bg-amber-50 ${active ? "bg-amber-50" : ""}`}
                              onClick={() => jumpToRef(item)}
                            >
                              <div className="flex items-start gap-2">
                                <span className="mt-0.5 flex h-5 w-5 shrink-0 items-center justify-center rounded-full bg-[#f4efe3] text-[10px] font-semibold text-[#9a6732]">
                                  {item.index}
                                </span>
                                <div className="min-w-0 flex-1">
                                  <div className="text-[13px] font-medium leading-5 text-slate-800">
                                    {title}
                                  </div>
                                  {authors.length > 0 && (
                                    <div className="mt-0.5 text-[11px] text-slate-500 truncate">
                                      {authors.slice(0, 3).join(", ")}
                                      {item.parsed?.year ? ` · ${item.parsed.year}` : ""}
                                      {item.parsed?.journal ? ` · ${item.parsed.journal}` : ""}
                                    </div>
                                  )}
                                  <div className="mt-1.5 flex items-center gap-1.5 flex-wrap">
                                    <span className={`inline-flex items-center gap-1 rounded-full border px-2 py-0.5 text-[10px] ${meta.cls}`}>
                                      <Icon className="h-3 w-3" />{meta.label}
                                    </span>
                                    {item.page && (
                                      <span className="text-[10px] text-slate-400">第 {item.page} 页</span>
                                    )}
                                    {(() => {
                                      const isConfirmed = ["verified", "likely_real", "likely_real_with_mismatch"].includes(item.status)
                                      // 检索结果页（非文献详情页）：如 NCPSSD 的 articlelist、NSTL 的 search.html，
                                      // 无法直达某一篇、需在列表中定位核对，一律按人工核验样式（琥珀色“检索”）。
                                      const isSearchResultUrl = (u?: string) =>
                                        /articlelist|\/search\.html|\/doSearch|xueshu\.baidu|scholar\.google|google\.com\/scholar|cnki\.net|wanfangdata|cqvip\.com/i.test(u || "")
                                      const seen = new Set<string>()
                                      const links: { label: string; url: string; search: boolean }[] = []
                                      const pushLink = (rawLabel: string, u?: string) => {
                                        const url = (u || "").trim()
                                        if (!url || seen.has(url)) return
                                        seen.add(url)
                                        const ln = rawLabel || "核验"
                                        const isSearch = isSearchResultUrl(url) || !/原文/.test(ln)
                                        const label = isSearch ? ln.replace(/原文/g, "检索") : ln
                                        links.push({ label, url, search: isSearch })
                                      }
                                      // manual_check_links 已包含：命中的原文链接（按 score 排序置顶）+ 人工检索链接
                                      ;(item.manual_check_links || []).forEach((l) =>
                                        pushLink(l.label || l.name || "", l.url))
                                      // 兜底：manual_check_links 为空时再从 matched_sources 取
                                      if (links.length === 0) {
                                        ;(item.matched_sources || [])
                                          .slice()
                                          .sort((a, b) => (b.score || 0) - (a.score || 0))
                                          .forEach((s) =>
                                            pushLink(`${s.provider || "来源"}原文`, s.url))
                                      }
                                      const directLinks = links.filter((l) => !l.search).slice(0, 2)
                                      const searchLinks = links.filter((l) => l.search).slice(0, 6)
                                      return (
                                        <span className="inline-flex items-center gap-1 flex-wrap">
                                          {directLinks.map((ln) => (
                                            <a
                                              key={`d-${ln.url}`}
                                              href={ln.url}
                                              target="_blank"
                                              rel="noreferrer"
                                              onClick={(e) => e.stopPropagation()}
                                              className={
                                                isConfirmed
                                                  ? "inline-flex items-center gap-0.5 rounded-full border border-emerald-200 bg-emerald-50 px-1.5 py-0.5 text-[10px] font-medium text-emerald-700 hover:bg-emerald-100"
                                                  : "inline-flex items-center gap-0.5 rounded-full border border-blue-200 bg-blue-50 px-1.5 py-0.5 text-[10px] font-medium text-blue-700 hover:bg-blue-100"
                                              }
                                              title={`打开原文：${ln.label}`}
                                            >
                                              <ExternalLink className="h-2.5 w-2.5" />{ln.label}
                                            </a>
                                          ))}
                                          {searchLinks.map((ln) => (
                                            <a
                                              key={`s-${ln.url}`}
                                              href={ln.url}
                                              target="_blank"
                                              rel="noreferrer"
                                              onClick={(e) => e.stopPropagation()}
                                              className="inline-flex items-center gap-0.5 rounded-full border border-[#e3c58b] bg-[#fef7eb] px-1.5 py-0.5 text-[10px] text-[#9a5c00] hover:bg-[#fdeecd]"
                                              title={`在${ln.label}中检索该文献`}
                                            >
                                              <ExternalLink className="h-2.5 w-2.5" />{ln.label}
                                            </a>
                                          ))}
                                        </span>
                                      )
                                    })()}
                                  </div>
                                  {item.status === "suspicious" && item.risk_reason && (
                                    <div className="mt-1.5 text-[11px] leading-5 text-red-600">{item.risk_reason}</div>
                                  )}
                                </div>
                              </div>
                            </div>
                          )
                        })}
                      </div>
                    )}
                  </>
                )}

                {rightTab === "plagiarism" && (
                  <div className="p-3 space-y-2">
                    {plagSegs.length === 0 ? (
                      <div className="flex flex-col items-center gap-2 p-10 text-center text-sm text-slate-400">
                        <FileSearch className="h-8 w-8" />未发现明显雷同片段
                      </div>
                    ) : (
                      plagSegs.map((seg) => {
                        const pct = Math.round(seg.similarity_score * 100)
                        const high = seg.risk_level === "high" || seg.risk_level === "critical"
                        return (
                          <div key={seg.index} className={`rounded-xl border p-3 ${high ? "border-red-200 bg-red-50" : "border-amber-200 bg-amber-50"}`}>
                            <div className="flex items-center justify-between mb-1">
                              <span className="text-xs font-medium text-slate-700">片段 #{seg.index}</span>
                              <span className={`text-sm font-bold ${high ? "text-red-600" : "text-amber-600"}`}>{pct}%</span>
                            </div>
                            <div className="text-[11px] leading-5 text-slate-600 italic line-clamp-3">&ldquo;{(seg.text || "").slice(0, 180)}&rdquo;</div>
                            {seg.reason && <div className="mt-1 text-[11px] text-slate-500">{seg.reason}</div>}
                          </div>
                        )
                      })
                    )}
                  </div>
                )}
              </div>
            </div>
          </div>
        </div>
      </ContentLayout>
    </MainLayout>
  )
}
