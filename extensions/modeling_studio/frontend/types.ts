export type ModelingStageId =
  | 'idle'
  | 'stage0_pending'
  | 'stage1_map_reduce'
  | 'stage1_awaiting_blueprint'
  | 'stage2_generate'
  | 'stage3_verify'
  | 'stage3_heal'
  | 'stage5_optimize'
  | 'published';

export interface ModelingCitation {
  label: string;
  file: string;
  line: number;
  fmt?: string;
}

export interface ModelingStep {
  id: string;
  content: string;
  status: 'pending' | 'in_progress' | 'awaiting_input' | 'completed';
}

export interface ModelingRailState {
  stage: string;
  heal_round: number;
  max_heal_rounds: number;
  write_scope_enabled: boolean;
  allowed_write_paths: string[];
  blocked_writes: Array<{ stage: string; tool: string; target: string; ts: number }>;
}

export interface ModelingAnalysisBucket {
  key: string;
  name: string;
  tone: 'accent' | 'purple' | 'muted';
  desc: string;
  count: number;
  unit: string;
  pct: number;
  files: string[];
}

export interface ModelingProgress {
  phase: string;
  label: string;
  done: number;
  total: number;
  pct: number;
  detail: string;
  running: boolean;
  elapsed_s: number;
  concurrency: number;
  by_kind?: Record<string, { done: number; total: number }>;
  updated_at?: number;
}

export interface ModelingRunSummary {
  model_name: string;
  total_calls: number;
  total_input_tokens: number;
  total_output_tokens: number;
  total_elapsed_s: number;
  phases?: Record<
    string,
    { llm_calls: number; input_tokens: number; output_tokens: number; elapsed_s: number }
  >;
}

export interface ModelingActiveExpert {
  id: string;
  name: string;
  role: string;
}

export interface ModelingAnalysis {
  elapsed_ms: number;
  total_files: number;
  total_mb: number;
  total_lines?: number;
  total_chunks?: number;
  summary: string;
  routed?: boolean;
  route_elapsed_s?: number;
  parameter_cards_count?: number;
  active_experts?: ModelingActiveExpert[];
  map_summary?: {
    chunks_total: number;
    in_scope_chunks: number;
    items_total: number;
    rules_total: number;
    metrics_total: number;
    elapsed_s: number;
  };
  buckets: ModelingAnalysisBucket[];
  db_profile: {
    table_count: number;
    tables: Array<{ name: string; columns: number; rows: number }>;
  };
}

export interface ModelingConsultation {
  team_name: string;
  status: string;
  summary_headline: string;
  members: Array<{
    id: string;
    name: string;
    role: string;
    summary?: string;
    status: string;
    duration?: string;
  }>;
  handoffs: Array<{
    from: string;
    to: string;
    badge: string;
    tone: 'info' | 'danger' | 'success';
    body: string;
  }>;
}

export interface ModelingBlueprint {
  confirmed: boolean;
  confirmed_at?: string;
  citation: ModelingCitation;
  extract_summary: string;
  extract_fields: string[];
  object_name: string;
  boundary_warning: string;
  boundary_hint: string;
  boundary_text: string;
  segmentation_title: string;
  segmentation_badge: string;
  segmentation_hint: string;
  segmentation_mode: string;
  segmentation_options: Array<{
    id: string;
    title: string;
    desc: string;
    tag: string;
  }>;
  objects?: Array<{ name: string; data_source?: string; group?: string }>;
  operations?: Array<{ name: string }>;
  rules?: Array<{ name: string }>;
  metrics?: Array<{ name: string }>;
}

export interface ModelingFlowStage {
  id: string;
  order: number;
  title: string;
  short_title: string;
  kind_key: 'sequential' | 'loop' | 'sink';
  kind_label: string;
  note: string;
  units: string[];
}

export interface ModelingLedgerRow {
  id: string;
  name: string;
  group: string;
  group_tone: 'accent' | 'purple';
  col1: string;
  col2: string;
  col3: string;
  citation: ModelingCitation;
}

