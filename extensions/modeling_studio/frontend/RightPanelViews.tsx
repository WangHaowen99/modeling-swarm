import { Fragment, useEffect, useMemo, useState } from 'react';
import {
  ArrowRight,
  Check,
  CheckCircle2,
  ExternalLink,
  FileText,
  GitBranch,
  Loader2,
  Lock,
  X,
} from 'lucide-react';

import { useModelingStudioStore } from './store';

type ModelSubView = 'relations' | 'flow' | 'instances' | 'cards' | 'sources';

function displayItemName(relPath: string): string {
  const base = relPath.split('/').pop() || relPath;
  return base.replace(/\.md$/i, '');
}

export function ModelViewTab({ sessionId }: { sessionId: string | null }) {
  const sid = sessionId || '';
  const state = useModelingStudioStore((s) => s.sessions[sid]);
  const openCitation = useModelingStudioStore((s) => s.openCitation);
  const previewCitationInline = useModelingStudioStore((s) => s.previewCitationInline);
  const inlineCitation = useModelingStudioStore((s) => s.inlineCitation);
  const inlineExcerpt = useModelingStudioStore((s) => s.inlineCitationExcerpt);
  const inlineLoading = useModelingStudioStore((s) => s.inlineCitationLoading);

  const [subView, setSubView] = useState<ModelSubView>('flow');
  const [selectedStageId, setSelectedStageId] = useState<string | null>(null);
  const [query, setQuery] = useState('');

  const mv = state?.model_view;
  const paramCards = mv?.parameter_cards || [];
  const instancesLedger = mv?.instances_ledger || [];

  useEffect(() => {
    if (!mv?.ledger_rows.length) return;
    if (!inlineCitation) {
      void previewCitationInline(mv.ledger_rows[0].citation, sid);
    }
  }, [mv?.ledger_rows.length, inlineCitation, previewCitationInline, sid]);

  const filteredRows = useMemo(() => {
    if (!mv) return [];
    let rows = mv.ledger_rows;
    if (selectedStageId) {
      const stage = mv.flow_stages.find((s) => s.id === selectedStageId);
      if (stage) {
        const cleanTitle = stage.title.replace(/^\d+\.\s*/, '');
        const byStage = rows.filter(
          (r) =>
            r.group.includes(cleanTitle) ||
            stage.units.some((u) => r.name.includes(u) || u.includes(r.name)),
        );
        if (byStage.length > 0) rows = byStage;
      }
    }
    const q = query.trim().toLowerCase();
    if (!q) return rows;
    return rows.filter(
      (r) =>
        r.name.toLowerCase().includes(q) ||
        r.group.toLowerCase().includes(q) ||
        r.col1.toLowerCase().includes(q) ||
        r.col2.toLowerCase().includes(q) ||
        r.col3.toLowerCase().includes(q),
    );
  }, [mv, query, selectedStageId]);

  const filteredParamCards = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return paramCards;
    return paramCards.filter(
      (c) =>
        c.entity_name.toLowerCase().includes(q) ||
        c.scale.toLowerCase().includes(q) ||
        c.operating_range.toLowerCase().includes(q) ||
        c.summary.toLowerCase().includes(q),
    );
  }, [paramCards, query]);

  const filteredInstances = useMemo(() => {
    const q = query.trim().toLowerCase();
    if (!q) return instancesLedger;
    return instancesLedger.filter(
      (r) =>
        r.name.toLowerCase().includes(q) ||
        r.group.toLowerCase().includes(q) ||
        r.category.toLowerCase().includes(q) ||
        r.summary.toLowerCase().includes(q),
    );
  }, [instancesLedger, query]);

  const inlineSnippet = useMemo(() => {
    if (!inlineExcerpt) return '';
    const target = inlineExcerpt.lines.find((l) => l.highlight) || inlineExcerpt.lines[0];
    if (!target) return '';
    const idx = inlineExcerpt.lines.indexOf(target);
    return inlineExcerpt.lines
      .slice(idx, idx + 3)
      .map((l) => l.text.trim())
      .filter(Boolean)
      .join(' ')
      .slice(0, 140);
  }, [inlineExcerpt]);

  if (!mv) {
    const progress = state?.progress;
    return (
      <div className="ms-panel" data-testid="modeling-studio-tab-view-empty">
        {progress?.running ? (
          <div className="ms-live-progress">
            <div className="ms-live-progress-head">
              <span className="ms-live-progress-title">
                <Loader2 size={13} className="ms-spin" />
                <span>{progress.label || '正在整理模型内容…'}</span>
              </span>
              <span className="ms-live-progress-meta">
                {progress.total > 0 ? `${progress.done} / ${progress.total}` : ''}
              </span>
            </div>
            <div className="ms-live-progress-track">
              <div
                className="ms-live-progress-fill"
                style={{ width: `${Math.max(progress.pct || 0, 10)}%` }}
              />
            </div>
          </div>
        ) : (
          <div className="ms-card-meta">确认建模方案并开始生成后，这里会实时展示整理好的业务对象、规则与关系。</div>
        )}
      </div>
    );
  }

  return (
    <div className="ms-panel" data-testid="modeling-studio-tab-view">
      <div className="ms-subtab-bar">
        <div className="ms-subtabs" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={subView === 'relations'}
            className={`ms-subtab ${subView === 'relations' ? 'ms-subtab--active' : ''}`}
            data-testid="modeling-studio-subtab-relations"
            onClick={() => setSubView('relations')}
          >
            对象关系
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={subView === 'flow'}
            className={`ms-subtab ${subView === 'flow' ? 'ms-subtab--active' : ''}`}
            data-testid="modeling-studio-subtab-flow"
            onClick={() => setSubView('flow')}
          >
            结构与清单
          </button>
          {instancesLedger.length > 0 && (
            <button
              type="button"
              role="tab"
              aria-selected={subView === 'instances'}
              className={`ms-subtab ${subView === 'instances' ? 'ms-subtab--active' : ''}`}
              data-testid="modeling-studio-subtab-instances"
              onClick={() => setSubView('instances')}
            >
              实例清单 ({instancesLedger.length})
            </button>
          )}
          {paramCards.length > 0 && (
            <button
              type="button"
              role="tab"
              aria-selected={subView === 'cards'}
              className={`ms-subtab ${subView === 'cards' ? 'ms-subtab--active' : ''}`}
              data-testid="modeling-studio-subtab-cards"
              onClick={() => setSubView('cards')}
            >
              要点卡 ({paramCards.length})
            </button>
          )}
          <button
            type="button"
            role="tab"
            aria-selected={subView === 'sources'}
            className={`ms-subtab ${subView === 'sources' ? 'ms-subtab--active' : ''}`}
            data-testid="modeling-studio-subtab-sources"
            onClick={() => setSubView('sources')}
          >
            原始资料
          </button>
        </div>
        <div className="ms-subtab-pills">
          {mv.stats_pills.map((pill, i) => (
            <span
              key={pill}
              className={`ms-pill ${i === mv.stats_pills.length - 1 ? 'ms-pill--success' : 'ms-pill--muted'}`}
            >
              {pill}
            </span>
          ))}
        </div>
      </div>

      {subView === 'relations' && (
        <div className="ms-rel-view" data-testid="modeling-studio-relations-view">
          {mv.relations.length > 0 ? (
            <div className="ms-table-wrap">
              <table className="ms-table">
                <thead>
                  <tr>
                    <th>主体</th>
                    <th>关联方式</th>
                    <th>关联对象</th>
                  </tr>
                </thead>
                <tbody>
                  {mv.relations.map((rel, i) => (
                    <tr key={`${rel.from}-${rel.label}-${rel.to}-${i}`}>
                      <td style={{ fontWeight: 600 }}>{rel.from}</td>
                      <td>
                        <span className="ms-stage-pill ms-stage-pill--blue">{rel.label}</span>
                      </td>
                      <td style={{ fontWeight: 600 }}>{rel.to}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          ) : (
            <div className="ms-card-meta">当前整理的内容中暂未发现明确的跨对象关联。</div>
          )}
        </div>
      )}

      {subView === 'instances' && instancesLedger.length > 0 && (
        <div className="ms-ledger-section" data-testid="modeling-studio-instances-view">
          <div className="ms-panel-head">
            <span className="ms-ledger-heading">实例清单</span>
            <input
              type="text"
              className="ms-search-input"
              style={{ width: 180 }}
              placeholder="搜索条目、分类或说明…"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
          </div>
          <div className="ms-table-wrap">
            <table className="ms-table">
              <thead>
                <tr>
                  <th>名称</th>
                  <th>分组</th>
                  <th>分类</th>
                  <th>核心说明</th>
                  <th>原文出处</th>
                </tr>
              </thead>
              <tbody>
                {filteredInstances.map((row) => (
                  <tr key={row.id}>
                    <td style={{ fontWeight: 600, whiteSpace: 'nowrap' }}>{row.name}</td>
                    <td>
                      <span className="ms-stage-pill ms-stage-pill--purple">{row.group}</span>
                    </td>
                    <td className="ms-table-col1">{row.category}</td>
                    <td className="ms-table-desc" title={row.summary}>
                      {row.summary}
                    </td>
                    <td style={{ whiteSpace: 'nowrap' }}>
                      <button
                        type="button"
                        className="ms-cite-btn"
                        onClick={() => void openCitation(row.citation, sid)}
                      >
                        <span>{row.citation.label}</span>
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {subView === 'cards' && paramCards.length > 0 && (
        <div className="ms-ledger-section" data-testid="modeling-studio-param-cards-view">
          <div className="ms-panel-head">
            <span className="ms-ledger-heading">档案要点摘要</span>
            <input
              type="text"
              className="ms-search-input"
              style={{ width: 180 }}
              placeholder="搜索主体、规模或要点…"
              value={query}
              onChange={(e) => setQuery(e.target.value)}
            />
          </div>
          <div className="ms-table-wrap">
            <table className="ms-table">
              <thead>
                <tr>
                  <th>主体名称</th>
                  <th>规模 / 能力</th>
                  <th>运行范围</th>
                  <th>核心要点</th>
                  <th>原文出处</th>
                </tr>
              </thead>
              <tbody>
                {filteredParamCards.map((card) => {
                  const isCited =
                    inlineCitation?.file === card.citation.file &&
                    inlineCitation?.line === card.citation.line;
                  return (
                    <tr key={card.id} className={isCited ? 'ms-table-row--active' : ''}>
                      <td style={{ fontWeight: 600, whiteSpace: 'nowrap' }}>{card.entity_name}</td>
                      <td className="ms-table-col1">{card.scale}</td>
                      <td className="ms-table-col1">{card.operating_range}</td>
                      <td className="ms-table-desc" title={card.summary}>
                        {card.summary}
                      </td>
                      <td style={{ whiteSpace: 'nowrap' }}>
                        <button
                          type="button"
                          className={`ms-cite-btn ${isCited ? 'ms-cite-btn--active' : ''}`}
                          onClick={() => void previewCitationInline(card.citation, sid)}
                        >
                          <span className="ms-cite-tag">MD</span>
                          <span>{card.citation.label}</span>
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {subView === 'sources' && (
        <div className="ms-sources-view" data-testid="modeling-studio-sources-view">
          <div className="ms-table-wrap">
            <table className="ms-table">
              <thead>
                <tr>
                  <th>资料名称</th>
                  <th>类型</th>
                  <th>大小</th>
                  <th>查看原文</th>
                </tr>
              </thead>
              <tbody>
                {mv.source_files.map((sf) => (
                  <tr key={sf.path || sf.name}>
                    <td style={{ fontWeight: 500 }}>{sf.name}</td>
                    <td className="ms-card-meta">{sf.role}</td>
                    <td className="ms-card-meta">{sf.kb} KB</td>
                    <td>
                      <button
                        type="button"
                        className="ms-cite-btn"
                        data-testid="modeling-studio-source-open-btn"
                        data-variant={sf.name}
                        onClick={() =>
                          void openCitation({ label: `${sf.name} · 第 1 行`, file: sf.path, line: 1 }, sid)
                        }
                      >
                        <span className="ms-cite-tag">MD</span>
                        <span>预览</span>
                      </button>
                    </td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {subView === 'flow' && (
        <>
          {mv.flow_stages.length > 0 && (
            <div className="ms-flow-box" data-testid="modeling-studio-flow-stages">
              <div className="ms-flow-legend-row">
                <span className="ms-card-meta">点击分组可快速筛选下方清单</span>
                {selectedStageId && (
                  <button
                    type="button"
                    className="ms-link-btn"
                    onClick={() => setSelectedStageId(null)}
                  >
                    显示全部
                  </button>
                )}
              </div>

              <div className="ms-flow-chain">
                {mv.flow_stages.map((st, idx) => {
                  const isSelected = selectedStageId === st.id;
                  const toneClass =
                    st.kind_key === 'loop'
                      ? 'ms-flow-node--loop'
                      : st.kind_key === 'sink'
                        ? 'ms-flow-node--end'
                        : 'ms-flow-node--seq';
                  return (
                    <Fragment key={st.id}>
                      <button
                        type="button"
                        className={`ms-flow-node ${toneClass} ${isSelected ? 'ms-flow-node--selected' : ''}`}
                        data-testid="modeling-studio-flow-stage"
                        data-variant={st.id}
                        onClick={() => setSelectedStageId(isSelected ? null : st.id)}
                      >
                        <div className="ms-flow-node-title">{st.title}</div>
                        <ul className="ms-flow-node-units">
                          {st.units.slice(0, 4).map((u) => (
                            <li key={u}>· {u}</li>
                          ))}
                        </ul>
                        <div className="ms-flow-node-foot">{st.note}</div>
                      </button>
                      {idx < mv.flow_stages.length - 1 && (
                        <span className="ms-flow-arrow" aria-hidden="true">
                          <ArrowRight size={13} />
                        </span>
                      )}
                    </Fragment>
                  );
                })}
              </div>
            </div>
          )}

          <div className="ms-ledger-section">
            <div className="ms-panel-head">
              <span className="ms-ledger-heading">{mv.ledger_title}</span>
              <input
                type="text"
                className="ms-search-input"
                style={{ width: 180 }}
                placeholder="搜索名称、说明或来源…"
                value={query}
                data-testid="modeling-studio-ledger-search"
                onChange={(e) => setQuery(e.target.value)}
              />
            </div>
            <div className="ms-table-wrap">
              <table className="ms-table" data-testid="modeling-studio-ledger-table">
                <thead>
                  <tr>
                    {mv.ledger_columns.map((col) => (
                      <th key={col}>{col}</th>
                    ))}
                  </tr>
                </thead>
                <tbody>
                  {filteredRows.map((row) => {
                    const isCited =
                      inlineCitation?.file === row.citation.file &&
                      inlineCitation?.line === row.citation.line;
                    return (
                      <tr
                        key={row.id}
                        className={isCited ? 'ms-table-row--active' : ''}
                        data-testid="modeling-studio-ledger-row"
                        data-variant={row.id}
                      >
                        <td style={{ fontWeight: 600, whiteSpace: 'nowrap' }}>{row.name}</td>
                        <td style={{ whiteSpace: 'nowrap' }}>
                          <span
                            className={`ms-stage-pill ${
                              row.group_tone === 'purple' ? 'ms-stage-pill--purple' : 'ms-stage-pill--blue'
                            }`}
                          >
                            {row.group}
                          </span>
                        </td>
                        <td className="ms-table-col1" title={row.col1}>
                          {row.col1}
                        </td>
                        <td className="ms-table-desc" title={row.col2}>
                          {row.col2}
                        </td>
                        <td style={{ whiteSpace: 'nowrap' }}>
                          <button
                            type="button"
                            className={`ms-cite-btn ${isCited ? 'ms-cite-btn--active' : ''}`}
                            data-testid="modeling-studio-ledger-cite-btn"
                            data-variant={row.id}
                            onClick={() => void previewCitationInline(row.citation, sid)}
                          >
                            <span className="ms-cite-tag">MD</span>
                            <span>{row.citation.label}</span>
                          </button>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>

            {inlineCitation && (
              <div className="ms-inline-cite-bar" data-testid="modeling-studio-inline-citation-bar">
                <div className="ms-inline-cite-text">
                  <strong>
                    原文摘录 · {inlineCitation.label}（第 {inlineCitation.line} 行）：
                  </strong>
                  <span>
                    {inlineLoading
                      ? '正在读取原文…'
                      : inlineSnippet
                        ? `「${inlineSnippet}…」`
                        : inlineCitation.file.split('/').pop()}
                  </span>
                </div>
                <button
                  type="button"
                  className="ms-inline-cite-open"
                  data-testid="modeling-studio-inline-citation-open-full"
                  onClick={() => void openCitation(inlineCitation, sid)}
                >
                  <span>打开全文</span>
                  <ExternalLink size={11} />
                </button>
              </div>
            )}
          </div>
        </>
      )}
    </div>
  );
}

export function DiffReviewTab({ sessionId }: { sessionId: string | null }) {
  const sid = sessionId || '';
  const state = useModelingStudioStore((s) => s.sessions[sid]);
  const publishModel = useModelingStudioStore((s) => s.publishModel);
  const busyAction = useModelingStudioStore((s) => s.busyAction);

  const dr = state?.diff_review;
  const [selectedCommitId, setSelectedCommitId] = useState<string>('');
  const [diffMode, setDiffMode] = useState<'inline' | 'split'>('inline');

  const activeCommit = dr
    ? dr.commits.find((c) => c.id === (selectedCommitId || dr.active_commit_id)) ||
      dr.commits[dr.commits.length - 1]
    : undefined;

  const splitPairs = useMemo(() => {
    if (!activeCommit) return [];
    const rows: Array<{
      left?: (typeof activeCommit.diff_lines)[number];
      right?: (typeof activeCommit.diff_lines)[number];
    }> = [];
    for (const line of activeCommit.diff_lines) {
      if (line.kind === 'del') rows.push({ left: line });
      else if (line.kind === 'add') {
        const last = rows[rows.length - 1];
        if (last && last.left && !last.right) last.right = line;
        else rows.push({ right: line });
      } else {
        rows.push({ left: line, right: line });
      }
    }
    return rows;
  }, [activeCommit]);

  if (!dr || dr.commits.length === 0) {
    return (
      <div className="ms-panel" data-testid="modeling-studio-tab-diff-empty">
        <div className="ms-card-meta">自动检查发现问题并执行局部修复后，这里会展示每处修改的前后对比。</div>
      </div>
    );
  }

  const modifiedCount = dr.file_tree.filter((item) => !item.locked).length;
  const lockedCount = dr.file_tree.filter((item) => item.locked).length;

  return (
    <div className="ms-panel ms-panel--diff" data-testid="modeling-studio-tab-diff">
      <div className="ms-diff-topbar">
        <div className="ms-diff-rounds">
          <span className="ms-diff-branch">
            <GitBranch size={13} />
            <span>修改记录</span>
          </span>
          {dr.commits.map((c, idx) => {
            const active = activeCommit?.id === c.id;
            return (
              <Fragment key={c.id}>
                {idx > 0 && <ArrowRight size={11} className="ms-card-meta" />}
                <button
                  type="button"
                  className={`ms-round-pill ${active ? 'ms-round-pill--active' : ''}`}
                  data-testid="modeling-studio-diff-round-btn"
                  data-variant={c.id}
                  onClick={() => setSelectedCommitId(c.id)}
                >
                  <span>{c.label}</span>
                  {active && (
                    <span className="ms-round-delta">
                      (+{c.added}/-{c.deleted})
                    </span>
                  )}
                </button>
              </Fragment>
            );
          })}
        </div>
        <span className="ms-lock-pill">
          <Lock size={11} />
          <span>{dr.lock_notice || '仅修改问题项，其余已锁定保护'}</span>
        </span>
      </div>

      <div className="ms-diff-body">
        <div className="ms-lock-tree" data-testid="modeling-studio-lock-tree">
          <div className="ms-lock-tree-head">本次涉及内容</div>
          <div className="ms-lock-tree-items">
            {dr.file_tree.map((item) => (
              <div
                key={item.id}
                className={`ms-lock-item ${item.locked ? '' : 'ms-lock-item--editable'}`}
                data-testid="modeling-studio-lock-item"
                data-variant={item.id}
                title={item.label}
              >
                <span className="ms-lock-item-label">{displayItemName(item.label)}</span>
                {item.locked ? (
                  <Lock size={11} className="ms-lock-icon" />
                ) : (
                  <span className="ms-lock-badge">{item.badge}</span>
                )}
              </div>
            ))}
          </div>
          <div className="ms-lock-tree-foot">
            修改 {modifiedCount} 项 · 锁定保护 {lockedCount} 项
          </div>
        </div>

        <div className="ms-diff-pane">
          <div className="ms-diff-pane-head">
            <div className="ms-diff-file-title" title={activeCommit?.file_name || ''}>
              <strong>{displayItemName(activeCommit?.file_name || '')}</strong>
            </div>
            <div className="ms-diff-pane-tools">
              <div className="ms-seg-toggle">
                <button
                  type="button"
                  className={diffMode === 'inline' ? 'is-active' : ''}
                  onClick={() => setDiffMode('inline')}
                >
                  逐行对比
                </button>
                <button
                  type="button"
                  className={diffMode === 'split' ? 'is-active' : ''}
                  onClick={() => setDiffMode('split')}
                >
                  左右对照
                </button>
              </div>
            </div>
          </div>

          <div className="ms-diff-viewer" data-testid="modeling-studio-diff-code">
            {diffMode === 'inline'
              ? activeCommit?.diff_lines.map((line, i) => (
                  <div
                    key={i}
                    className={`ms-diff-line ${
                      line.kind === 'add'
                        ? 'ms-diff-line--add'
                        : line.kind === 'del'
                          ? 'ms-diff-line--del'
                          : line.kind === 'hunk'
                            ? 'ms-diff-line--hunk'
                            : ''
                    }`}
                  >
                    <span className="ms-src-ln">{line.ln}</span>
                    <span className="ms-diff-mark">{line.mark}</span>
                    <span className="ms-diff-code">{line.text}</span>
                  </div>
                ))
              : splitPairs.map((pair, i) => (
                  <div key={i} className="ms-diff-split-row">
                    <div
                      className={`ms-diff-split-cell ${
                        pair.left?.kind === 'del'
                          ? 'ms-diff-line--del'
                          : pair.left?.kind === 'hunk'
                            ? 'ms-diff-line--hunk'
                            : ''
                      }`}
                    >
                      <span className="ms-src-ln">{pair.left?.ln ?? ''}</span>
                      <span className="ms-diff-code">{pair.left?.text ?? ''}</span>
                    </div>
                    <div
                      className={`ms-diff-split-cell ${
                        pair.right?.kind === 'add'
                          ? 'ms-diff-line--add'
                          : pair.right?.kind === 'hunk'
                            ? 'ms-diff-line--hunk'
                            : ''
                      }`}
                    >
                      <span className="ms-src-ln">{pair.right?.ln ?? ''}</span>
                      <span className="ms-diff-code">{pair.right?.text ?? ''}</span>
                    </div>
                  </div>
                ))}
          </div>

          <div className="ms-diff-gates" data-testid="modeling-studio-diff-gates">
            {(activeCommit?.gates?.length ? activeCommit.gates : dr.gates).map((g, idx) => (
              <div
                key={`${g.title}-${idx}`}
                className={`ms-diff-gate-tile ${g.ok ? '' : 'ms-diff-gate-tile--fail'}`}
                title={g.detail}
              >
                {g.ok ? (
                  <CheckCircle2 size={12} className="ms-icon-ok" />
                ) : (
                  <X size={12} className="ms-text-danger" />
                )}
                <span>{g.title}</span>
              </div>
            ))}
          </div>
        </div>
      </div>

      <div className="ms-diff-foot-actions">
        {state.stage === 'published' ? (
          <span className="ms-pill ms-pill--success" data-testid="modeling-studio-published-badge">
            <CheckCircle2 size={12} />
            <span>
              已正式发布 {state.published?.version}（{state.published?.timestamp}）
            </span>
          </span>
        ) : (
          <>
            <button
              type="button"
              className="ms-btn"
              disabled={busyAction === 'publish'}
              data-testid="modeling-studio-discard-draft-btn"
              onClick={() => void publishModel(sid, 'discard')}
            >
              放弃草稿
            </button>
            <button
              type="button"
              className="ms-btn ms-btn--primary"
              disabled={busyAction === 'publish'}
              data-testid="modeling-studio-publish-version-btn"
              onClick={() => void publishModel(sid, 'publish')}
            >
              <span>{busyAction === 'publish' ? '正在发布…' : `确认并发布 ${state.target_version}`}</span>
            </button>
          </>
        )}
      </div>
    </div>
  );
}

export function EvalViewTab({ sessionId }: { sessionId: string | null }) {
  const sid = sessionId || '';
  const state = useModelingStudioStore((s) => s.sessions[sid]);
  const openCitation = useModelingStudioStore((s) => s.openCitation);
  const askModelConsumer = useModelingStudioStore((s) => s.askModelConsumer);
  const runEvolutionFlywheel = useModelingStudioStore((s) => s.runEvolutionFlywheel);
  const busyAction = useModelingStudioStore((s) => s.busyAction);
  const askResult = useModelingStudioStore((s) => s.askResult);
  const askLoading = useModelingStudioStore((s) => s.askLoading);
  const askError = useModelingStudioStore((s) => s.askError);
  const [askInput, setAskInput] = useState('');
  const ev = state?.evaluation;
  const runSummary = state?.run_summary;
  const evalSuite = ev?.eval_suite;
  const flywheel = ev?.flywheel;

  if (!ev) {
    return (
      <div className="ms-panel" data-testid="modeling-studio-tab-eval-empty">
        <div className="ms-card-meta">模型生成完成后，这里会展示自动质量检查结果、测试题评分与试问验货。</div>
      </div>
    );
  }

  return (
    <div className="ms-panel" data-testid="modeling-studio-tab-eval">
      <div className="ms-kpi-grid-4">
        {ev.metrics.map((kpi) => (
          <div key={kpi.label} className="ms-kpi-card" data-testid="modeling-studio-eval-kpi" data-variant={kpi.label}>
            <div className="ms-kpi-label">{kpi.label}</div>
            <div className="ms-kpi-value-row">
              <span className={`ms-kpi-value ${kpi.ok ? '' : 'ms-text-danger'}`}>{kpi.value}</span>
            </div>
          </div>
        ))}
      </div>

      <div className="ms-lock-banner" style={{ marginBottom: 10 }}>
        <Check size={12} strokeWidth={2.5} />
        <span>{ev.headline}</span>
      </div>

      {runSummary && runSummary.total_calls > 0 && (
        <div className="ms-run-meta-bar" data-testid="modeling-studio-run-summary">
          <span>使用模型：{runSummary.model_name || '当前会话模型'}</span>
          <span>累计耗时：{runSummary.total_elapsed_s.toFixed(1)} 秒</span>
          <span>调用次数：{runSummary.total_calls} 次</span>
        </div>
      )}

      <div className="ms-ask-box" data-testid="modeling-studio-consumer-ask-box">
        <div className="ms-bp-sec-head" style={{ marginBottom: 6 }}>
          <span>试问模型（隔离只读消费端）</span>
          {askResult?.elapsed_s !== undefined && (
            <span className="ms-card-meta">{askResult.elapsed_s.toFixed(1)} 秒</span>
          )}
        </div>
        <div className="ms-ask-row">
          <input
            type="text"
            className="ms-search-input"
            style={{ flex: 1 }}
            placeholder="输入业务问题验证模型回答（仅查模型，不翻原文）…"
            value={askInput}
            data-testid="modeling-studio-consumer-ask-input"
            onChange={(e) => setAskInput(e.target.value)}
            onKeyDown={(e) => {
              if (e.key === 'Enter' && askInput.trim() && !askLoading) {
                void askModelConsumer(sid, askInput);
              }
            }}
          />
          <button
            type="button"
            className="ms-btn ms-btn--primary"
            disabled={askLoading || !askInput.trim()}
            data-testid="modeling-studio-consumer-ask-btn"
            onClick={() => void askModelConsumer(sid, askInput)}
          >
            {askLoading ? '查询中…' : '试问'}
          </button>
        </div>
        {askError && <div className="ms-text-danger" style={{ fontSize: 12, marginTop: 6 }}>{askError}</div>}
        {askResult && (
          <div className="ms-ask-answer" data-testid="modeling-studio-consumer-ask-result">
            {askResult.recommended_items && askResult.recommended_items.length > 0 && (
              <div className="ms-field-chips" style={{ marginBottom: 6 }}>
                {askResult.recommended_items.map((item) => (
                  <span key={item} className="ms-pill ms-pill--success">
                    {item}
                  </span>
                ))}
              </div>
            )}
            <div className="ms-ask-answer-text">{askResult.answer}</div>
            {askResult.citations && askResult.citations.length > 0 && (
              <div className="ms-field-chips" style={{ marginTop: 6 }}>
                {askResult.citations.map((cit, i) => (
                  <button
                    key={`${cit.file}-${cit.line}-${i}`}
                    type="button"
                    className="ms-cite-btn"
                    onClick={() => void openCitation(cit, sid)}
                  >
                    <span>{cit.label}</span>
                  </button>
                ))}
              </div>
            )}
          </div>
        )}
      </div>

      {(flywheel || ev.has_dev_suite) && (
        <div className="ms-inset-tray" style={{ marginBottom: 10 }} data-testid="modeling-studio-flywheel-card">
          <div className="ms-bp-sec-head" style={{ marginBottom: 8 }}>
            <span>自动优化迭代</span>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              {flywheel && (
                <span className={`ms-pill ${flywheel.score_delta > 0 ? 'ms-pill--success' : 'ms-pill--warn'}`}>
                  {(flywheel.baseline_score * 100).toFixed(1)} → {(flywheel.final_score * 100).toFixed(1)}
                  {flywheel.score_delta !== 0
                    ? ` (${flywheel.score_delta > 0 ? '+' : ''}${(flywheel.score_delta * 100).toFixed(1)})`
                    : ''}
                </span>
              )}
              {ev.has_dev_suite && (
                <button
                  type="button"
                  className="ms-btn ms-btn--primary"
                  disabled={busyAction === 'flywheel'}
                  data-testid="modeling-studio-run-flywheel-btn"
                  onClick={() => void runEvolutionFlywheel(sid)}
                >
                  {busyAction === 'flywheel' ? '优化中…' : flywheel ? '继续优化' : '开始自动优化'}
                </button>
              )}
            </div>
          </div>
          {flywheel && (
            <>
              <div className="ms-run-meta-bar" style={{ marginBottom: 8 }}>
                <span>已采纳：{flywheel.promoted} 轮</span>
                <span>已回滚：{flywheel.rolled_back} 轮</span>
                <span>耗时：{flywheel.elapsed_s.toFixed(1)} 秒</span>
              </div>
              {flywheel.rounds.length > 0 && (
                <div className="ms-table-wrap">
                  <table className="ms-table">
                    <thead>
                      <tr>
                        <th>轮次</th>
                        <th>目标</th>
                        <th>结果</th>
                        <th>分数变化</th>
                        <th>说明</th>
                      </tr>
                    </thead>
                    <tbody>
                      {flywheel.rounds.slice(-8).map((r) => {
                        const bVal = r.before_composite ?? r.before_score ?? 0;
                        const aVal = r.after_composite ?? r.after_score ?? bVal;
                        return (
                          <tr key={`${r.round}-${r.stage_id || r.kind || 'r'}`}>
                            <td style={{ whiteSpace: 'nowrap' }}>#{r.round}</td>
                            <td style={{ whiteSpace: 'nowrap' }}>{r.stage_id || displayItemName(r.file || '') || '-'}</td>
                            <td>
                              <span
                                className={`ms-pill ${
                                  r.decision === 'PROMOTE' || r.decision === 'CONVERGED'
                                    ? 'ms-pill--success'
                                    : r.decision === 'LOCKED'
                                      ? 'ms-pill--warn'
                                      : 'ms-pill--danger'
                                }`}
                              >
                                {r.decision === 'PROMOTE'
                                  ? '已采纳'
                                  : r.decision === 'LOCKED'
                                    ? '已锁定'
                                    : r.decision === 'CONVERGED'
                                      ? '已收敛'
                                      : '已回滚'}
                              </span>
                            </td>
                            <td style={{ whiteSpace: 'nowrap' }}>
                              {(bVal * 100).toFixed(1)} → {(aVal * 100).toFixed(1)}
                            </td>
                            <td title={r.note || ''}>{(r.note || '').slice(0, 60)}</td>
                          </tr>
                        );
                      })}
                    </tbody>
                  </table>
                </div>
              )}
            </>
          )}
        </div>
      )}

      {evalSuite && evalSuite.total > 0 && (
        <div className="ms-inset-tray" style={{ marginBottom: 10 }} data-testid="modeling-studio-eval-suite">
          <div className="ms-bp-sec-head" style={{ marginBottom: 8 }}>
            <span>{evalSuite.suite_name || '测试题实测结果'}</span>
            <span className="ms-pill ms-pill--success">
              综合分 {(evalSuite.weighted_score * 100).toFixed(1)}
              {evalSuite.score_delta !== 0
                ? ` (${evalSuite.score_delta > 0 ? '+' : ''}${(evalSuite.score_delta * 100).toFixed(1)})`
                : ''}
            </span>
          </div>
          <div className="ms-run-meta-bar" style={{ marginBottom: 8 }}>
            <span>通过：{evalSuite.pass}/{evalSuite.total}</span>
            <span>部分通过：{evalSuite.partial}</span>
            <span>未通过：{evalSuite.fail}</span>
            <span>总耗时：{evalSuite.total_elapsed_s.toFixed(1)} 秒</span>
          </div>
          <div className="ms-table-wrap">
            <table className="ms-table">
              <thead>
                <tr>
                  <th>题号</th>
                  <th>判定</th>
                  <th>题目</th>
                  <th>评分说明</th>
                </tr>
              </thead>
              <tbody>
                {evalSuite.cases.map((c) => (
                  <tr key={c.id}>
                    <td style={{ whiteSpace: 'nowrap', fontWeight: 500 }}>{c.id}</td>
                    <td>
                      <span
                        className={`ms-pill ${
                          c.verdict === 'pass'
                            ? 'ms-pill--success'
                            : c.verdict === 'partial'
                              ? 'ms-pill--warn'
                              : 'ms-pill--danger'
                        }`}
                      >
                        {c.verdict === 'pass' ? '通过' : c.verdict === 'partial' ? '部分通过' : '未通过'}
                      </span>
                    </td>
                    <td title={c.question}>{c.question.slice(0, 48)}{c.question.length > 48 ? '…' : ''}</td>
                    <td title={c.reason}>{c.reason}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {ev.issues.length > 0 ? (
        <div className="ms-table-wrap">
          <table className="ms-table" data-testid="modeling-studio-eval-audit-table">
            <thead>
              <tr>
                <th>状态</th>
                <th>问题类型</th>
                <th>所在条目</th>
                <th>具体说明</th>
              </tr>
            </thead>
            <tbody>
              {ev.issues.map((item, idx) => (
                <tr
                  key={`${item.file}-${item.code}-${idx}`}
                  data-testid="modeling-studio-eval-audit-row"
                  data-variant={item.code}
                >
                  <td>
                    <span className={`ms-pill ${item.severity === 'error' ? 'ms-pill--danger' : 'ms-pill--warn'}`}>
                      {item.severity === 'error' ? '需修复' : '提示'}
                    </span>
                  </td>
                  <td style={{ whiteSpace: 'nowrap', fontWeight: 500 }}>{item.label || item.code}</td>
                  <td className="ms-card-meta" title={item.file}>
                    {displayItemName(item.file)}
                  </td>
                  <td>{item.message}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <div className="ms-card-meta">全部检查通过，业务对象、关联关系、数据字段与原文出处均已核对无误。</div>
      )}

      {ev.reconcile?.missing_items && ev.reconcile.missing_items.length > 0 && (
        <div className="ms-inset-tray" style={{ marginTop: 10 }}>
          <div className="ms-bp-sec-head" style={{ marginBottom: 6 }}>
            <span>原文中提及但尚未独立建项的内容（供参考）</span>
            <span className="ms-pill ms-pill--muted">{ev.reconcile.missing_items.length} 项</span>
          </div>
          <div className="ms-field-chips">
            {ev.reconcile.missing_items.slice(0, 12).map((mi, idx) => {
              const lineMatch = /L(\d+)/.exec(mi.lines || '');
              const lineNo = lineMatch ? parseInt(lineMatch[1], 10) : 1;
              return (
                <button
                  key={`${mi.name}-${idx}`}
                  type="button"
                  className="ms-cite-btn"
                  onClick={() =>
                    mi.file &&
                    void openCitation(
                      { label: `${mi.name} · ${mi.lines || '原文'}`, file: mi.file, line: lineNo },
                      sid,
                    )
                  }
                >
                  <span>{mi.name}</span>
                  {mi.lines && <span className="ms-card-meta">{mi.lines}</span>}
                </button>
              );
            })}
          </div>
        </div>
      )}
    </div>
  );
}

export function SourceCitationModal({ sessionId }: { sessionId?: string | null }) {
  const activeCitation = useModelingStudioStore((s) => s.activeCitation);
  const excerpt = useModelingStudioStore((s) => s.citationExcerpt);
  const loading = useModelingStudioStore((s) => s.citationLoading);
  const error = useModelingStudioStore((s) => s.citationError);
  const closeCitation = useModelingStudioStore((s) => s.closeCitation);

  if (!activeCitation) return null;

  return (
    <div
      className="ms-modal-backdrop"
      data-testid="modeling-studio-citation-modal"
      data-session={sessionId || ''}
      onClick={(e) => {
        if (e.target === e.currentTarget) closeCitation();
      }}
    >
      <div className="ms-modal">
        <div className="ms-modal-head">
          <div className="ms-card-title">
            <FileText size={15} />
            <span>{activeCitation.label}</span>
            {excerpt && (
              <span className="ms-card-meta">
                {excerpt.name} · 第 {excerpt.line}/{excerpt.total_lines} 行
              </span>
            )}
          </div>
          <button
            type="button"
            className="ms-chip-remove"
            aria-label="关闭原文定位"
            data-testid="modeling-studio-citation-modal-close"
            onClick={closeCitation}
          >
            <X size={15} />
          </button>
        </div>
        <div className="ms-modal-body" data-testid="modeling-studio-citation-lines">
          {loading && <div style={{ padding: '12px 16px' }}>正在读取原文…</div>}
          {error && <div style={{ padding: '12px 16px', color: 'var(--color-feedback-danger)' }}>{error}</div>}
          {excerpt?.lines.map((item) => (
            <div
              key={item.no}
              className={`ms-src-line ${item.highlight ? 'ms-src-line--hl' : ''}`}
              data-testid={item.highlight ? 'modeling-studio-citation-highlight-line' : undefined}
            >
              <span className="ms-src-ln">{item.no}</span>
              <span>{item.text || ' '}</span>
            </div>
          ))}
        </div>
      </div>
    </div>
  );
}
