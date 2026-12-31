import { Fragment, useEffect, useMemo, useRef, useState, type CSSProperties } from 'react';
import {
  ArrowRight,
  Check,
  CheckCircle2,
  ExternalLink,
  FileText,
  GitBranch,
  Loader2,
  Lock,
  Plus,
  SlidersHorizontal,
  X,
} from 'lucide-react';

import { webRequest } from '../../../channels/web/frontend/src/services/webClient';
import { MarkdownRenderer } from '../../../channels/web/frontend/src/components/MarkdownRenderer';
import { useModelingStudioStore } from './store';
import type { ModelingLedgerRow } from './types';

type ModelSubView = 'graph' | 'table' | 'entry' | 'sources';

function displayItemName(relPath: string): string {
  const base = relPath.split('/').pop() || relPath;
  return base.replace(/\.md$/i, '');
}

const KIND_META: Record<string, { label: string; color: string; soft: string; glow: string; short: string }> = {
  object: { label: '业务对象', short: '对象', color: '#07386f', soft: '#9fc8ff', glow: 'rgba(7,56,111,.52)' },
  operation: { label: '业务操作', short: '操作', color: '#07513a', soft: '#a8dfc2', glow: 'rgba(7,81,58,.52)' },
  rule: { label: '业务规则', short: '规则', color: '#5d3500', soft: '#f8ce5d', glow: 'rgba(93,53,0,.52)' },
  metric: { label: '衡量指标', short: '指标', color: '#35166f', soft: '#cdb5ff', glow: 'rgba(53,22,111,.52)' },
};
const KIND_ORDER = ['object', 'operation', 'rule', 'metric'];

function kindOfRow(row: ModelingLedgerRow): string {
  const k = row.id.split(':')[0];
  return KIND_META[k] ? k : 'object';
}

function WorkspaceFactsBar({ sessionId }: { sessionId: string }) {
  const state = useModelingStudioStore((s) => s.sessions[sessionId]);
  const openExpertModelsModal = useModelingStudioStore((s) => s.openExpertModelsModal);
  const wf = state?.workspace_facts;
  const overridesCount = Object.values(state?.expert_models || {}).filter((v) => (typeof v === 'string' ? Boolean(v.trim()) : Boolean(v?.model_name))).length;

  return (
    <div className="ms-facts-bar" data-testid="modeling-studio-workspace-facts">
      <div className="ms-facts-summary">
        <span className="ms-pill ms-pill--muted">{wf?.summary_text || '工作区已就绪'}</span>
        {wf?.verified && (
          <span className={`ms-pill ${wf.verify_ok && !wf.needs_reverify ? 'ms-pill--success' : 'ms-pill--warn'}`}>
            {wf.verify_ok && !wf.needs_reverify
              ? '已通过质检'
              : wf.needs_reverify
                ? '改动后待复验'
                : `待修 ${wf.error_count} 项`}
          </span>
        )}
      </div>
      <button
        type="button"
        className="ms-btn ms-btn--compact"
        data-testid="modeling-studio-expert-models-btn"
        onClick={() => void openExpertModelsModal(sessionId)}
      >
        <SlidersHorizontal size={12} />
        <span>{overridesCount > 0 ? `专家模型 (${overridesCount})` : '专家模型'}</span>
      </button>
    </div>
  );
}

interface GraphNode {
  id: string;
  name: string;
  kind: string;
  x: number;
  y: number;
  r: number;
  degree: number;
  row: ModelingLedgerRow;
}
interface GraphEdge {
  from: string;
  to: string;
  label: string;
}

function clipLabel(name: string, max = 14): string {
  const s = String(name || '').trim();
  return s.length > max ? `${s.slice(0, max - 1)}…` : s;
}

