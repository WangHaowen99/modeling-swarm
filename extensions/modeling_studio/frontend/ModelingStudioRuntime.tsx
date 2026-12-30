import { useEffect, useRef, useState } from 'react';
import { BarChart3, FileDiff, Network } from 'lucide-react';

import type {
  ApplicationPluginPanelItem,
  ApplicationPluginTaskRuntimeProps,
} from '../../../channels/web/frontend/src/applicationPlugins/types';
import { webRequest } from '../../../channels/web/frontend/src/services/webClient';
import { useChatStore } from '../../../channels/web/frontend/src/stores/chatStore';
import { useSessionStore } from '../../../channels/web/frontend/src/stores/sessionStore';
import { useTeamSelectorStore } from '../../../channels/web/frontend/src/stores/teamSelectorStore';
import {
  openApplicationTaskPanelTab,
  registerPluginReferenceHandler,
  useApplicationTaskPanelStore,
} from '../../../channels/web/frontend/src/applicationPlugins/taskPanelRegistry';
import {
  MODELING_PLUGIN_ID,
  MODELING_STUDIO_TAGS,
  MODELING_TAB_DIFF,
  MODELING_TAB_EVAL,
  MODELING_TAB_VIEW,
  MODELING_TEAM_GROUP_ID,
  useModelingStudioStore,
} from './store';
import {
  DiffReviewTab,
  EvalViewTab,
  ExpertModelsModal,
  ModelViewTab,
  SourceCitationModal,
} from './RightPanelViews';

// Cache whether a custom AgentGroup carries the `modeling-studio` tag (fetched lazily once per group ID).
const modelingGroupTagCache = new Map<string, boolean>([[MODELING_TEAM_GROUP_ID, true]]);
const modelingGroupTagInflight = new Set<string>();

function extractBoundGroupId(sessionId: string | null | undefined): string | null {
  if (!sessionId) return null;
  const sessionRuntime = useSessionStore.getState().runtimes[sessionId];
  if (sessionRuntime?.mode === 'team') {
    const direct =
      sessionRuntime.agentGroupBinding?.trim() || sessionRuntime.agentGroupBindingPending?.trim();
    if (direct) return direct;
    const intent = sessionRuntime.agentGroupSelectionIntent;
    if (intent?.kind === 'select' && intent.id?.trim()) return intent.id.trim();
  }
  const teamRuntime = useTeamSelectorStore.getState().runtimes[sessionId];
  if (teamRuntime) {
    const activeTeam = teamRuntime.teams.find((t) => t.team_id === teamRuntime.selectedTeamId);
    const name = activeTeam?.agent_group_name?.trim();
    if (name) return name;
  }
  return null;
}

function hasModelingTag(rawTags: unknown): boolean {
  if (!Array.isArray(rawTags)) return false;
  const wanted = new Set(MODELING_STUDIO_TAGS.map((t) => t.toLowerCase()));
  for (const tag of rawTags) {
    if (typeof tag === 'string' && wanted.has(tag.trim().toLowerCase())) return true;
    if (tag && typeof tag === 'object') {
      for (const val of Object.values(tag as Record<string, unknown>)) {
        if (typeof val === 'string' && wanted.has(val.trim().toLowerCase())) return true;
      }
    }
  }
  return false;
}

/** True whenever a session has an active modeling workspace OR uses a modeling-tagged AgentGroup. */
export function isModelingSessionActive(sessionId: string | null | undefined): boolean {
  if (!sessionId || sessionId === 'new') return false;
  const st = useModelingStudioStore.getState().sessions[sessionId];
  if (st?.active) return true;
  const groupId = extractBoundGroupId(sessionId);
  if (!groupId) return false;
  if (groupId === MODELING_TEAM_GROUP_ID) return true;
  return modelingGroupTagCache.get(groupId) === true;
}

/** Backwards-compatible alias for callers importing the previous helper name. */
export const isSessionBoundToModelingTeam = isModelingSessionActive;

