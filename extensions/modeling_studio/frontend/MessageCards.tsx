import { useEffect, useState } from 'react';
import {
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  ExternalLink,
  GitCompare,
  Loader2,
  ShieldAlert,
} from 'lucide-react';

import type { ApplicationPluginMessageCardProps } from '../../../channels/web/frontend/src/applicationPlugins/types';
import { openApplicationTaskPanelTab } from '../../../channels/web/frontend/src/applicationPlugins/taskPanelRegistry';
import { TeamMemberAvatar } from '../../../channels/web/frontend/src/components/TeamMemberAvatar';
import {
  MODELING_TAB_DIFF,
  MODELING_TAB_EVAL,
  MODELING_TAB_VIEW,
  useModelingStudioStore,
} from './store';
import type { ModelingProgress, ModelingSessionState } from './types';

function resolveSwarmMemberKey(labelOrId: string): { member: string; expert: boolean } {
  const key = labelOrId.trim();
  if (key === 'user' || key === '你') return { member: 'user', expert: false };
  if (key === 'leader' || key === 'team_leader' || key.includes('主协调') || key.includes('建模专家团')) {
    return { member: 'team_leader', expert: false };
  }
  if (key === 'data_explorer' || key.includes('数据探查')) return { member: 'data_explorer', expert: true };
  if (key === 'model_architect' || key.includes('架构')) return { member: 'model_architect', expert: true };
  if (key === 'review_auditor' || key === 'red_team_reviewer' || key.includes('复核')) {
    return { member: 'review_auditor', expert: true };
  }
  if (key === 'spec_reader' || key.includes('规程') || key.includes('深读')) {
    return { member: 'spec_reader', expert: true };
  }
  if (key === 'compute_engineer' || key.includes('计算')) return { member: 'compute_engineer', expert: true };
  if (key === 'result_verifier' || key.includes('验真') || key.includes('验证')) {
    return { member: 'result_verifier', expert: true };
  }
  return { member: key || 'model_architect', expert: true };
}

function SwarmExpertAvatar({
  roleKey,
  alt,
  sizeClass = 'ms-swarm-avatar--md',
}: {
  roleKey: string;
  alt: string;
  sizeClass?: 'ms-swarm-avatar--xs' | 'ms-swarm-avatar--sm' | 'ms-swarm-avatar--md' | 'ms-swarm-avatar--lg';
}) {
  const resolved = resolveSwarmMemberKey(roleKey);
  return (
    <span className={`ms-swarm-avatar ${sizeClass}`}>
      <TeamMemberAvatar
        member={resolved.member}
        alt={alt}
        className="ms-swarm-avatar-box"
        imageClassName="ms-swarm-avatar-img"
        identity={resolved.expert ? { agentTemplate: resolved.member, packageMember: true } : undefined}
      />
    </span>
  );
}

const KIND_LABELS: Record<string, string> = {
  object: '业务对象',
  operation: '业务操作',
  rule: '业务规则',
  metric: '衡量指标',
};

function LiveProgressStrip({ progress }: { progress: ModelingProgress }) {
  const kindEntries = progress.by_kind ? Object.entries(progress.by_kind) : [];
  return (
    <div className="ms-live-progress" data-testid="modeling-studio-live-progress">
      <div className="ms-live-progress-head">
        <span className="ms-live-progress-title">
          <Loader2 size={13} className="ms-spin" />
          <span>{progress.label || '正在处理中…'}</span>
        </span>
        <span className="ms-live-progress-meta">
          {progress.total > 0 ? `${progress.done} / ${progress.total}` : ''}
          {progress.concurrency > 1 ? ` · ${progress.concurrency} 路并行` : ''}
          {progress.elapsed_s > 0 ? ` · ${progress.elapsed_s.toFixed(1)} 秒` : ''}
        </span>
      </div>
      <div className="ms-live-progress-track">
        <div
          className="ms-live-progress-fill"
          style={{ width: `${Math.max(progress.pct || 0, progress.running ? 8 : 100)}%` }}
        />
      </div>
      {progress.detail && <div className="ms-live-progress-detail">{progress.detail}</div>}
      {kindEntries.length > 0 && (
        <div className="ms-live-kind-row">
          {kindEntries.map(([k, v]) => (
            <span key={k} className="ms-field-chip">
              {KIND_LABELS[k] || k} {v.done}/{v.total}
            </span>
          ))}
        </div>
      )}
    </div>
  );
}