/** Deterministic force-directed layout (Fruchterman-Reingold style) settled synchronously. */
function buildGraphLayout(rows: ModelingLedgerRow[], relations: Array<{ from: string; to: string; label: string }>) {
  const norm = (v: string) => String(v || '').replace(/\s+/g, '').toLowerCase();
  const byExact = new Map<string, ModelingLedgerRow>();
  const byNorm = new Map<string, ModelingLedgerRow>();
  rows.forEach((r) => {
    byExact.set(r.name, r);
    if (!byNorm.has(norm(r.name))) byNorm.set(norm(r.name), r);
  });
  const resolveRow = (name: string) => byExact.get(name) || byNorm.get(norm(name));

  const edges: GraphEdge[] = [];
  const seen = new Set<string>();
  const degree: Record<string, number> = {};
  relations.forEach((rel) => {
    const ra = resolveRow(rel.from);
    const rb = resolveRow(rel.to);
    if (!ra || !rb || ra.id === rb.id) return;
    const key = `${ra.id}->${rb.id}`;
    if (seen.has(key)) return;
    seen.add(key);
    edges.push({ from: ra.id, to: rb.id, label: rel.label });
    degree[ra.id] = (degree[ra.id] || 0) + 1;
    degree[rb.id] = (degree[rb.id] || 0) + 1;
  });

  const nodes: GraphNode[] = rows.map((row, i) => {
    const kind = kindOfRow(row);
    const angle = (i * 2.399963) % (Math.PI * 2);
    const radius = 40 + 30 * Math.sqrt(i + 1);
    return {
      id: row.id,
      name: row.name,
      kind,
      x: Math.cos(angle) * radius,
      y: Math.sin(angle) * radius,
      r: kind === 'object' ? 24 + Math.min(12, (degree[row.id] || 0) * 1.8) : 15,
      degree: degree[row.id] || 0,
      row,
    };
  });
  const idx = new Map(nodes.map((n, i) => [n.id, i]));
  const edgeIdx = edges
    .map((e) => [idx.get(e.from)!, idx.get(e.to)!] as [number, number])
    .filter(([a, b]) => a !== undefined && b !== undefined);

  const N = nodes.length;
  if (N > 1) {
    const iterations = N > 150 ? 160 : 260;
    let temp = 24;
    for (let it = 0; it < iterations; it += 1) {
      const dx = new Float64Array(N);
      const dy = new Float64Array(N);
      for (let i = 0; i < N; i += 1) {
        for (let j = i + 1; j < N; j += 1) {
          let vx = nodes[i].x - nodes[j].x;
          let vy = nodes[i].y - nodes[j].y;
          let d2 = vx * vx + vy * vy;
          if (d2 < 0.01) {
            vx = (i % 7) - 3 + 0.1;
            vy = (j % 5) - 2 + 0.1;
            d2 = vx * vx + vy * vy;
          }
          const d = Math.sqrt(d2);
          const rep = (nodes[i].r + nodes[j].r + 26) ** 2 / d2 * 10;
          dx[i] += (vx / d) * rep;
          dy[i] += (vy / d) * rep;
          dx[j] -= (vx / d) * rep;
          dy[j] -= (vy / d) * rep;
        }
      }
      for (const [a, b] of edgeIdx) {
        const vx = nodes[b].x - nodes[a].x;
        const vy = nodes[b].y - nodes[a].y;
        const d = Math.max(1, Math.hypot(vx, vy));
        const ideal = 120;
        const f = (d - ideal) * 0.045;
        dx[a] += (vx / d) * f;
        dy[a] += (vy / d) * f;
        dx[b] -= (vx / d) * f;
        dy[b] -= (vy / d) * f;
      }
      for (let i = 0; i < N; i += 1) {
        // gentle pull toward the same-kind centroid so kinds cluster naturally
        dx[i] -= nodes[i].x * 0.012;
        dy[i] -= nodes[i].y * 0.012;
        const step = Math.hypot(dx[i], dy[i]);
        if (step > 0.001) {
          const move = Math.min(temp, step);
          nodes[i].x += (dx[i] / step) * move;
          nodes[i].y += (dy[i] / step) * move;
        }
      }
      temp *= 0.985;
    }
  }
  let minX = Infinity;
  let minY = Infinity;
  let maxX = -Infinity;
  let maxY = -Infinity;
  nodes.forEach((n) => {
    minX = Math.min(minX, n.x - n.r - 74);
    minY = Math.min(minY, n.y - n.r - 18);
    maxX = Math.max(maxX, n.x + n.r + 74);
    maxY = Math.max(maxY, n.y + n.r + 18);
  });
  const pad = 24;
  nodes.forEach((n) => {
    n.x = n.x - minX + pad;
    n.y = n.y - minY + pad;
  });
  return {
    nodes,
    edges,
    width: Math.max(320, maxX - minX + pad * 2),
    height: Math.max(240, maxY - minY + pad * 2),
  };
}

function nodeShapePath(n: GraphNode): string {
  // rule: hexagon; others drawn as rect/circle/pill via JSX
  const w = n.r * 2.6;
  const h = n.r * 1.9;
  const c = w * 0.28;
  return `M ${-w / 2 + c} ${-h / 2} L ${w / 2 - c} ${-h / 2} L ${w / 2} 0 L ${w / 2 - c} ${h / 2} L ${-w / 2 + c} ${h / 2} L ${-w / 2} 0 Z`;
}

