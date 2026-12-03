// An agent run's checked report, answer first: the answer and takeaways, key numbers and charts, the cases for and
// against, risks, what the review changed, then limitations and sources folded away.
import { useEffect, useMemo, useRef, useState } from 'react'
import { outlookApi } from '../../api'
import type { AgentReport as Report, OutlookRecord } from '../../api'
import { Badge } from '../Badge'
import { RecordPanel } from '../EvidencePanel'
import { useLevel } from '../../level'
import { CompanyCharts } from './Charts'
import { Glossary } from './Glossary'
import { tone } from './labels'
import { Exports, RawFigures } from './RawFigures'
import { Claim, Claims, KeyNumbers, ReviewChanges, SourcesList } from './ReportParts'

// Beginner headings say the same in everyday words.
const HEADINGS = {
  plain: {bull: 'Reasons for', bear: 'Reasons against', risks: 'What could go wrong', what_would_change_view: 'What would change this picture', review: 'What the checking agent changed'},
  usual: {bull: 'Bull case: for', bear: 'Bear case: against', risks: 'Risks', what_would_change_view: 'What would change the view', review: 'What the review changed'},
}

function outlookValue(record: OutlookRecord) {
  if (record.value == null) return 'Unavailable'
  if (record.unit === 'ratio') return `${(record.value * 100).toFixed(1)}%`
  if (record.unit === 'x') return `${record.value.toFixed(2)}x`
  return String(record.value)
}

function outlookMetric(records: OutlookRecord[], name: string) {
  return records.find(record => record.formula === `outlook_${name}`)
}

function outlookHorizon(record: OutlookRecord) {
  const horizon = record.inputs?.horizon
  return typeof horizon === 'number' ? horizon : null
}

function OutlookHorizon({records, onOpen}: {records: OutlookRecord[]; onOpen: (id: string) => void}) {
  const low = outlookMetric(records, 'own_return_low')
  const high = outlookMetric(records, 'own_return_high')
  const relativeLow = outlookMetric(records, 'relative_return_low')
  const relativeHigh = outlookMetric(records, 'relative_return_high')
  const trail = outlookMetric(records, 'trail_probability')
  const volatility = outlookMetric(records, 'har_annualized_volatility')
  const downBeta = outlookMetric(records, 'down_beta')
  const worstSelloff = outlookMetric(records, 'worst_selloff_relative_return')
  const observations = low?.notes?.[0]?.match(/^(\d+)/)?.[1]
  const direction = outlookMetric(records, 'direction_probability')
  const baseRate = outlookMetric(records, 'direction_base_rate')
  const auc = outlookMetric(records, 'direction_auc')
  const brierSkill = outlookMetric(records, 'direction_brier_skill')
  const horizon = outlookHorizon(low ?? records[0])
  const inspect = (record: OutlookRecord | undefined) => record && (
    <button type="button" className="text-button" onClick={() => onOpen(record.id)}>
      Inspect record
    </button>
  )
  return <div>
    <div className="section-heading">
      <h3>{records[0]?.ticker ? `${records[0].ticker} · ` : ''}{horizon ?? ''}-session risk</h3>
      {inspect(low)}
    </div>
    <ul>
      <li>Own return range: {low && high ? `${outlookValue(low)} to ${outlookValue(high)}` : 'Unavailable'}</li>
      <li>Relative to SPY: {relativeLow && relativeHigh ? `${outlookValue(relativeLow)} to ${outlookValue(relativeHigh)}` : 'Unavailable'}</li>
      <li>Chance of trailing SPY by more than 10%: {trail ? outlookValue(trail) : 'Unavailable'}</li>
    </ul>
    {direction && <p><strong>Direction:</strong> {outlookValue(direction)} chance of beating SPY
      {baseRate && ` (base rate ${outlookValue(baseRate)})`}
      {brierSkill && `; measured skill ${outlookValue(brierSkill)}`}
      {auc && `; AUC ${outlookValue(auc)}`}. Not a buy or sell signal.</p>}
    {/* The tool leaves the probability out when there is no reliable edge. */}
    {!direction && (baseRate || auc || brierSkill) && <p><strong>Direction:</strong> No reliable edge
      {baseRate && ` (base rate ${outlookValue(baseRate)})`}
      {brierSkill && `; measured skill ${outlookValue(brierSkill)}`}
      {auc && `; AUC ${outlookValue(auc)}`}.</p>}
    <details>
      <summary>Details</summary>
      <ul>
        {volatility && <li>HAR annualized volatility: {outlookValue(volatility)}</li>}
        {downBeta && <li>Down-day beta: {outlookValue(downBeta)}</li>}
        {worstSelloff && <li>Worst historical selloff relative return: {outlookValue(worstSelloff)}</li>}
        {observations && <li>{observations} rolling observations</li>}
      </ul>
    </details>
  </div>
}

