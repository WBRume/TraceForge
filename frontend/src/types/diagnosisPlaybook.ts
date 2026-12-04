export interface GuideObservation { reference: string; observation: string }
export interface GuideHypothesis {
  id: string; claim: string; prediction: string; falsifier: string
  evidence: GuideObservation[]; state: 'PROPOSED' | 'APPROVED' | 'EXCLUDED'; decided_by?: string
  verdict?: 'UNTESTED' | 'SUPPORTED' | 'REFUTED' | 'INCONCLUSIVE'
  verdict_reason?: string
}
export interface GuideReport {
  phase: string; findings: string; evidence: GuideObservation[]; code: string; language: string
  outcome: 'NOT_RUN' | 'OBSERVED' | 'FAILED'; ready_for_review: boolean; job_id: string
}
export interface GuideSession {
  task_id: string; version: number; session_generation: number; active_phase: string; completed: boolean
  guide: { title: string; version: string; context: Record<string, unknown>; steps: { id: string; objective: string }[] }
  reports: Record<string, GuideReport>; hypotheses: GuideHypothesis[]
  confirmations: Record<string, { user_id: string; report_digest: string }>; error: string | null
  auto_run?: boolean; auto_pause_reason?: string | null
}
export interface PlaybookSpec {
  workspace_id?: string
  execution_mode?: 'ANALYSIS_GUIDE' | 'PHYSICAL_VERIFICATION'
  spec_key?: string
  id: string
  title: string
  version: string
  validation_state: string
  inputs: Record<string, { type: string; required?: boolean; default?: unknown }>
  match: { symptoms?: string[]; requiredFacts?: Record<string, unknown> }
  environment?: { allowAdvisory?: boolean }
  source_case_refs?: string[]
}