function AnalysisCard({ state }: { state: ModelingSessionState }) {
  const analysis = state.analysis;
  const [expandedKey, setExpandedKey] = useState<string | null>(null);
  if (!analysis) return null;

  const progress = state.progress;
  const isReadingLive =
    Boolean(progress?.running) &&
    (progress?.phase === 'stage05_route' || progress?.phase === 'stage1_map');

  return (
    <div className="ms-card ms-card--elevated" data-testid="modeling-studio-card-analysis">
      <div className="ms-card-head">
        <div className="ms-card-title">
          <span>资料分析</span>
          <span className="ms-card-meta">{analysis.summary}</span>
        </div>
        <span className={`ms-pill ${isReadingLive ? 'ms-pill--accent' : 'ms-pill--success'}`}>
          {isReadingLive ? '正在研读中' : analysis.routed ? '已分类完成' : '完成'}
        </span>
      </div>

      <div className="ms-inset-tray">
        <div className="ms-bucket-list">
          {analysis.buckets.map((bucket) => {
            const hasFiles = bucket.files && bucket.files.length > 0;
            const expanded = expandedKey === bucket.key;
            return (
              <div key={bucket.key} className="ms-bucket-group">
                <button
                  type="button"
                  className={`ms-bucket-row ${hasFiles ? 'ms-bucket-row--clickable' : ''}`}
                  data-testid="modeling-studio-analysis-bucket"
                  data-variant={bucket.key}
                  onClick={() => hasFiles && setExpandedKey(expanded ? null : bucket.key)}
                >
                  <div className="ms-bucket-name">
                    <span
                      className={`ms-bucket-dot ${
                        bucket.tone === 'purple'
                          ? 'ms-bucket-dot--purple'
                          : bucket.tone === 'muted'
                            ? 'ms-bucket-dot--muted'
                            : ''
                      }`}
                    />
                    <span>{bucket.name}</span>
                  </div>
                  <div className="ms-bucket-desc" title={bucket.desc}>
                    {bucket.desc}
                  </div>
                  <div className="ms-bar-track">
                    <div
                      className={`ms-bar-fill ${
                        bucket.tone === 'purple'
                          ? 'ms-bar-fill--purple'
                          : bucket.tone === 'muted'
                            ? 'ms-bar-fill--muted'
                            : ''
                      }`}
                      style={{ width: `${Math.max(bucket.pct, bucket.count > 0 ? 16 : 0)}%` }}
                    />
                  </div>
                  <div className="ms-bucket-count">
                    <span>
                      {bucket.count} {bucket.unit}
                    </span>
                    {hasFiles &&
                      (expanded ? (
                        <ChevronDown size={12} className="ms-bucket-chev" />
                      ) : (
                        <ChevronRight size={12} className="ms-bucket-chev" />
                      ))}
                  </div>
                </button>
                {expanded && hasFiles && (
                  <div className="ms-bucket-files">
                    {bucket.files.map((fname) => (
                      <span key={fname} className="ms-field-chip">
                        {fname}
                      </span>
                    ))}
                  </div>
                )}
              </div>
            );
          })}
        </div>
      </div>

      {analysis.active_experts && analysis.active_experts.length > 0 && (
        <div className="ms-expert-strip" data-testid="modeling-studio-active-experts">
          <span className="ms-expert-strip-label">本次上场专家</span>
          <div className="ms-expert-pills">
            {analysis.active_experts.map((exp) => (
              <span key={exp.id} className="ms-expert-pill" title={exp.role}>
                <SwarmExpertAvatar roleKey={exp.id} alt={exp.name} sizeClass="ms-swarm-avatar--xs" />
                <span>{exp.name}</span>
              </span>
            ))}
          </div>
        </div>
      )}

      {isReadingLive && progress && <LiveProgressStrip progress={progress} />}
    </div>
  );
}