export function ModelingStudioRuntime({ sessionId }: ApplicationPluginTaskRuntimeProps) {
  const sid = sessionId || 'new';
  const sessionState = useModelingStudioStore((s) => s.sessions[sid]);
  const loadSessionState = useModelingStudioStore((s) => s.loadSessionState);
  const openCitation = useModelingStudioStore((s) => s.openCitation);
  const [tagProbeTick, setTagProbeTick] = useState(0);

  const boundGroupFromSession = useSessionStore((s) => {
    const rt = s.runtimes[sid];
    if (rt?.mode !== 'team') return null;
    const direct = rt.agentGroupBinding?.trim() || rt.agentGroupBindingPending?.trim();
    if (direct) return direct;
    const intent = rt.agentGroupSelectionIntent;
    return intent?.kind === 'select' && intent.id?.trim() ? intent.id.trim() : null;
  });
  const boundGroupFromTeam = useTeamSelectorStore((s) => {
    const rt = s.runtimes[sid];
    const team = rt?.teams.find((t) => t.team_id === rt.selectedTeamId);
    return team?.agent_group_name?.trim() || null;
  });
  const boundGroupId = boundGroupFromSession || boundGroupFromTeam;

  // Probe tags for any user-created / cloned custom AgentGroup once so tagged groups auto-enable Studio UI.
  useEffect(() => {
    if (!boundGroupId || modelingGroupTagCache.has(boundGroupId) || modelingGroupTagInflight.has(boundGroupId)) {
      return;
    }
    modelingGroupTagInflight.add(boundGroupId);
    void webRequest<{ tags?: unknown; card?: { tags?: unknown } }>('agent_groups.show', { id: boundGroupId })
      .then((payload) => {
        const matched = hasModelingTag(payload?.tags) || hasModelingTag(payload?.card?.tags);
        modelingGroupTagCache.set(boundGroupId, matched);
        if (matched) setTagProbeTick((n) => n + 1);
      })
      .catch(() => {
        modelingGroupTagCache.set(boundGroupId, false);
      })
      .finally(() => {
        modelingGroupTagInflight.delete(boundGroupId);
      });
  }, [boundGroupId]);

  const groupMatched = Boolean(boundGroupId && modelingGroupTagCache.get(boundGroupId) === true);
  const studioEnabled = Boolean(sessionState?.active || groupMatched);

  const messageCount = useChatStore((s) => s.runtimes[sid]?.messages?.length ?? 0);
  const isProcessing = useChatStore((s) => Boolean(s.runtimes[sid]?.isProcessing));

  // Sync persisted workspace state on session switch or turn settle.
  // Also checks untagged/custom groups once per turn settle so calling any modeling MCP tool auto-activates Studio UI.
  useEffect(() => {
    if (!sid || sid === 'new') return;
    if (!studioEnabled && messageCount === 0) return;
    void loadSessionState(sid);
  }, [studioEnabled, sid, messageCount, isProcessing, tagProbeTick, loadSessionState]);

  // Live polling while a turn or concurrent tool job is running.
  const progressRunning = Boolean(sessionState?.progress?.running);
  const progressUpdatedAt = sessionState?.progress?.updated_at ?? 0;
  const pollRef = useRef<{ updatedAt: number; stalePolls: number }>({ updatedAt: 0, stalePolls: 0 });
  const [progressStale, setProgressStale] = useState(false);
  useEffect(() => {
    pollRef.current = { updatedAt: progressUpdatedAt, stalePolls: 0 };
    setProgressStale(false);
  }, [sid, progressUpdatedAt, isProcessing]);
  useEffect(() => {
    if (!studioEnabled || !sid || sid === 'new') return;
    if (!isProcessing && (!progressRunning || progressStale)) return;
    const timer = window.setInterval(() => {
      if (!isProcessing && progressRunning) {
        const current = useModelingStudioStore.getState().sessions[sid]?.progress?.updated_at ?? 0;
        if (current !== pollRef.current.updatedAt) {
          pollRef.current = { updatedAt: current, stalePolls: 0 };
        } else {
          pollRef.current.stalePolls += 1;
          if (pollRef.current.stalePolls >= 3) {
            setProgressStale(true);
            return;
          }
        }
      }
      void loadSessionState(sid);
    }, 1500);
    return () => window.clearInterval(timer);
  }, [studioEnabled, sid, isProcessing, progressRunning, progressStale, loadSessionState]);

  // Register modeling-source:// URI citation locator
  useEffect(() => {
    return registerPluginReferenceHandler('modeling-source', (uri, meta) => {
      const file = (typeof meta?.file === 'string' && meta.file) || uri.replace(/^modeling-source:\/\//, '');
      const line = typeof meta?.line === 'number' ? meta.line : 1;
      const label = (typeof meta?.label === 'string' && meta.label) || file.split('/').pop() || '原文出处';
      void openCitation({ file, line, label }, sid);
    });
  }, [openCitation, sid]);

  // Register all 3 Modeling Studio right-panel tabs whenever session is modeling-active (no stage gating!).
  useEffect(() => {
    const panel = useApplicationTaskPanelStore.getState();

    const isVisible = (targetSid: string | null) => isModelingSessionActive(targetSid);

    const activeCommit = sessionState?.diff_review?.commits.find(
      (c) => c.id === sessionState.diff_review?.active_commit_id,
    );

    panel.registerTab({
      key: MODELING_TAB_VIEW,
      pluginId: MODELING_PLUGIN_ID,
      label: '模型视图',
      icon: <Network size={14} />,
      order: 60,
      visible: isVisible,
      render: ({ sessionId: tabSid }) => <ModelViewTab sessionId={tabSid} />,
    });

    panel.registerTab({
      key: MODELING_TAB_DIFF,
      pluginId: MODELING_PLUGIN_ID,
      label: '改动审查',
      icon: <FileDiff size={14} />,
      badge: activeCommit ? `+${activeCommit.added} -${activeCommit.deleted}` : undefined,
      badgeTone: 'default',
      order: 61,
      visible: isVisible,
      render: ({ sessionId: tabSid }) => <DiffReviewTab sessionId={tabSid} />,
    });

    panel.registerTab({
      key: MODELING_TAB_EVAL,
      pluginId: MODELING_PLUGIN_ID,
      label: '效果验证',
      icon: <BarChart3 size={14} />,
      order: 62,
      visible: isVisible,
      render: ({ sessionId: tabSid }) => <EvalViewTab sessionId={tabSid} />,
    });

    return () => {
      const p = useApplicationTaskPanelStore.getState();
      p.unregisterTab(MODELING_TAB_VIEW);
      p.unregisterTab(MODELING_TAB_DIFF);
      p.unregisterTab(MODELING_TAB_EVAL);
    };
  }, [sessionState?.active, sessionState?.diff_review, studioEnabled, tagProbeTick]);

  // Populate native WorkSwarm "产物" and "参考信息" sections strictly from workspace facts & real files
  useEffect(() => {
    const panel = useApplicationTaskPanelStore.getState();
    if (!studioEnabled || !sessionState?.active) {
      panel.setSessionArtifacts(sid, MODELING_PLUGIN_ID, []);
      panel.setSessionReferences(sid, MODELING_PLUGIN_ID, []);
      return;
    }

    const wf = sessionState.workspace_facts;
    const isPublished = Boolean(wf?.published || sessionState.published?.action === 'publish');
    const subtitle = isPublished
      ? `已发布 · ${sessionState.published?.version || wf?.published_version || sessionState.target_version}`
      : wf?.summary_text ||
        (sessionState.model_view?.stats_pills?.length
          ? sessionState.model_view.stats_pills.slice(0, 3).join(' · ')
          : '工作区已就绪');

    const artifacts: ApplicationPluginPanelItem[] = [
      {
        id: `artifact-model-${sid}`,
        title: `${sessionState.model_name} ${sessionState.target_version}`,
        subtitle,
        badge: '模',
        badgeTone: isPublished ? 'success' : 'accent',
        meta: '↗',
        onClick: () =>
          openApplicationTaskPanelTab(
            sessionState.evaluation
              ? MODELING_TAB_EVAL
              : sessionState.diff_review?.commits.length
                ? MODELING_TAB_DIFF
                : MODELING_TAB_VIEW,
          ),
      },
    ];

    const references: ApplicationPluginPanelItem[] = [];
    for (const [idx, file] of (sessionState.uploaded_files || []).entries()) {
      const sizeText =
        file.size_bytes >= 1024 * 1024
          ? `${(file.size_bytes / (1024 * 1024)).toFixed(2)} MB`
          : `${Math.max(file.size_bytes / 1024, 0.1).toFixed(1)} KB`;
      const ext = file.name.includes('.') ? file.name.split('.').pop()?.toUpperCase() || 'DOC' : 'DOC';
      references.push({
        id: `ref-upload-${idx}-${file.name}`,
        title: file.name,
        subtitle: `本次上传 · ${sizeText}`,
        badge: ext.slice(0, 4),
        badgeTone: 'accent',
        meta: '↗',
        onClick: () =>
          void openCitation(
            {
              label: `${file.name} · 第 1 行`,
              file: file.path,
              line: 1,
              fmt: ext,
            },
            sid,
          ),
      });
    }

    if (sessionState.blueprint?.citation?.file) {
      const cite = sessionState.blueprint.citation;
      references.push({
        id: `ref-cite-bp-${cite.line}`,
        title: cite.label,
        subtitle: cite.file.split('/').pop() || cite.file,
        badge: 'MD',
        badgeTone: 'default',
        meta: '↗',
        onClick: () => void openCitation(cite, sid),
      });
    }

    panel.setSessionArtifacts(sid, MODELING_PLUGIN_ID, artifacts);
    panel.setSessionReferences(sid, MODELING_PLUGIN_ID, references);

    return () => {
      const p = useApplicationTaskPanelStore.getState();
      p.setSessionArtifacts(sid, MODELING_PLUGIN_ID, []);
      p.setSessionReferences(sid, MODELING_PLUGIN_ID, []);
    };
  }, [sid, sessionState, studioEnabled, openCitation]);

  return (
    <>
      <SourceCitationModal sessionId={sid} />
      <ExpertModelsModal sessionId={sid} />
    </>
  );
}