export interface ModelingParameterCardRow {
  id: string;
  entity_name: string;
  scale: string;
  operating_range: string;
  summary: string;
  citation: ModelingCitation;
}

export interface ModelingInstanceRow {
  id: string;
  name: string;
  group: string;
  category: string;
  summary: string;
  aliases?: string[];
  citation: ModelingCitation;
}

export interface ModelingComputeUnitSummary {
  name: string;
  module_count: number;
  ok: boolean;
  elapsed_ms?: number | null;
}

export interface ModelingModelView {
  kind: string;
  build_summary: {
    elapsed_s: number;
    steps: Array<{ title: string; detail: string }>;
    checks: Array<{ label: string; value: string; ok: boolean }>;
    headline: string;
    desc: string;
  };
  stats_pills: string[];
  flow_stages: ModelingFlowStage[];
  ledger_title: string;
  ledger_columns: string[];
  ledger_rows: ModelingLedgerRow[];
  instances_ledger?: ModelingInstanceRow[];
  compute_units?: ModelingComputeUnitSummary[];
  relations: Array<{ from: string; to: string; label: string }>;
  parameter_cards?: ModelingParameterCardRow[];
  source_files: Array<{ name: string; path: string; kb: number; role: string }>;
}

export interface ModelingDiffCommit {
  id: string;
  sha: string;
  label: string;
  stage_key: string;
  stage_title: string;
  file_name: string;
  added: number;
  deleted: number;
  decision?: 'PROMOTE' | 'ROLLBACK';
  gates?: Array<{ title: string; detail: string; ok: boolean }>;
  diff_lines: Array<{
    kind: 'hunk' | 'add' | 'del' | 'ctx';
    ln: string;
    mark: string;
    text: string;
  }>;
}

export interface ModelingDiffReview {
  active_commit_id: string;
  lock_notice: string;
  lock_summary: string;
  commits: ModelingDiffCommit[];
  file_tree: Array<{ id: string; label: string; locked: boolean; badge: string }>;
  citation: ModelingCitation;
  relay_agents: Array<{ name: string; detail: string; status: string }>;
  gates: Array<{ title: string; detail: string; ok: boolean }>;
  summary_metrics: Array<{ label: string; value: string; delta: string }>;
  notes: string[];
}

export interface ModelingExperienceCard {
  card_id: string;
  title: string;
  subtitle: string;
  body: string;
  scope: string;
  check_passed: boolean;
  violations: string[];
  check_badge: string;
  decision: 'approve' | 'reject' | 'blocked';
  blocked: boolean;
}

export interface ModelingExperienceReview {
  approver: string;
  intro: string;
  committed: boolean;
  commit_receipt: {
    approver: string;
    approved_at: string;
    approved_cards: number;
    rejected_cards: number;
    applied_objects: number;
    applied_relations: number;
    tbox_files_modified: number;
    elapsed_ms: number;
  } | null;
  cards: ModelingExperienceCard[];
}

export interface ModelingVerifyIssue {
  severity: string;
  code: string;
  label?: string;
  file: string;
  message: string;
}

export interface ModelingEvalCaseResult {
  id: string;
  question: string;
  verdict: 'pass' | 'partial' | 'fail' | 'ungraded';
  score: number;
  reason: string;
  recommended_items?: string[];
  answer_preview?: string;
  elapsed_s?: number;
  citations?: ModelingCitation[];
}

export interface ModelingEvalSuiteReport {
  ok: boolean;
  suite_name: string;
  grader_mode: string;
  run_number?: number;
  total: number;
  graded?: number;
  ungraded?: number;
  warning?: string;
  pass: number;
  partial: number;
  fail: number;
  strict_pass_rate: number;
  weighted_score: number;
  baseline_score: number;
  score_delta: number;
  total_elapsed_s: number;
  cache_hits?: number;
  cases: ModelingEvalCaseResult[];
}

export interface ModelingConsumerAskResult {
  ok: boolean;
  question: string;
  answer: string;
  recommended_items?: string[];
  citations?: ModelingCitation[];
  steps?: number;
  elapsed_s?: number;
  error?: string;
}