function ConsultationCard({ state }: { state: ModelingSessionState }) {
  const consult = state.consultation;
  if (!consult) return null;
  const isConfirmed = Boolean(state.blueprint?.confirmed);
  const totalFiles = state.analysis?.total_files ?? state.uploaded_files.length;

  const auditor = consult.members.find((m) => m.id === 'review_auditor' || m.name.includes('复核'));
  const consultPeers = consult.members.filter((m) => m !== auditor);
  const displayPeers =
    consultPeers.length > 0
      ? consultPeers
      : (state.analysis?.active_experts || [])
          .filter((e) => e.id !== 'review_auditor')
          .map((e) => ({ id: e.id, name: e.name, role: e.role, summary: e.role, status: 'done' as const }));

  const hasSplit = displayPeers.length > 1;

  return (
    <div className="ms-card ms-card--elevated" data-testid="modeling-studio-card-consultation">
      <div className="ms-card-head">
        <div className="ms-card-title">
          <span className="ms-live-dot" />
          <span>{consult.team_name} · 方案会诊</span>
        </div>
        <span className={`ms-pill ${isConfirmed ? 'ms-pill--success' : 'ms-pill--muted'}`}>
          {isConfirmed ? '已确认方案' : `${consult.members.length || displayPeers.length} 位专家协作完成`}
        </span>
      </div>

      <div className="ms-topo" data-testid="modeling-studio-consult-topology">
        {/* Tier 1: 自动分析 */}
        <div className="ms-topo-row">
          <span className="ms-topo-lane">分析</span>
          <div className="ms-topo-center">
            <div className="ms-topo-node ms-topo-node--done">
              <span className="ms-node-dot ms-node-dot--accent" />
              <span className="ms-node-name">自动整理与分类</span>
              <span className="ms-node-sub">
                {totalFiles > 0 ? `${totalFiles} 份资料` : '已完成整理'}
              </span>
              <span className="ms-node-check">
                <Check size={10} strokeWidth={2.8} />
              </span>
            </div>
          </div>
        </div>

        {/* Connector 1 -> 2 */}
        <svg className="ms-topo-svg" viewBox="0 0 360 18" preserveAspectRatio="none" aria-hidden="true">
          {hasSplit ? (
            <path
              d="M180 0 V9 M90 9 H270 M90 9 V18 M270 9 V18"
              fill="none"
              stroke="var(--color-border-strong)"
              strokeWidth="1.2"
            />
          ) : (
            <path d="M180 0 V18" fill="none" stroke="var(--color-border-strong)" strokeWidth="1.2" />
          )}
        </svg>

        {/* Tier 2: 并行会诊专家 */}
        <div className="ms-topo-row">
          <span className="ms-topo-lane">会诊</span>
          <div className="ms-topo-pair">
            {displayPeers.map((m) => (
              <div
                key={m.id}
                className="ms-topo-node ms-topo-node--done"
                data-testid="modeling-studio-consult-member"
                data-variant={m.id}
              >
                <SwarmExpertAvatar roleKey={m.id} alt={m.name} sizeClass="ms-swarm-avatar--md" />
                <span className="ms-node-name">{m.name}</span>
                {(m.summary || m.role) && (
                  <span className="ms-node-sub" title={m.summary || m.role}>
                    {(m.summary || m.role).slice(0, 18)}
                  </span>
                )}
                <span className="ms-node-check">
                  <Check size={10} strokeWidth={2.8} />
                </span>
              </div>
            ))}
          </div>
        </div>

        {/* Connector 2 -> 3 */}
        <svg className="ms-topo-svg" viewBox="0 0 360 18" preserveAspectRatio="none" aria-hidden="true">
          {hasSplit ? (
            <path
              d="M90 0 V9 M270 0 V9 M90 9 H270 M180 9 V18"
              fill="none"
              stroke="var(--color-border-strong)"
              strokeWidth="1.2"
            />
          ) : (
            <path d="M180 0 V18" fill="none" stroke="var(--color-border-strong)" strokeWidth="1.2" />
          )}
        </svg>

        {/* Tier 3: 独立复核 */}
        <div className="ms-topo-row">
          <span className="ms-topo-lane">复核</span>
          <div className="ms-topo-center">
            <div
              className="ms-topo-node ms-topo-node--review"
              data-testid="modeling-studio-consult-member"
              data-variant="review_auditor"
            >
              <SwarmExpertAvatar roleKey="review_auditor" alt="质量复核员" sizeClass="ms-swarm-avatar--md" />
              <span className="ms-node-name">{auditor?.name || '质量复核员'}</span>
              <span className="ms-node-sub" title={auditor?.summary || '独立把关边界与口径'}>
                {(auditor?.summary || '核对边界与口径冲突').slice(0, 22)}
              </span>
              <span className="ms-node-check">
                <Check size={10} strokeWidth={2.8} />
              </span>
            </div>
          </div>
        </div>

        {/* Connector 3 -> 4 */}
        <svg className="ms-topo-svg" viewBox="0 0 360 18" preserveAspectRatio="none" aria-hidden="true">
          <path d="M180 0 V18" fill="none" stroke="var(--color-border-strong)" strokeWidth="1.2" />
        </svg>

        {/* Tier 4: 用户拍板 */}
        <div className="ms-topo-row">
          <span className="ms-topo-lane">确认</span>
          <div className="ms-topo-center">
            <div className={`ms-topo-node ${isConfirmed ? 'ms-topo-node--done' : 'ms-topo-node--hitl'}`}>
              <SwarmExpertAvatar roleKey="user" alt="你" sizeClass="ms-swarm-avatar--md" />
              <span className="ms-node-name">你</span>
              <span className="ms-node-sub">{isConfirmed ? '已确认建模方案' : '请在下方确认方案'}</span>
              {isConfirmed && (
                <span className="ms-node-check">
                  <Check size={10} strokeWidth={2.8} />
                </span>
              )}
            </div>
          </div>
        </div>

        {consult.handoffs.length > 0 && (
          <div className="ms-topo-notes">
            {consult.handoffs.map((h, idx) => (
              <div
                key={idx}
                className="ms-topo-note-line"
                data-testid="modeling-studio-consult-handoff"
                data-variant={h.tone}
              >
                <SwarmExpertAvatar roleKey={h.from} alt={h.from} sizeClass="ms-swarm-avatar--xs" />
                <strong>{h.from}</strong>
                <span>{h.body}</span>
              </div>
            ))}
          </div>
        )}
      </div>
    </div>
  );
}