function ModelGraphView({
  rows,
  relations,
  onOpen,
}: {
  rows: ModelingLedgerRow[];
  relations: Array<{ from: string; to: string; label: string }>;
  onOpen: (rowId: string) => void;
}) {
  const layout = useMemo(() => buildGraphLayout(rows, relations), [rows, relations]);
  const [hoverId, setHoverId] = useState<string | null>(null);
  const [selectedId, setSelectedId] = useState<string | null>(null);
  const [hiddenKinds, setHiddenKinds] = useState<Set<string>>(new Set());
  const [scale, setScale] = useState(1);
  const [offset, setOffset] = useState({ x: 0, y: 0 });
  const [graphQuery, setGraphQuery] = useState('');
  const [dragged, setDragged] = useState<Record<string, { x: number; y: number }>>({});
  const svgRef = useRef<SVGSVGElement | null>(null);
  const stageRef = useRef<HTMLDivElement | null>(null);
  const dragRef = useRef<{ id: number; sx: number; sy: number; ox: number; oy: number; moved: boolean } | null>(null);
  const nodeDragRef = useRef<{ id: string; sx: number; sy: number; ox: number; oy: number; moved: boolean } | null>(null);

  const nodes = useMemo(
    () => layout.nodes.map((n) => (dragged[n.id] ? { ...n, ...dragged[n.id] } : n)),
    [layout, dragged],
  );
  const nodeMap = useMemo(() => new Map(nodes.map((n) => [n.id, n])), [nodes]);
  const kinds = layout.nodes.reduce<Record<string, number>>((acc, n) => {
    acc[n.kind] = (acc[n.kind] || 0) + 1;
    return acc;
  }, {});

  const visibleEdges = useMemo(
    () => layout.edges.filter((e) => {
      const a = nodeMap.get(e.from);
      const b = nodeMap.get(e.to);
      return a && b && !hiddenKinds.has(a.kind) && !hiddenKinds.has(b.kind);
    }),
    [layout, hiddenKinds, nodeMap],
  );
  const visibleNodes = useMemo(() => nodes.filter((n) => !hiddenKinds.has(n.kind)), [nodes, hiddenKinds]);

  const focusId = hoverId || selectedId;
  const neighbors = useMemo(() => {
    if (!focusId) return null;
    const set = new Set<string>([focusId]);
    visibleEdges.forEach((e) => {
      if (e.from === focusId) set.add(e.to);
      if (e.to === focusId) set.add(e.from);
    });
    return set;
  }, [focusId, visibleEdges]);
  const matchedIds = useMemo(() => {
    const q = graphQuery.trim().toLowerCase();
    if (!q) return null;
    const set = new Set<string>();
    visibleNodes.forEach((n) => {
      if (n.name.toLowerCase().includes(q) || (n.row.col2 || '').toLowerCase().includes(q)) set.add(n.id);
    });
    return set;
  }, [graphQuery, visibleNodes]);

  useEffect(() => {
    const svg = svgRef.current;
    if (!svg) return undefined;
    const onWheel = (event: WheelEvent) => {
      event.preventDefault();
      const factor = event.deltaY < 0 ? 1.1 : 1 / 1.1;
      setScale((prev) => Math.max(0.35, Math.min(3, +(prev * factor).toFixed(3))));
    };
    svg.addEventListener('wheel', onWheel, { passive: false });
    return () => svg.removeEventListener('wheel', onWheel);
  }, []);

  const fitView = () => {
    const stage = stageRef.current;
    if (!stage) return;
    const rect = stage.getBoundingClientRect();
    if (!rect.width || !rect.height) return;
    const pad = 16;
    const fit = Math.min((rect.width - pad * 2) / layout.width, (rect.height - pad * 2) / layout.height);
    const nextScale = Math.max(0.35, Math.min(1.5, +fit.toFixed(3)));
    setScale(nextScale);
    setOffset({
      x: (rect.width - layout.width * nextScale) / 2,
      y: (rect.height - layout.height * nextScale) / 2,
    });
  };
  useEffect(() => {
    fitView();
    const stage = stageRef.current;
    if (!stage || typeof ResizeObserver === 'undefined') return undefined;
    const observer = new ResizeObserver(() => fitView());
    observer.observe(stage);
    return () => observer.disconnect();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [layout.width, layout.height]);

  if (layout.nodes.length === 0) {
    return (
      <div className="ms-card-meta" data-testid="modeling-studio-graph-empty">
        当前还没有可展示的业务对象、规则或指标。
      </div>
    );
  }

  const selectedNode = selectedId ? nodeMap.get(selectedId) : undefined;
  const selectedRelations = selectedId
    ? layout.edges
        .filter((e) => e.from === selectedId || e.to === selectedId)
        .map((e) => {
          const other = nodeMap.get(e.from === selectedId ? e.to : e.from);
          return other ? { name: other.name, label: e.label } : null;
        })
        .filter(Boolean) as Array<{ name: string; label: string }>
    : [];

  return (
    <div className="ms-graph-wrap" data-testid="modeling-studio-graph-view">
      <div className="ms-graph-toolbar">
        <div className="ms-graph-legend">
          {KIND_ORDER.filter((k) => kinds[k]).map((kind) => {
            const meta = KIND_META[kind];
            const off = hiddenKinds.has(kind);
            return (
              <button
                key={kind}
                type="button"
                className={`ms-graph-legend-btn ${off ? 'ms-graph-legend-btn--off' : ''}`}
                aria-pressed={!off}
                data-testid={`modeling-studio-graph-legend-${kind}`}
                onClick={() =>
                  setHiddenKinds((prev) => {
                    const next = new Set(prev);
                    if (next.has(kind)) next.delete(kind);
                    else next.add(kind);
                    return next;
                  })
                }
              >
                <span className="ms-graph-swatch" style={{ background: meta.soft, borderColor: meta.color }} />
                {meta.short}
                <small>{kinds[kind]}</small>
              </button>
            );
          })}
        </div>
        <div className="ms-graph-actions">
          <input
            type="text"
            className="ms-search-input ms-graph-search"
            placeholder="搜索节点…"
            value={graphQuery}
            data-testid="modeling-studio-graph-search"
            onChange={(e) => setGraphQuery(e.target.value)}
          />
          <button type="button" className="ms-btn ms-btn--sm" aria-label="缩小" onClick={() => setScale((v) => Math.max(0.35, +(v / 1.15).toFixed(3)))}>−</button>
          <button type="button" className="ms-btn ms-btn--sm" aria-label="放大" onClick={() => setScale((v) => Math.min(3, +(v * 1.15).toFixed(3)))}>+</button>
          <button type="button" className="ms-btn ms-btn--sm" onClick={fitView}>适应窗口</button>
        </div>
      </div>
      <div className="ms-graph-stage" ref={stageRef}>
        <svg
          ref={svgRef}
          className="ms-graph-svg"
          onPointerDown={(e) => {
            dragRef.current = { id: e.pointerId, sx: e.clientX, sy: e.clientY, ox: offset.x, oy: offset.y, moved: false };
          }}
          onPointerMove={(e) => {
            const nd = nodeDragRef.current;
            if (nd) {
              const dx = (e.clientX - nd.sx) / scale;
              const dy = (e.clientY - nd.sy) / scale;
              if (Math.abs(e.clientX - nd.sx) + Math.abs(e.clientY - nd.sy) > 3) nd.moved = true;
              if (nd.moved) setDragged((prev) => ({ ...prev, [nd.id]: { x: nd.ox + dx, y: nd.oy + dy } }));
              return;
            }
            const drag = dragRef.current;
            if (!drag) return;
            const dx = e.clientX - drag.sx;
            const dy = e.clientY - drag.sy;
            if (Math.abs(dx) + Math.abs(dy) > 3) {
              if (!drag.moved) {
                try {
                  e.currentTarget.setPointerCapture?.(e.pointerId);
                } catch {
                  // ignore
                }
              }
              drag.moved = true;
            }
            if (drag.moved) setOffset({ x: drag.ox + dx, y: drag.oy + dy });
          }}
          onPointerUp={() => {
            dragRef.current = null;
            nodeDragRef.current = null;
          }}
          onPointerCancel={() => {
            dragRef.current = null;
            nodeDragRef.current = null;
          }}
          onClick={(e) => {
            if (e.target === e.currentTarget) setSelectedId(null);
          }}
        >
          <g transform={`translate(${offset.x} ${offset.y}) scale(${scale})`}>
            {visibleEdges.map((edge, i) => {
              const a = nodeMap.get(edge.from);
              const b = nodeMap.get(edge.to);
              if (!a || !b) return null;
              const active = focusId !== null && (edge.from === focusId || edge.to === focusId);
              const meta = KIND_META[a.kind];
              return (
                <line
                  key={`${edge.from}-${edge.to}-${i}`}
                  x1={a.x}
                  y1={a.y}
                  x2={b.x}
                  y2={b.y}
                  stroke={active ? meta.color : '#94a0ae'}
                  strokeWidth={active ? 1.8 : 0.9}
                  strokeOpacity={focusId ? (active ? 0.85 : 0.1) : 0.42}
                />
              );
            })}
            {visibleNodes.map((node) => {
              const meta = KIND_META[node.kind];
              const isSelected = selectedId === node.id;
              const hasNeighbors = neighbors !== null && neighbors.size > 1;
              const dimmed =
                (hasNeighbors && !neighbors!.has(node.id)) ||
                (matchedIds !== null && !matchedIds.has(node.id));
              const showLabel = true;
              return (
                <g
                  key={node.id}
                  className={`ms-graph-node ${isSelected ? 'is-selected' : ''}`}
                  data-testid="modeling-studio-graph-node"
                  data-variant={node.id}
                  opacity={dimmed ? 0.16 : 1}
                  transform={`translate(${node.x} ${node.y})`}
                  onMouseEnter={() => setHoverId(node.id)}
                  onMouseLeave={() => setHoverId((cur) => (cur === node.id ? null : cur))}
                  onPointerDown={(e) => {
                    e.stopPropagation();
                    nodeDragRef.current = { id: node.id, sx: e.clientX, sy: e.clientY, ox: node.x, oy: node.y, moved: false };
                  }}
                  onPointerUp={(e) => {
                    const nd = nodeDragRef.current;
                    nodeDragRef.current = null;
                    e.stopPropagation();
                    if (nd && !nd.moved) setSelectedId(node.id);
                  }}
                  onDoubleClick={(e) => {
                    e.stopPropagation();
                    if (!nodeDragRef.current?.moved) onOpen(node.id);
                  }}
                >
                  <title>{node.name}</title>
                  {node.kind === 'object' && (
                    <circle r={node.r} fill={meta.soft} stroke={meta.color} strokeWidth={isSelected || focusId === node.id ? 2 : 1} />
                  )}
                  {node.kind === 'operation' && (
                    <rect x={-node.r * 1.25} y={-node.r * 0.8} width={node.r * 2.5} height={node.r * 1.6} rx={8} fill={meta.soft} stroke={meta.color} strokeWidth={isSelected ? 2 : 1} />
                  )}
                  {node.kind === 'rule' && (
                    <path d={nodeShapePath(node)} fill={meta.soft} stroke={meta.color} strokeWidth={isSelected ? 2 : 1} />
                  )}
                  {node.kind === 'metric' && (
                    <rect x={-node.r * 1.35} y={-node.r * 0.72} width={node.r * 2.7} height={node.r * 1.44} rx={node.r * 0.72} fill={meta.soft} stroke={meta.color} strokeWidth={isSelected ? 2 : 1} />
                  )}
                  {showLabel && (
                    <text
                      className="ms-graph-node-label"
                      y={node.r + (node.kind === 'object' ? 15 : 12)}
                      textAnchor="middle"
                      style={{ fontSize: `${12 / Math.max(scale, 0.35)}px` }}
                      opacity={dimmed ? 0.4 : 1}
                    >
                      <title>{node.name}</title>
                      {clipLabel(node.name, node.kind === 'object' ? 10 : 14)}
                    </text>
                  )}
                </g>
              );
            })}
          </g>
        </svg>
        {selectedNode ? (
          <aside className="ms-graph-summary" data-testid="modeling-studio-graph-tip">
            <button
              type="button"
              className="ms-graph-summary-close"
              aria-label="关闭摘要"
              onClick={() => setSelectedId(null)}
            >
              <X size={12} />
            </button>
            <span className="ms-graph-summary-kind" style={{ color: KIND_META[selectedNode.kind].color }}>
              {KIND_META[selectedNode.kind].label}
            </span>
            <strong title={selectedNode.name}>{selectedNode.name}</strong>
            {selectedNode.row.col2 && selectedNode.row.col2 !== '—' && (
              <p>{selectedNode.row.col2}</p>
            )}
            <small>{selectedRelations.length} 条关联关系</small>
            {selectedRelations.length > 0 && (
              <div className="ms-graph-summary-rels">
                {selectedRelations.slice(0, 8).map((rel, i) => (
                  <span key={i} className="ms-graph-tip-rel">
                    {rel.label} · {clipLabel(rel.name, 16)}
                  </span>
                ))}
              </div>
            )}
            <button
              type="button"
              className="ms-btn ms-btn--primary ms-btn--sm"
              data-testid="modeling-studio-graph-open-entry"
              onClick={() => onOpen(selectedNode.id)}
            >
              打开条目
            </button>
          </aside>
        ) : (
          <div className="ms-graph-hint">悬停高亮关联 · 单击节点看摘要 · 双击或「打开条目」进入详情 · 拖动节点可调整位置 · 滚轮缩放</div>
        )}
      </div>
    </div>
  );
}

function EntryMarkdown({ content, onOpenName }: { content: string; onOpenName: (name: string) => void }) {
  const prepared = useMemo(() => {
    // [[对象名]] 维基链接转成标准 Markdown 链接，点击跳转到对应条目
    return String(content || '')
      .replace(/\[\[([^\]|#]+)(?:\|[^\]]+)?\]\]/g, (_m, name: string) => `[${name.trim()}](entry://${encodeURIComponent(name.trim())})`)
      .replace(/^###\s+/gm, '#### ')
      .replace(/^##\s+/gm, '### ')
      .replace(/^#\s+/gm, '## ');
  }, [content]);
  return (
    <div className="ms-entry-markdown chat-markdown">
      <MarkdownRenderer
        content={prepared}
        className="chat-text chat-markdown"
        onLinkClick={(href) => {
          if (href.startsWith('entry://')) {
            const name = decodeURIComponent(href.slice('entry://'.length));
            onOpenName(name);
            return true;
          }
          return false;
        }}
      />
    </div>
  );
}

export function ModelViewTab({ sessionId }: { sessionId: string | null }) {
  const sid = sessionId || '';
  const state = useModelingStudioStore((s) => s.sessions[sid]);
  const openCitation = useModelingStudioStore((s) => s.openCitation);
  const previewCitationInline = useModelingStudioStore((s) => s.previewCitationInline);
  const inlineCitation = useModelingStudioStore((s) => s.inlineCitation);
  const inlineExcerpt = useModelingStudioStore((s) => s.inlineCitationExcerpt);
  const inlineLoading = useModelingStudioStore((s) => s.inlineCitationLoading);

  const [subView, setSubView] = useState<ModelSubView>('graph');
  const [selectedStageId, setSelectedStageId] = useState<string | null>(null);
  const [query, setQuery] = useState('');
  const [visibleLimit, setVisibleLimit] = useState(40);
  const [kindFilter, setKindFilter] = useState<string>('all');
  const [selectedRowId, setSelectedRowId] = useState<string | null>(null);
  const [entryContent, setEntryContent] = useState('');
  const [entryLoading, setEntryLoading] = useState(false);
  const [entryError, setEntryError] = useState('');

  const mv = state?.model_view;

  useEffect(() => {
    if (!mv?.ledger_rows.length) return;
    if (!inlineCitation) {
      void previewCitationInline(mv.ledger_rows[0].citation, sid);
    }
  }, [mv?.ledger_rows.length, inlineCitation, previewCitationInline, sid]);

  useEffect(() => {
    setVisibleLimit(40);
  }, [query, selectedStageId, kindFilter, mv?.ledger_rows.length]);

  const kindCounts = useMemo(() => {
    const counts: Record<string, number> = { all: 0 };
    (mv?.ledger_rows || []).forEach((row) => {
      const k = kindOfRow(row);
      counts[k] = (counts[k] || 0) + 1;
      counts.all += 1;
    });
    return counts;
  }, [mv]);

  const filteredRows = useMemo(() => {
    if (!mv) return [];
    let rows = mv.ledger_rows;
    if (kindFilter !== 'all') rows = rows.filter((r) => kindOfRow(r) === kindFilter);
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
  }, [mv, query, selectedStageId, kindFilter]);

  const visibleRows = useMemo(
    () => filteredRows.slice(0, visibleLimit),
    [filteredRows, visibleLimit],
  );

  const selectedRow = useMemo(
    () => (mv?.ledger_rows || []).find((r) => r.id === selectedRowId) || null,
    [mv, selectedRowId],
  );

  useEffect(() => {
    if (subView !== 'entry' || !selectedRow) return undefined;
    const kind = kindOfRow(selectedRow);
    const file = `ontology/${kind}/${selectedRow.name}.md`;
    let cancelled = false;
    setEntryLoading(true);
    setEntryError('');
    setEntryContent('');
    webRequest<{ ok?: boolean; content?: string; error?: string }>('modeling.studio.artifact.read', {
      session_id: sid,
      file,
    })
      .then((res) => {
        if (cancelled) return;
        if (res?.ok) setEntryContent(String(res.content || ''));
        else setEntryError(String(res?.error || '读取条目内容失败'));
      })
      .catch((err: unknown) => {
        if (!cancelled) setEntryError(err instanceof Error ? err.message : '读取条目内容失败');
      })
      .finally(() => {
        if (!cancelled) setEntryLoading(false);
      });
    return () => {
      cancelled = true;
    };
  }, [subView, selectedRow, sid]);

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

  const openEntry = (rowId: string) => {
    setSelectedRowId(rowId);
    setSubView('entry');
  };

  if (!mv) {
    const progress = state?.progress;
    return (
      <div className="ms-panel" data-testid="modeling-studio-tab-view-empty">
        <WorkspaceFactsBar sessionId={sid} />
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

  const entryRelations = selectedRow
    ? {
        outgoing: mv.relations.filter((r) => r.from === selectedRow.name),
        incoming: mv.relations.filter((r) => r.to === selectedRow.name),
      }
    : { outgoing: [], incoming: [] };

  const pickRowByName = (name: string): ModelingLedgerRow | undefined => {
    const exact = mv.ledger_rows.find((r) => r.name === name);
    if (exact) return exact;
    const norm = (v: string) => String(v || '').replace(/\s+/g, '').toLowerCase();
    return mv.ledger_rows.find((r) => norm(r.name) === norm(name));
  };

  const tabs: Array<{ id: ModelSubView; label: string }> = [
    { id: 'graph', label: '图' },
    { id: 'table', label: '表' },
    { id: 'entry', label: '条目' },
    { id: 'sources', label: '原始资料' },
  ];

  return (
    <div className="ms-panel" data-testid="modeling-studio-tab-view">
      <WorkspaceFactsBar sessionId={sid} />
      <div className="ms-subtab-bar">
        <div className="ms-subtabs" role="tablist">
          {tabs.map((tab) => (
            <button
              key={tab.id}
              type="button"
              role="tab"
              aria-selected={subView === tab.id}
              className={`ms-subtab ${subView === tab.id ? 'ms-subtab--active' : ''}`}
              data-testid={`modeling-studio-subtab-${tab.id}`}
              onClick={() => setSubView(tab.id)}
            >
              {tab.label}
            </button>
          ))}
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

      {subView === 'graph' && (
        <ModelGraphView rows={mv.ledger_rows} relations={mv.relations} onOpen={openEntry} />
      )}

      {subView === 'table' && (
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
            <div className="ms-kind-tabs" role="tablist">
              <button
                type="button"
                role="tab"
                aria-selected={kindFilter === 'all'}
                className={`ms-kind-tab ${kindFilter === 'all' ? 'ms-kind-tab--active' : ''}`}
                data-testid="modeling-studio-kind-all"
                onClick={() => setKindFilter('all')}
              >
                全部 <span className="ms-kind-tab-count">{kindCounts.all || 0}</span>
              </button>
              {KIND_ORDER.filter((k) => (kindCounts[k] || 0) > 0).map((kind) => (
                <button
                  key={kind}
                  type="button"
                  role="tab"
                  aria-selected={kindFilter === kind}
                  className={`ms-kind-tab ${kindFilter === kind ? 'ms-kind-tab--active' : ''}`}
                  data-testid={`modeling-studio-kind-${kind}`}
                  onClick={() => setKindFilter(kind)}
                >
                  <span className="ms-graph-dot" style={{ background: KIND_META[kind].color }} />
                  {KIND_META[kind].label}
                  <span className="ms-kind-tab-count">{kindCounts[kind] || 0}</span>
                </button>
              ))}
            </div>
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
                  {visibleRows.map((row, idx) => {
                    const isCited =
                      inlineCitation?.file === row.citation.file &&
                      inlineCitation?.line === row.citation.line;
                    return (
                      <tr
                        key={row.id}
                        className={`ms-row-enter ms-row-clickable ${isCited ? 'ms-table-row--active' : ''}`}
                        style={{ '--ms-row-index': String(Math.min(idx, 16)) } as CSSProperties}
                        data-testid="modeling-studio-ledger-row"
                        data-variant={row.id}
                        onClick={() => openEntry(row.id)}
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
                            onClick={(e) => {
                              e.stopPropagation();
                              void previewCitationInline(row.citation, sid);
                            }}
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
            {filteredRows.length > visibleLimit && (
              <div className="ms-ledger-more">
                <button
                  type="button"
                  className="ms-btn ms-btn--sm"
                  data-testid="modeling-studio-ledger-more"
                  onClick={() => setVisibleLimit((n) => n + 40)}
                >
                  显示更多（还有 {filteredRows.length - visibleLimit} 条）
                </button>
              </div>
            )}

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

      {subView === 'entry' && (
        <div className="ms-entry-view" data-testid="modeling-studio-entry-view">
          {!selectedRow ? (
            <>
              <div className="ms-card-meta" style={{ marginBottom: 8 }}>
                从「图」或「表」里选择一个条目查看详情，也可以直接在下面选择。
              </div>
              <div className="ms-entry-picker">
                {mv.ledger_rows.map((row) => (
                  <button
                    key={row.id}
                    type="button"
                    className="ms-entry-pick"
                    data-testid="modeling-studio-entry-pick"
                    data-variant={row.id}
                    onClick={() => setSelectedRowId(row.id)}
                  >
                    <span className="ms-graph-dot" style={{ background: KIND_META[kindOfRow(row)].color }} />
                    <span className="ms-entry-pick-name">{row.name}</span>
                    <span className="ms-card-meta">{KIND_META[kindOfRow(row)].label}</span>
                  </button>
                ))}
              </div>
            </>
          ) : (
            <>
              <div className="ms-entry-head">
                <div className="ms-entry-title">
                  <span className="ms-graph-dot" style={{ background: KIND_META[kindOfRow(selectedRow)].color }} />
                  <strong data-testid="modeling-studio-entry-name">{selectedRow.name}</strong>
                  <span
                    className={`ms-stage-pill ${
                      selectedRow.group_tone === 'purple' ? 'ms-stage-pill--purple' : 'ms-stage-pill--blue'
                    }`}
                  >
                    {KIND_META[kindOfRow(selectedRow)].label}
                  </span>
                </div>
                <div className="ms-entry-head-actions">
                  <button
                    type="button"
                    className="ms-btn ms-btn--sm"
                    data-testid="modeling-studio-entry-back"
                    onClick={() => setSubView('table')}
                  >
                    返回表视图
                  </button>
                  <button
                    type="button"
                    className="ms-btn ms-btn--sm"
                    onClick={() => setSubView('graph')}
                  >
                    返回图视图
                  </button>
                  <button
                    type="button"
                    className={`ms-cite-btn ${
                      inlineCitation?.file === selectedRow.citation.file &&
                      inlineCitation?.line === selectedRow.citation.line
                        ? 'ms-cite-btn--active'
                        : ''
                    }`}
                    onClick={() => void openCitation(selectedRow.citation, sid)}
                  >
                    <span className="ms-cite-tag">MD</span>
                    <span>{selectedRow.citation.label}</span>
                  </button>
                </div>
              </div>

              <div className="ms-entry-meta">
                <div className="ms-entry-meta-row">
                  <span className="ms-entry-meta-label">{mv.ledger_columns[2] || '数据来源 / 类别'}</span>
                  <span>{selectedRow.col1}</span>
                </div>
                <div className="ms-entry-meta-row">
                  <span className="ms-entry-meta-label">{mv.ledger_columns[3] || '核心说明'}</span>
                  <span>{selectedRow.col2}</span>
                </div>
                <div className="ms-entry-meta-row">
                  <span className="ms-entry-meta-label">{mv.ledger_columns[4] || '原文出处'}</span>
                  <span>{selectedRow.col3}</span>
                </div>
              </div>

              {(entryRelations.outgoing.length > 0 || entryRelations.incoming.length > 0) && (
                <div className="ms-entry-relations">
                  {entryRelations.outgoing.length > 0 && (
                    <div className="ms-entry-rel-group">
                      <span className="ms-entry-meta-label">关联到</span>
                      <div className="ms-field-chips">
                        {entryRelations.outgoing.map((rel, i) => {
                          const target = pickRowByName(rel.to);
                          return (
                            <button
                              key={`out-${rel.to}-${i}`}
                              type="button"
                              className="ms-field-chip ms-entry-rel-chip"
                              disabled={!target}
                              onClick={() => target && setSelectedRowId(target.id)}
                            >
                              {rel.label} · {rel.to}
                            </button>
                          );
                        })}
                      </div>
                    </div>
                  )}
                  {entryRelations.incoming.length > 0 && (
                    <div className="ms-entry-rel-group">
                      <span className="ms-entry-meta-label">被引用</span>
                      <div className="ms-field-chips">
                        {entryRelations.incoming.map((rel, i) => {
                          const source = pickRowByName(rel.from);
                          return (
                            <button
                              key={`in-${rel.from}-${i}`}
                              type="button"
                              className="ms-field-chip ms-entry-rel-chip"
                              disabled={!source}
                              onClick={() => source && setSelectedRowId(source.id)}
                            >
                              {rel.from} · {rel.label}
                            </button>
                          );
                        })}
                      </div>
                    </div>
                  )}
                </div>
              )}

              <div className="ms-entry-content" data-testid="modeling-studio-entry-content">
                {entryLoading ? (
                  <span className="ms-card-meta">正在读取条目内容…</span>
                ) : entryError ? (
                  <span className="ms-card-meta">{entryError}</span>
                ) : (
                  <EntryMarkdown content={entryContent} onOpenName={(name) => {
                    const target = pickRowByName(name);
                    if (target) setSelectedRowId(target.id);
                  }} />
                )}
              </div>
            </>
          )}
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
    </div>
  );
}

export function DiffReviewTab({ sessionId }: { sessionId: string | null }) {
  const sid = sessionId || '';
  const state = useModelingStudioStore((s) => s.sessions[sid]);
  const publishModel = useModelingStudioStore((s) => s.publishModel);
  const busyAction = useModelingStudioStore((s) => s.busyAction);

  const dr = state?.diff_review;
  const canPublish = Boolean(state?.evaluation?.ok) && !state?.evaluation?.needs_reverify;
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
        {state.published?.action === 'publish' ? (
          <span className="ms-pill ms-pill--success" data-testid="modeling-studio-published-badge">
            <CheckCircle2 size={12} />
            <span>
              已发布 {state.published.version}（{state.published.timestamp}）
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
              title={canPublish ? undefined : '尚未完成全量复验，点击将强制发布当前版本'}
              data-testid="modeling-studio-publish-version-btn"
              onClick={() => void publishModel(sid, 'publish', { force: !canPublish })}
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
  );
}

export function EvalViewTab({ sessionId }: { sessionId: string | null }) {
  const sid = sessionId || '';
  const state = useModelingStudioStore((s) => s.sessions[sid]);
  const openCitation = useModelingStudioStore((s) => s.openCitation);
  const askModelConsumer = useModelingStudioStore((s) => s.askModelConsumer);
  const runEvolutionFlywheel = useModelingStudioStore((s) => s.runEvolutionFlywheel);
  const publishModel = useModelingStudioStore((s) => s.publishModel);
  const busyAction = useModelingStudioStore((s) => s.busyAction);
  const askResult = useModelingStudioStore((s) => s.askResult);
  const askLoading = useModelingStudioStore((s) => s.askLoading);
  const askError = useModelingStudioStore((s) => s.askError);
  const [askInput, setAskInput] = useState('');
  const ev = state?.evaluation;
  const runSummary = state?.run_summary;
  const evalSuite = ev?.eval_suite;
  const flywheel = ev?.flywheel;

  const hasArtifacts = Boolean(
    state?.workspace_facts?.has_artifacts ||
      (state?.model_view?.ledger_rows?.length ?? 0) > 0 ||
      (state?.diff_review?.commits?.length ?? 0) > 0,
  );
  const canPublishClean = Boolean(ev?.ok) && !ev?.needs_reverify;

  if (!ev) {
    return (
      <div className="ms-panel" data-testid="modeling-studio-tab-eval-empty">
        <WorkspaceFactsBar sessionId={sid} />
        <div className="ms-ask-box" data-testid="modeling-studio-consumer-ask-box">
          <div className="ms-bp-sec-head" style={{ marginBottom: 6 }}>
            <span>试问模型（只读隔离）</span>
            {askResult?.elapsed_s !== undefined && (
              <span className="ms-card-meta">{askResult.elapsed_s.toFixed(1)} 秒</span>
            )}
          </div>
          <div className="ms-ask-row">
            <input
              type="text"
              className="ms-search-input"
              style={{ flex: 1 }}
              placeholder="输入业务问题验证当前模型…"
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
              <div style={{ fontSize: 12.5, lineHeight: 1.65, whiteSpace: 'pre-wrap' }}>{askResult.answer}</div>
            </div>
          )}
        </div>
        {hasArtifacts && state && state.published?.action !== 'publish' && (
          <div className="ms-diff-foot-actions" style={{ marginTop: 12 }}>
            <button
              type="button"
              className="ms-btn ms-btn--primary"
              disabled={busyAction === 'publish'}
              data-testid="modeling-studio-eval-publish-btn"
              onClick={() => void publishModel(sid, 'publish', { force: true })}
            >
              <span>{busyAction === 'publish' ? '正在发布…' : `强制发布 ${state.target_version}`}</span>
            </button>
          </div>
        )}
      </div>
    );
  }

  return (
    <div className="ms-panel" data-testid="modeling-studio-tab-eval">
      <WorkspaceFactsBar sessionId={sid} />
      {hasArtifacts && state && (
        <div className="ms-eval-publish-bar">
          {state.published?.action === 'publish' ? (
            <span className="ms-pill ms-pill--success" data-testid="modeling-studio-eval-published-badge">
              <CheckCircle2 size={12} />
              <span>已发布 {state.published.version}</span>
            </span>
          ) : (
            <button
              type="button"
              className="ms-btn ms-btn--primary"
              disabled={busyAction === 'publish'}
              title={canPublishClean ? undefined : '尚未完成全量复验，点击将强制发布当前版本'}
              data-testid="modeling-studio-eval-publish-btn"
              onClick={() => void publishModel(sid, 'publish', { force: !canPublishClean })}
            >
              <span>
                {busyAction === 'publish'
                  ? '正在发布…'
                  : canPublishClean
                    ? `发布 ${state.target_version}`
                    : `强制发布 ${state.target_version}`}
              </span>
            </button>
          )}
        </div>
      )}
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
          <span>试问模型（只读隔离）</span>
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
            <span>通过：{evalSuite.pass}/{evalSuite.graded ?? evalSuite.total}</span>
            <span>部分通过：{evalSuite.partial}</span>
            <span>未通过：{evalSuite.fail}</span>
            {(evalSuite.ungraded ?? 0) > 0 && <span>待补参考答案：{evalSuite.ungraded}</span>}
            <span>总耗时：{evalSuite.total_elapsed_s.toFixed(1)} 秒</span>
          </div>
          {evalSuite.warning && (
            <div className="ms-banner ms-banner--warn" style={{ marginBottom: 8 }}>
              {evalSuite.warning}
            </div>
          )}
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
                            : c.verdict === 'partial' || c.verdict === 'ungraded'
                              ? 'ms-pill--warn'
                              : 'ms-pill--danger'
                        }`}
                      >
                        {c.verdict === 'pass'
                          ? '通过'
                          : c.verdict === 'partial'
                            ? '部分通过'
                            : c.verdict === 'ungraded'
                              ? '待评'
                              : '未通过'}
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


export function ExpertModelsModal({ sessionId }: { sessionId?: string | null }) {
  const open = useModelingStudioStore((s) => s.expertModelsModalOpen);
  const payload = useModelingStudioStore((s) => s.expertModels);
  const loading = useModelingStudioStore((s) => s.expertModelsLoading);
  const saving = useModelingStudioStore((s) => s.expertModelsSaving);
  const error = useModelingStudioStore((s) => s.expertModelsError);
  const saveExpertModels = useModelingStudioStore((s) => s.saveExpertModels);
  const closeModal = useModelingStudioStore((s) => s.closeExpertModelsModal);

  const [draft, setDraft] = useState<Record<string, string>>({});
  const [customExpertId, setCustomExpertId] = useState('');
  const [savedNotice, setSavedNotice] = useState(false);

  useEffect(() => {
    if (!open || !payload) return;
    const next: Record<string, string> = {};
    for (const slot of payload.experts) {
      next[slot.id] = slot.model || '';
    }
    setDraft(next);
    setSavedNotice(false);
  }, [open, payload]);

  if (!open) return null;

  const baseSlots = payload?.experts || [];
  const extraIds = Object.keys(draft).filter((id) => !baseSlots.some((s) => s.id === id));
  const rows = [
    ...baseSlots,
    ...extraIds.map((id) => ({ id, label: id, model: draft[id] || '', is_default: false })),
  ];
  const modelOptions = payload?.available_models || [];

  const handleAddCustom = () => {
    const clean = customExpertId.trim().replace(/[^A-Za-z0-9_.-]/g, '_');
    if (!clean) return;
    if (!(clean in draft)) {
      setDraft((prev) => ({ ...prev, [clean]: '' }));
    }
    setCustomExpertId('');
  };

  const handleReset = () => {
    const cleared: Record<string, string> = {};
    for (const row of rows) cleared[row.id] = '';
    setDraft(cleared);
    setSavedNotice(false);
  };

  const handleSave = async () => {
    const res = await saveExpertModels(sessionId || null, draft);
    if (res?.ok) {
      setSavedNotice(true);
    }
  };

  return (
    <div
      className="ms-modal-backdrop"
      data-testid="modeling-studio-expert-models-modal"
      onClick={(e) => {
        if (e.target === e.currentTarget) closeModal();
      }}
    >
      <div className="ms-modal ms-modal--narrow">
        <div className="ms-modal-head">
          <div className="ms-card-title">
            <SlidersHorizontal size={15} />
            <span>专家模型配置</span>
          </div>
          <button
            type="button"
            className="ms-chip-remove"
            aria-label="关闭专家模型配置"
            data-testid="modeling-studio-expert-models-close"
            onClick={closeModal}
          >
            <X size={15} />
          </button>
        </div>

        <div className="ms-modal-body ms-models-body">
          {loading && !payload && <div className="ms-card-meta">正在读取模型列表…</div>}
          {error && <div className="ms-text-danger" style={{ fontSize: 12, marginBottom: 8 }}>{error}</div>}

          <div className="ms-models-list">
            {rows.map((slot) => (
              <div key={slot.id} className="ms-models-row" data-testid="modeling-studio-expert-model-row" data-variant={slot.id}>
                <div className="ms-models-name">
                  <span>{slot.label}</span>
                  <span className="ms-card-meta">{slot.id}</span>
                </div>
                <select
                  className="ms-models-select"
                  value={draft[slot.id] ?? ''}
                  data-testid={`modeling-studio-expert-model-select-${slot.id}`}
                  onChange={(e) => {
                    setDraft((prev) => ({ ...prev, [slot.id]: e.target.value }));
                    setSavedNotice(false);
                  }}
                >
                  <option value="">跟随全局默认</option>
                  {modelOptions.map((opt) => (
                    <option key={opt.id} value={opt.id}>
                      {opt.name}
                      {opt.provider ? ` (${opt.provider})` : ''}
                    </option>
                  ))}
                  {draft[slot.id] && !modelOptions.some((o) => o.id === draft[slot.id]) && (
                    <option value={draft[slot.id]}>{draft[slot.id]}</option>
                  )}
                </select>
              </div>
            ))}
          </div>

          <div className="ms-models-add-row">
            <input
              type="text"
              className="ms-search-input"
              style={{ flex: 1 }}
              placeholder="新增自定义专家 ID（如 solver_expert）"
              value={customExpertId}
              data-testid="modeling-studio-expert-model-custom-input"
              onChange={(e) => setCustomExpertId(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') handleAddCustom();
              }}
            />
            <button
              type="button"
              className="ms-btn"
              disabled={!customExpertId.trim()}
              data-testid="modeling-studio-expert-model-custom-add"
              onClick={handleAddCustom}
            >
              <Plus size={12} />
              <span>添加</span>
            </button>
          </div>
        </div>

        <div className="ms-modal-foot">
          <button
            type="button"
            className="ms-btn"
            disabled={saving}
            data-testid="modeling-studio-expert-models-reset"
            onClick={handleReset}
          >
            全部跟随默认
          </button>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
            {savedNotice && <span className="ms-pill ms-pill--success">已保存</span>}
            <button
              type="button"
              className="ms-btn ms-btn--primary"
              disabled={saving}
              data-testid="modeling-studio-expert-models-save"
              onClick={() => void handleSave()}
            >
              {saving ? '保存中…' : '保存'}
            </button>
          </div>
        </div>
      </div>
    </div>
  );
}
