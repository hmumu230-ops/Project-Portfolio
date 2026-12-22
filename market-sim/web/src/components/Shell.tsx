import { useEffect, useState, type ReactNode } from 'react'
import { Link, NavLink, useParams } from 'react-router-dom'
import { getTenant, isMockMode, listRuns } from '../api'
import type { RunSummary, Tenant } from '../types'

export function SampleTag() {
  return <span className="sample-tag">示例数据</span>
}

export function DisabledFutureButtons() {
  const { runId } = useParams()
  // 假数据模式下没有后端，按钮必须保持灰的（锁定的 e2e 测试断言的就是这个行为）；
  // 真后端模式下「导出 Markdown」可用，直接用链接下载，浏览器自带下载管理。
  // 「发送到飞书」两种模式都灰——那是 A2 的事。
  if (!isMockMode && runId) {
    return <>
      <a className="secondary" href={`/api/runs/${runId}/report.md`} download={`${runId}.md`}>导出 Markdown</a>
      <button className="secondary" disabled title="接入后端后可用">发送到飞书</button>
    </>
  }
  return <>
    <button className="secondary" disabled title="接入后端后可用">导出 Markdown</button>
    <button className="secondary" disabled title="接入后端后可用">发送到飞书</button>
  </>
}

export default function Shell({ children }: { children: ReactNode }) {
  const { runId = 'pulppal-3' } = useParams()
  const [runs, setRuns] = useState<RunSummary[]>([])
  const [tenant, setTenant] = useState<Tenant | null>(null)
  const [runsFailed, setRunsFailed] = useState(false)
  const [tenantFailed, setTenantFailed] = useState(false)
  useEffect(() => {
    listRuns().then(setRuns).catch(() => setRunsFailed(true))
    getTenant().then(setTenant).catch(() => setTenantFailed(true))
  }, [])
  const navClass = ({ isActive }: { isActive: boolean }) => `side-link ${isActive ? 'active' : ''}`
  return (
    <div className="app-shell">
      <aside className="sidebar">
        <Link to="/runs/pulppal-3" className="brand">
          <img className="brand-mark" src="/rehearsal.svg" alt="彩排 logo" />
          <span><b>彩排</b><small>{tenant ? `${tenant.display_name} · ${tenant.team_label}` : tenantFailed ? '租户信息加载失败' : '加载中…'}</small></span>
        </Link>
        <Link to="/new" className="primary side-action">发起模拟</Link>
        <div className="side-section">本次模拟</div>
        <nav className="side-nav" aria-label="本次模拟">
          <NavLink to={`/runs/${runId}`} end className={navClass}>总览</NavLink>
          <NavLink to={`/runs/${runId}/buyers`} className={navClass}>模拟买家 20</NavLink>
          <NavLink to={`/runs/${runId}/report`} className={navClass}>建议报告</NavLink>
        </nav>
        <div className="side-section">最近运行</div>
        <div className="recent-list">
          {runs.map((run) => <Link key={run.run_id} to={run.href} className="recent-item"><b>{run.title}</b><span>{run.subtitle}</span></Link>)}
          {runsFailed && <div className="hint recent-error">最近运行加载失败</div>}
        </div>
        <div className="side-footer">market-sim</div>
      </aside>
      <main className="content">{children}</main>
    </div>
  )
}