function BlueprintCard({ state, sessionId }: { state: ModelingSessionState; sessionId: string }) {
  const bp = state.blueprint;
  const submitBlueprintConfirmation = useModelingStudioStore((s) => s.submitBlueprintConfirmation);
  const openCitation = useModelingStudioStore((s) => s.openCitation);
  const busyAction = useModelingStudioStore((s) => s.busyAction);

  const [boundaryText, setBoundaryText] = useState(bp?.boundary_text || '');
  const [segMode, setSegMode] = useState(bp?.segmentation_mode || 'modular');
  const [showRoster, setShowRoster] = useState(false);

  useEffect(() => {
    if (bp) {
      setBoundaryText(bp.boundary_text);
      setSegMode(bp.segmentation_mode);
    }
  }, [bp?.boundary_text, bp?.segmentation_mode]);

  if (!bp) return null;

  const selectedOpt = bp.segmentation_options.find((o) => o.id === segMode);
  const plannedCount =
    (bp.objects?.length || 0) +
    (bp.rules?.length || 0) +
    (bp.operations?.length || 0) +
    (bp.metrics?.length || 0);
  const warningText = (bp.boundary_warning || '').trim();
  const warningIsLong = warningText.length > 24 || warningText.includes('\n');
  const boundaryRows = Math.min(
    12,
    Math.max(
      3,
      boundaryText.split('\n').reduce((sum, line) => sum + Math.max(1, Math.ceil(line.length / 42)), 0),
    ),
  );

  return (
    <div
      className="ms-card ms-card--elevated"
      data-testid="modeling-studio-card-blueprint"
      data-variant={bp.confirmed ? 'confirmed' : 'pending'}
    >
      <div className="ms-card-head">
        <div className="ms-card-title">
          <span>建模方案确认</span>
          <span className="ms-card-meta">确认后锁定术语表并生成知识</span>
          {bp.confirmed && <span className="ms-pill ms-pill--success">已确认</span>}
        </div>
        {bp.citation?.file && (
          <button
            type="button"
            className="ms-cite-btn"
            data-testid="modeling-studio-blueprint-cite-btn"
            onClick={() => void openCitation(bp.citation, sessionId)}
          >
            <span className="ms-cite-tag">MD</span>
            <span>{bp.citation.label}</span>
          </button>
        )}
      </div>

      <div className="ms-bp-box">
        <div className="ms-bp-sec-head">
          <span className="ms-bp-sec-title">1. 资料读取与重点提取</span>
          <span className="ms-pill ms-pill--success">已设默认</span>
        </div>
        <div className="ms-bp-hint">{bp.extract_summary}</div>
        {bp.extract_fields.length > 0 && (
          <div className="ms-field-chips">
            {bp.extract_fields.map((field) => (
              <span key={field} className="ms-field-chip">
                {field}
              </span>
            ))}
          </div>
        )}
      </div>

      <div className="ms-bp-box ms-bp-box--warn">
        <div className="ms-bp-sec-head">
          <span className="ms-bp-sec-title">2. 业务对象「{bp.object_name}」范围界定</span>
          <span className="ms-pill ms-pill--warn">
            {warningIsLong ? '建议核对' : warningText || '建议核对'}
          </span>
        </div>
        <div className="ms-bp-hint">{bp.boundary_hint}</div>
        {warningIsLong && (
          <details className="ms-bp-details">
            <summary>查看复核意见</summary>
            <div className="ms-bp-details-body">{warningText}</div>
          </details>
        )}
        <textarea
          className="ms-textarea"
          rows={boundaryRows}
          value={boundaryText}
          disabled={bp.confirmed}
          data-testid="modeling-studio-blueprint-boundary-input"
          onChange={(e) => setBoundaryText(e.target.value)}
        />
      </div>

      {bp.segmentation_options.length > 0 && (
        <div className="ms-bp-box">
          <div className="ms-bp-sec-head">
            <span className="ms-bp-sec-title">3. {bp.segmentation_title}</span>
            <span className="ms-pill ms-pill--accent">{bp.segmentation_badge}</span>
          </div>
          <div className="ms-bp-hint">{bp.segmentation_hint}</div>

          {plannedCount > 0 && (
            <div className="ms-bp-preview">
              <button
                type="button"
                className="ms-link-btn"
                onClick={() => setShowRoster((v) => !v)}
              >
                {showRoster ? '收起拟建清单' : `查看拟建清单（共 ${plannedCount} 项）`}
              </button>
              {showRoster && (
                <div className="ms-bp-roster">
                  {bp.objects && bp.objects.length > 0 && (
                    <div className="ms-bp-roster-row">
                      <strong>业务对象（{bp.objects.length}）</strong>
                      <div className="ms-field-chips">
                        {bp.objects.map((o) => (
                          <span key={o.name} className="ms-field-chip">
                            {o.name}
                          </span>
                        ))}
                      </div>
                    </div>
                  )}
                  {bp.rules && bp.rules.length > 0 && (
                    <div className="ms-bp-roster-row">
                      <strong>业务规则（{bp.rules.length}）</strong>
                      <div className="ms-field-chips">
                        {bp.rules.map((r) => (
                          <span key={r.name} className="ms-field-chip">
                            {r.name}
                          </span>
                        ))}
                      </div>
                    </div>
                  )}
                  {bp.operations && bp.operations.length > 0 && (
                    <div className="ms-bp-roster-row">
                      <strong>业务操作（{bp.operations.length}）</strong>
                      <div className="ms-field-chips">
                        {bp.operations.map((op) => (
                          <span key={op.name} className="ms-field-chip">
                            {op.name}
                          </span>
                        ))}
                      </div>
                    </div>
                  )}
                  {bp.metrics && bp.metrics.length > 0 && (
                    <div className="ms-bp-roster-row">
                      <strong>衡量指标（{bp.metrics.length}）</strong>
                      <div className="ms-field-chips">
                        {bp.metrics.map((mt) => (
                          <span key={mt.name} className="ms-field-chip">
                            {mt.name}
                          </span>
                        ))}
                      </div>
                    </div>
                  )}
                </div>
              )}
            </div>
          )}

          <div className="ms-radio-list">
            {bp.segmentation_options.map((opt) => {
              const selected = segMode === opt.id;
              return (
                <button
                  key={opt.id}
                  type="button"
                  disabled={bp.confirmed}
                  className={`ms-radio-opt ${selected ? 'ms-radio-opt--selected' : ''}`}
                  data-testid="modeling-studio-blueprint-option"
                  data-variant={opt.id}
                  aria-pressed={selected}
                  onClick={() => setSegMode(opt.id)}
                >
                  <span className={`ms-radio-dot ${selected ? 'ms-radio-dot--on' : ''}`} />
                  <div className="ms-radio-body">
                    <div className="ms-radio-title">
                      <span>{opt.title}</span>
                      {opt.tag && (
                        <span className={`ms-radio-tag ${selected ? 'ms-radio-tag--accent' : ''}`}>
                          {opt.tag}
                        </span>
                      )}
                    </div>
                    <div className="ms-radio-desc">{opt.desc}</div>
                  </div>
                </button>
              );
            })}
          </div>
        </div>
      )}

      <div className="ms-actions ms-actions--split">
        <button
          type="button"
          className="ms-btn ms-btn--sm"
          data-testid="modeling-studio-open-model-view-btn"
          onClick={() => openApplicationTaskPanelTab(MODELING_TAB_VIEW)}
        >
          查看右侧模型视图
        </button>
        {!bp.confirmed && (
          <button
            type="button"
            className="ms-btn ms-btn--primary"
            disabled={busyAction === 'confirm'}
            data-testid="modeling-studio-confirm-blueprint-btn"
            onClick={() =>
              void submitBlueprintConfirmation(sessionId, {
                boundary_text: boundaryText,
                segmentation_mode: segMode,
                segmentation_label: selectedOpt?.title || segMode,
              })
            }
          >
            <span>{busyAction === 'confirm' ? '正在发送确认…' : '确认方案并开始构建'}</span>
          </button>
        )}
      </div>
    </div>
  );
}