export interface ModelingFlywheelRound {
  round: number;
  pass?: number;
  attempt?: number;
  stage_id?: string;
  kind?: string;
  file?: string;
  decision: 'PROMOTE' | 'ROLLBACK' | 'LOCKED' | 'CONVERGED';
  before_composite?: number;
  after_composite?: number;
  before_score?: number;
  after_score?: number;
  added?: number;
  deleted?: number;
  note?: string;
}

export interface ModelingFlywheelReport {
  ok: boolean;
  track: 'compute' | 'qa';
  suite_name: string;
  unit_name?: string;
  baseline_score: number;
  final_score: number;
  score_delta: number;
  promoted: number;
  rolled_back: number;
  total_attempts: number;
  elapsed_s: number;
  rounds: ModelingFlywheelRound[];
}

export interface ModelingEvaluation {
  ok: boolean;
  headline: string;
  metrics: Array<{ label: string; value: string; ok: boolean }>;
  reconcile?: {
    available?: boolean;
    expected_items: number;
    covered_items: number;
    coverage_rate: number;
    missing_items?: Array<{ name: string; file: string; lines: string }>;
  };
  eval_suite?: ModelingEvalSuiteReport | null;
  flywheel?: ModelingFlywheelReport | null;
  has_dev_suite?: boolean;
  needs_reverify?: boolean;
  issues: ModelingVerifyIssue[];
  failing_files: string[];
}

export interface ModelingUploadedFile {
  name: string;
  path: string;
  size_bytes: number;
}

export interface ModelingWorkspaceFacts {
  has_sources: boolean;
  has_artifacts: boolean;
  verified: boolean;
  verify_ok: boolean | null;
  needs_reverify: boolean;
  published: boolean;
  source_count: number;
  table_count: number;
  chunk_count: number;
  object_count: number;
  operation_count: number;
  rule_count: number;
  metric_count: number;
  artifact_count: number;
  instance_count: number;
  compute_unit_count: number;
  has_blueprint: boolean;
  blueprint_confirmed: boolean;
  verify_status: 'unverified' | 'passed' | 'issues' | 'stale';
  error_count: number;
  warning_count: number;
  publish_status: 'draft' | 'published';
  published_version: string | null;
  summary_text: string;
}

export interface ModelingExpertModelSlot {
  id: string;
  label: string;
  model: string;
  is_default: boolean;
}

export interface ModelingExpertModelOption {
  id: string;
  name: string;
  provider?: string;
}

export interface ModelingExpertModelsPayload {
  ok: boolean;
  expert_models: Record<string, string | { model_name?: string; temperature?: number; max_tokens?: number }>;
  experts: ModelingExpertModelSlot[];
  available_models: ModelingExpertModelOption[];
  config_path?: string;
}

export interface ModelingSessionState {
  session_id: string;
  active: boolean;
  stage: ModelingStageId;
  task_status: 'pending' | 'in_progress' | 'awaiting_input' | 'completed';
  model_name: string;
  target_version: string;
  task_goal?: string;
  workspace_dir?: string;
  uploaded_files: ModelingUploadedFile[];
  steps: ModelingStep[];
  workspace_facts?: ModelingWorkspaceFacts | null;
  expert_models?: Record<string, string | { model_name?: string; temperature?: number; max_tokens?: number }>;
  rail_state?: ModelingRailState | null;
  progress?: ModelingProgress | null;
  run_summary?: ModelingRunSummary | null;
  analysis: ModelingAnalysis | null;
  consultation: ModelingConsultation | null;
  blueprint: ModelingBlueprint | null;
  model_view: ModelingModelView | null;
  diff_review: ModelingDiffReview | null;
  experience_review: ModelingExperienceReview | null;
  evaluation: ModelingEvaluation | null;
  published: {
    action?: string;
    version: string;
    timestamp: string;
    summary: string;
    release_dir?: string;
  } | null;
  updated_at?: number;
}

export interface ModelingSourceExcerpt {
  file: string;
  name: string;
  line: number;
  total_lines: number;
  lines: Array<{ no: number; text: string; highlight: boolean }>;
}
