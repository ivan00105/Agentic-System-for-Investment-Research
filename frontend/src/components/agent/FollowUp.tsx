import { useState } from 'react'
import type { FormEvent } from 'react'
import { agentApi, stamp } from '../../api'

export function FollowUp({runId, cutoff, onOpenRun}: {runId: string; cutoff: string; onOpenRun: (id: string) => void}) {
  const [question, setQuestion] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  async function submit(event: FormEvent) {
    event.preventDefault()
    if (busy || !question.trim()) return
    setBusy(true); setError('')
    try { onOpenRun((await agentApi.followUp(runId, question.trim())).run_id) }
    catch (e) { setError((e as Error).message) }
    finally { setBusy(false) }
  }

  return <section className="report-section">
    <details>
      <summary>Ask a follow-up</summary>
      <p className="muted" id="follow-up-note">Starts a new research run linked to this report, using your current model settings and the same evidence cutoff of {stamp(cutoff)}.</p>
      <form onSubmit={submit}>
        <label>Follow-up question<textarea rows={3} required value={question} onChange={e => setQuestion(e.target.value)} aria-describedby="follow-up-note" placeholder="What would change if operating margins fell?" /></label>
        <button className="primary" disabled={busy || !question.trim()}>{busy ? 'Starting…' : 'Run follow-up'}</button>
      </form>
      {error && <p className="notice error" role="alert">{error}</p>}
    </details>
  </section>
}