function BuildCompleteCard({ state, sessionId }: { state: ModelingSessionState; sessionId: string }) {
  const mv = state.model_view;
  const progress = state.progress;
  const requestOptimizationPrompt = useModelingStudioStore((s) => s.requestOptimizationPrompt);
  const publishModel = useModelingStudioStore((s) => s.publishModel);
  const busyAction = useModelingStudioStore((s) => s.busyAction);

  const isGeneratingLive =
    Boolean(progress?.running) &&
    (progress?.phase === 'stage2_generate' || progress?.phase === 'stage3_heal');
  const canPublish = Boolean(state.evaluation?.ok) && !state.evaluation?.needs_reverify;

  if (!mv && !isGeneratingLive) return null;

  const bs = mv?.build_summary;
  const passedCount = bs ? bs.checks.filter((c) => c.ok).length : 0;
  const hasDiffs = Boolean(state.diff_review?.commits.length);
  const elapsedS = state.run_summary?.total_elapsed_s || bs?.elapsed_s || 0;

  return (
    <div className="ms-card-stack" data-testid="modeling-studio-card-build-complete">
      <div className="ms-card ms-card--elevated">
        <div className="ms-card-head">
          <div className="ms-card-title">
            <span>{isGeneratingLive ? '批量生成模型' : '模型构建与质量检查'}</span>
            {elapsedS > 0 && !isGeneratingLive && (
              <span className="ms-card-meta">自动完成 · 耗时 {elapsedS.toFixed(1)} 秒</span>
            )}
          </div>
          {isGeneratingLive ? (
            <span className="ms-pill ms-pill--accent">生成中</span>
          ) : (
            <span
              className={`ms-pill ${
                bs && passedCount === bs.checks.length ? 'ms-pill--success' : 'ms-pill--warn'
              }`}
            >
              {bs && bs.checks.length > 0 ? `${passedCount} / ${bs.checks.length} 通过` : '已生成'}
            </span>
          )}
        </div>

        {isGeneratingLive && progress && <LiveProgressStrip progress={progress} />}

        {bs && bs.steps.length > 0 && (
          <div className="ms-inset-tray" style={{ marginBottom: 10 }}>
            <div className="ms-clean-rows">
              {bs.steps.map((st, i) => (
                <div key={i} className="ms-clean-row">
                  <span className="ms-clean-row-left">
                    <CheckCircle2 size={13} className="ms-icon-ok" />
                    <span>{st.title}</span>
                  </span>
                  <span className="ms-clean-row-right">{st.detail}</span>
                </div>
              ))}
            </div>
          </div>
        )}

        {bs && bs.checks.length > 0 && (
          <div className="ms-check-grid" style={{ marginBottom: 10 }}>
            {bs.checks.map((ck) => (
              <div
                key={ck.label}
                className="ms-check-tile"
                data-testid="modeling-studio-build-check"
                data-variant={ck.label}
              >
                <span className="ms-check-label">{ck.label}</span>
                <span className={`ms-check-val ${ck.ok ? '' : 'ms-check-val--warn'}`}>{ck.value}</span>
              </div>
            ))}
          </div>
        )}

        {bs && !isGeneratingLive && (
          <>
            <div className="ms-card-title" style={{ marginBottom: 3 }}>
              <span>{bs.headline}</span>
            </div>
            <div className="ms-bp-hint" style={{ marginBottom: 10 }}>
              {bs.desc}
            </div>
          </>
        )}

        <div className="ms-actions ms-actions--left" style={{ marginTop: 0, paddingTop: 9 }}>
          <button
            type="button"
            className="ms-btn"
            data-testid="modeling-studio-card-open-view-btn"
            onClick={() => openApplicationTaskPanelTab(MODELING_TAB_VIEW)}
          >
            <span>查看模型视图</span>
          </button>
          {hasDiffs && (
            <button
              type="button"
              className="ms-btn"
              data-testid="modeling-studio-open-diff-btn"
              onClick={() => openApplicationTaskPanelTab(MODELING_TAB_DIFF)}
            >
              <GitCompare size={12} />
              <span>查看修改对比</span>
            </button>
          )}
          {state.evaluation && (
            <button
              type="button"
              className="ms-btn"
              data-testid="modeling-studio-open-eval-btn"
              onClick={() => openApplicationTaskPanelTab(MODELING_TAB_EVAL)}
            >
              <span>检查详情</span>
            </button>
          )}
          {state.published?.action !== 'publish' && !isGeneratingLive && (
            <>
              <button
                type="button"
                className="ms-btn"
                disabled={busyAction === 'optimize'}
                data-testid="modeling-studio-start-optimize-btn"
                onClick={() => void requestOptimizationPrompt(sessionId)}
              >
                <span>补充经验 / 优化</span>
              </button>
              <button
                type="button"
                className="ms-btn ms-btn--primary"
                disabled={busyAction === 'publish'}
                title={canPublish ? undefined : '尚未完成全量复验，点击将强制发布当前版本'}
                data-testid="modeling-studio-publish-version-btn"
                onClick={() => void publishModel(sessionId, 'publish', { force: !canPublish })}
              >
                <span>
                  {busyAction === 'publish'
                    ? '正在发布…'
                    : canPublish
                      ? `发布 ${state.target_version}`
                      : `强制发布 ${state.target_version}`}
                </span>
              </button>
            </>
          )}
        </div>
      </div>
    </div>
  );
}