export function AgentReport({runId, report}: {runId: string; report: Report}) {
  const [trail, setTrail] = useState<string[]>([])
  const [liveLogCount, setLiveLogCount] = useState<number | null>(null)
  useEffect(() => {
    let active = true
    outlookApi.log().then(({entries}) => { if (active) setLiveLogCount(entries.length) }).catch(() => {})
    return () => { active = false }
  }, [])
  const trigger = useRef<HTMLElement | null>(null)
  const sources = useMemo(() => new Map(report.sources.map(s => [s.n, s])), [report.sources])
  const section = (key: string) => report.sections.find(s => s.key === key)
  const open = (id: string) => { trigger.current = document.activeElement as HTMLElement; setTrail([id]) }
  const close = () => { setTrail([]); trigger.current?.focus() }
  const [answer, ...takeaways] = section('summary')?.claims ?? []
  const keyNumbers = section('key_numbers')
  const figures = report.figures
  const totals = report.totals
  const parts = {sources, onOpen: open}
  const {level} = useLevel()
  const words = HEADINGS[level === 'beginner' ? 'plain' : 'usual']
  const texts = [...report.sections.flatMap(s => s.claims.map(c => c.text)), ...(figures?.table.map(r => r.metric) ?? []), ...report.limitations]
  const outlookGroups = useMemo(() => {
    const groups = new Map<number, OutlookRecord[]>()
    for (const record of report.outlook ?? []) {
      const horizon = outlookHorizon(record)
      if (horizon == null) continue
      groups.set(horizon, [...(groups.get(horizon) ?? []), record])
    }
    return [...groups.entries()].sort(([left], [right]) => left - right).map(([, records]) => records)
  }, [report.outlook])
  // Base rates, factors, strategy lab and shortlist risk carry no horizon, so they get a plain list.
  const otherOutlook = (report.outlook ?? []).filter(record => outlookHorizon(record) == null)
  return <div className="report-layout"><div className="report-body agent-report">
    <section className="report-section summary-section">
      <div className="section-heading"><div className="section-label">THE ANSWER</div><Badge tone={tone(report.status)}>{report.status_label}</Badge></div>
      {report.error && <p className="configuration-note">The run failed: {report.error}</p>}
      {answer ? <ul className="agent-answer"><Claim claim={answer} {...parts} /></ul> : <p className="empty-inline">The agents could not answer from the evidence they found. The sections below say what they did find.</p>}
      {takeaways.length > 0 && <><h3>Takeaways</h3><ul className="agent-claims">{takeaways.map((claim, i) => <Claim key={i} claim={claim} {...parts} />)}</ul></>}
      {level === 'beginner' && <p className="muted">Each section has a label. Cited: every statement links to its source. Qualified: a problem with some statement is noted next to it. Abstained: the agents found no evidence to say anything there. None found: the evidence gave no point for that side of the case, so none was made up. Click a source chip to see the filing or figure behind a statement.</p>}
    </section>
    {level === 'beginner' && <Glossary texts={texts} />}
    <section className="report-section">
      <div className="section-heading"><h2>Key numbers</h2><Badge tone={tone(keyNumbers?.status ?? 'abstained')}>{keyNumbers?.status ?? 'abstained'}</Badge></div>
      {figures?.table.length ? <KeyNumbers rows={figures.table} onOpen={open} /> : <Claims section={keyNumbers} {...parts} empty="No figure in this report is backed by a reported fact or calculation." />}
      {figures?.charts.map(chart => <CompanyCharts key={chart.cik} chart={chart} many={figures.charts.length > 1} />)}
      {!!figures?.charts.length && <p className="muted">Charts are drawn from the SEC figures and prices this run saved, with nothing fetched again. Years are fiscal years, labelled by the calendar year each one ends in.</p>}
      {!!figures?.table.length && !!keyNumbers?.claims.length && <details className="technical-details" open={keyNumbers.status === 'qualified'}><summary>Key numbers as the agents wrote them ({keyNumbers.claims.length})</summary><Claims section={keyNumbers} {...parts} empty="" /></details>}
    </section>
    {report.outlook && report.outlook.length > 0 && <section className="report-section outlook-section">
      <div className="section-heading"><h2>Outlook</h2><Badge tone="green">statistical records</Badge></div>
      <p className="muted">Host-made forecasts shown beside their evidence. No direction is a buy or sell call.</p>
      <p className="muted">Live-log entries: {liveLogCount == null ? 'checking' : liveLogCount.toLocaleString('en-US')} ·
        {' '}Check/Compare values are built by the host and cannot be edited in the agent report.</p>
      <div className="cases">
        {outlookGroups.map(records => <OutlookHorizon key={outlookHorizon(records[0])} records={records} onOpen={open} />)}
        {otherOutlook.length > 0 && <div>
          <div className="section-heading"><h3>Other host-made records</h3></div>
          <ul>{otherOutlook.map(record => <li key={record.id}>
            {record.ticker ? `${record.ticker} · ` : ''}{record.formula}: {outlookValue(record)}{' '}
            <button type="button" className="text-button" onClick={() => open(record.id)}>Inspect record</button>
          </li>)}</ul>
        </div>}
      </div>
    </section>}
    <section className="report-section">
      <h2>The case for and against</h2>
      <div className="cases">
        <div><div className="section-heading"><h3>{words.bull}</h3><Badge tone={tone(section('bull_case')?.status ?? 'abstained')}>{section('bull_case')?.status ?? 'abstained'}</Badge></div><Claims section={section('bull_case')} {...parts} empty="No evidence-backed point for." /></div>
        <div><div className="section-heading"><h3>{words.bear}</h3><Badge tone={tone(section('bear_case')?.status ?? 'abstained')}>{section('bear_case')?.status ?? 'abstained'}</Badge></div><Claims section={section('bear_case')} {...parts} empty="No evidence-backed point against." /></div>
      </div>
    </section>
    {(['risks', 'what_would_change_view'] as const).map(key => <section className="report-section" key={key}>
      <div className="section-heading"><h2>{words[key]}</h2><Badge tone={tone(section(key)?.status ?? 'abstained')}>{section(key)?.status ?? 'abstained'}</Badge></div>
      <Claims section={section(key)} {...parts} empty="Nothing here is backed by evidence the agents found." />
    </section>)}
    {report.objections.length > 0 && <section className="report-section review-section"><h2>{words.review}</h2><ReviewChanges objections={report.objections} sections={report.sections} /></section>}
    <section className="report-section limitations">
      <details><summary><h2>Limitations</h2> <span className="muted">{report.limitations.length + report.flags.length} notes: what could not be checked, and how figures were found</span></summary>
        <ul>{report.limitations.map((text, i) => <li key={i}>{text}</li>)}</ul>
        {report.flags.length > 0 && <><h3>Checker flags</h3><ul>{report.flags.map((text, i) => <li key={i}>{text}</li>)}</ul></>}
      </details>
    </section>
    <section className="report-section"><details className="raw-details" open={level === 'professional'}><summary><h2>Figures with formulas and inputs</h2> <span className="muted">{report.raw?.length ?? 0} figures, unformatted, with exports</span></summary>
      <RawFigures rows={report.raw ?? []} onOpen={open} />
      <Exports runId={runId} report={report} />
    </details></section>
    {report.sources.length > 0 && <section className="report-section"><h2>Sources <span className="muted">{report.sources.length}</span></h2><SourcesList sources={report.sources} onOpen={open} /></section>}
    <section className="report-section"><details className="technical-details" open={level === 'professional'}><summary>Run details</summary>
      {totals && <p>{totals.model_calls} model calls · {totals.tool_calls} tool calls · {totals.total_tokens.toLocaleString('en-US')} tokens{totals.cached_tokens != null && ` (${totals.cached_tokens.toLocaleString('en-US')} cached)`}{totals.cost != null && ` · $${totals.cost.toFixed(2)}`}</p>}
      <p className="mono">Run ID: {runId}</p>
    </details></section>
  </div><RecordPanel runId={runId} trail={trail} onOpen={id => setTrail(t => [...t, id])} onBack={() => setTrail(t => t.slice(0, -1))} onClose={close} /></div>
}