function ExperienceReviewCard({ state, sessionId }: { state: ModelingSessionState; sessionId: string }) {
  const exp = state.experience_review;
  const commitExperiences = useModelingStudioStore((s) => s.commitExperiences);
  const busyAction = useModelingStudioStore((s) => s.busyAction);

  const [approver, setApprover] = useState(exp?.approver || '业务专家');
  const [decisions, setDecisions] = useState<Record<string, 'approve' | 'reject'>>({});
  const [editingId, setEditingId] = useState<string | null>(null);
  const [revisions, setRevisions] = useState<Record<string, string>>({});

  useEffect(() => {
    if (!exp) return;
    const init: Record<string, 'approve' | 'reject'> = {};
    for (const c of exp.cards) {
      if (!c.blocked) {
        init[c.card_id] = c.decision === 'reject' ? 'reject' : 'approve';
      }
    }
    setDecisions(init);
    setApprover(exp.approver || '业务专家');
  }, [exp?.cards.length, exp?.committed, exp?.approver]);

  if (!exp) return null;

  const approvedCount = Object.values(decisions).filter((v) => v === 'approve').length;

  return (
    <div className="ms-card ms-card--elevated" data-testid="modeling-studio-card-experience-review">
      <div className="ms-card-head">
        <div className="ms-card-title">
          <SwarmExpertAvatar roleKey="review_auditor" alt="经验审阅" sizeClass="ms-swarm-avatar--sm" />
          <span>一线经验签批</span>
          <span className={`ms-pill ${exp.committed ? 'ms-pill--success' : 'ms-pill--warn'}`}>
            {exp.committed ? '已签批生效' : `${approvedCount} 条待你签批`}
          </span>
        </div>
        <button
          type="button"
          className="ms-cite-btn"
          data-testid="modeling-studio-open-eval-btn"
          onClick={() => openApplicationTaskPanelTab(MODELING_TAB_EVAL)}
        >
          <span>查看检查结果</span>
          <ExternalLink size={10} />
        </button>
      </div>
      <div className="ms-bp-hint">{exp.intro}</div>

      <div className="ms-exp-stack">
        {exp.cards.map((card) => {
          const dec = card.blocked ? 'blocked' : decisions[card.card_id] || 'approve';
          const isEditing = editingId === card.card_id;
          return (
            <div
              key={card.card_id}
              className={`ms-exp-card ${
                card.blocked ? 'ms-exp-card--blocked' : dec === 'reject' ? 'ms-exp-card--rejected' : ''
              }`}
              data-testid="modeling-studio-experience-item"
              data-variant={card.card_id}
            >
              <div className="ms-exp-head">
                <span className={`ms-exp-title ${card.blocked ? 'ms-exp-title--danger' : ''}`}>
                  {card.blocked && (
                    <ShieldAlert size={13} style={{ display: 'inline', marginRight: 4, verticalAlign: '-2px' }} />
                  )}
                  {card.title}
                </span>
                <span
                  className={`ms-pill ${
                    card.blocked ? 'ms-pill--danger' : dec === 'approve' ? 'ms-pill--success' : 'ms-pill--muted'
                  }`}
                >
                  {card.blocked ? '已自动拦截' : dec === 'approve' ? '拟批准' : '已驳回'}
                </span>
              </div>
              {isEditing ? (
                <textarea
                  className="ms-textarea"
                  rows={2}
                  style={{ marginBottom: 6 }}
                  value={revisions[card.card_id] ?? card.body}
                  onChange={(e) => setRevisions((prev) => ({ ...prev, [card.card_id]: e.target.value }))}
                />
              ) : (
                <div className="ms-exp-body">{revisions[card.card_id] ?? card.body}</div>
              )}
              <div className="ms-exp-foot">
                <span className="ms-exp-check">
                  <CheckCircle2 size={11} />
                  <span>{card.check_badge}</span>
                </span>
                {!card.blocked && !exp.committed && (
                  <div className="ms-exp-btns">
                    <button
                      type="button"
                      className={`ms-exp-action ${dec === 'approve' ? 'ms-exp-action--ok' : ''}`}
                      data-testid="modeling-studio-exp-approve-btn"
                      data-variant={card.card_id}
                      onClick={() => setDecisions((prev) => ({ ...prev, [card.card_id]: 'approve' }))}
                    >
                      批准
                    </button>
                    <button
                      type="button"
                      className="ms-exp-action"
                      data-testid="modeling-studio-exp-edit-btn"
                      data-variant={card.card_id}
                      onClick={() => setEditingId(isEditing ? null : card.card_id)}
                    >
                      {isEditing ? '完成' : '修订'}
                    </button>
                    <button
                      type="button"
                      className="ms-exp-action"
                      data-testid="modeling-studio-exp-reject-btn"
                      data-variant={card.card_id}
                      onClick={() => setDecisions((prev) => ({ ...prev, [card.card_id]: 'reject' }))}
                    >
                      驳回
                    </button>
                  </div>
                )}
              </div>
            </div>
          );
        })}
      </div>

      {exp.commit_receipt && (
        <div className="ms-lock-banner" style={{ marginTop: 10 }} data-testid="modeling-studio-experience-receipt">
          <Check size={12} strokeWidth={2.5} />
          <span>
            {exp.commit_receipt.approver} 签批生效（{exp.commit_receipt.elapsed_ms} ms）：已补充{' '}
            {exp.commit_receipt.approved_cards} 条一线经验，主模型结构保持不变。
          </span>
        </div>
      )}

      <div className="ms-exp-signoff-bar">
        <div className="ms-signoff-input-wrap">
          <span className="ms-card-meta">签批人：</span>
          <input
            type="text"
            className="ms-inline-input"
            value={approver}
            disabled={exp.committed}
            data-testid="modeling-studio-approver-input"
            onChange={(e) => setApprover(e.target.value)}
          />
        </div>
        {!exp.committed && (
          <button
            type="button"
            className="ms-btn ms-btn--primary"
            disabled={busyAction === 'commit_experience' || approvedCount === 0}
            data-testid="modeling-studio-commit-experience-btn"
            onClick={() => void commitExperiences(sessionId, decisions, approver, revisions)}
          >
            <span>{busyAction === 'commit_experience' ? '正在生效…' : '确认签批并生效'}</span>
          </button>
        )}
      </div>
    </div>
  );
}

export function ModelingStudioMessageCard({ card, sessionId }: ApplicationPluginMessageCardProps) {
  const sid = (typeof card.data.session_id === 'string' && card.data.session_id) || sessionId || 'new';
  const state = useModelingStudioStore((s) => s.sessions[sid]);
  const loadSessionState = useModelingStudioStore((s) => s.loadSessionState);

  useEffect(() => {
    if (!state && sid && sid !== 'new') {
      void loadSessionState(sid);
    }
  }, [state, sid, loadSessionState]);

  if (!state) return null;

  switch (card.cardType) {
    case 'analysis':
      return <AnalysisCard state={state} />;
    case 'consultation':
      return <ConsultationCard state={state} />;
    case 'blueprint':
      return <BlueprintCard state={state} sessionId={sid} />;
    case 'build_complete':
      return <BuildCompleteCard state={state} sessionId={sid} />;
    case 'experience_review':
      return <ExperienceReviewCard state={state} sessionId={sid} />;
    default:
      return null;
  }
}
