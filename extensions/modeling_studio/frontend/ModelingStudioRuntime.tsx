import { useEffect } from 'react';
import { BarChart3, FileDiff, Network } from 'lucide-react';

import type {
  ApplicationPluginPanelItem,
  ApplicationPluginTaskRuntimeProps,
} from '../../../channels/web/frontend/src/applicationPlugins/types';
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
  MODELING_TAB_DIFF,
  MODELING_TAB_EVAL,
  MODELING_TAB_VIEW,
  MODELING_TEAM_GROUP_ID,
  useModelingStudioStore,
} from './store';
import {
  DiffReviewTab,
  EvalViewTab,
  ModelViewTab,
  SourceCitationModal,
} from './RightPanelViews';

export function isSessionBoundToModelingTeam(sessionId: string | null | undefined): boolean {
  if (!sessionId) return false;
  const sessionRuntime = useSessionStore.getState().runtimes[sessionId];
  if (sessionRuntime?.mode === 'team') {
    if (sessionRuntime.agentGroupBinding?.trim() === MODELING_TEAM_GROUP_ID) return true;
    if (sessionRuntime.agentGroupBindingPending?.trim() === MODELING_TEAM_GROUP_ID) return true;
    const intent = sessionRuntime.agentGroupSelectionIntent;
    if (intent?.kind === 'select' && intent.id?.trim() === MODELING_TEAM_GROUP_ID) return true;
  }
  const teamRuntime = useTeamSelectorStore.getState().runtimes[sessionId];
  if (teamRuntime) {
    const activeTeam = teamRuntime.teams.find((t) => t.team_id === teamRuntime.selectedTeamId);
    if (activeTeam?.agent_group_name?.trim() === MODELING_TEAM_GROUP_ID) return true;
  }
  return false;
}

const STAGE_BADGE_SUBTITLE: Record<string, string> = {
  idle: '等待上传资料',
  stage0_pending: '资料待整理',
  stage1_map_reduce: '专家会诊中',
  stage1_awaiting_blueprint: '草稿 · 方案待确认',
  stage2_generate: '模型生成中',
  stage3_verify: '自动检查完成',
  stage3_heal: '问题自动修复中',
  stage5_optimize: '经验签批 / 优化中',
  published: '已正式发布',
};

export function ModelingStudioRuntime({ sessionId }: ApplicationPluginTaskRuntimeProps) {
  const sid = sessionId || 'new';
  const sessionState = useModelingStudioStore((s) => s.sessions[sid]);
  const loadSessionState = useModelingStudioStore((s) => s.loadSessionState);
  const openCitation = useModelingStudioStore((s) => s.openCitation);

  const isModelingTeam = useSessionStore((s) => {
    const rt = s.runtimes[sid];
    if (rt?.mode !== 'team') return false;
    if (rt.agentGroupBinding?.trim() === MODELING_TEAM_GROUP_ID) return true;
    if (rt.agentGroupBindingPending?.trim() === MODELING_TEAM_GROUP_ID) return true;
    const intent = rt.agentGroupSelectionIntent;
    return intent?.kind === 'select' && intent.id?.trim() === MODELING_TEAM_GROUP_ID;
  });
  const selectedTeamGroup = useTeamSelectorStore((s) => {
    const rt = s.runtimes[sid];
    const team = rt?.teams.find((t) => t.team_id === rt.selectedTeamId);
    return team?.agent_group_name?.trim() || null;
  });
  const modelingTeamEnabled = isModelingTeam || selectedTeamGroup === MODELING_TEAM_GROUP_ID;

  const messageCount = useChatStore((s) => s.runtimes[sid]?.messages?.length ?? 0);
  const isProcessing = useChatStore((s) => Boolean(s.runtimes[sid]?.isProcessing));

  // Sync persisted backend workspace state whenever switched to modeling_team or turn settles
  useEffect(() => {
    if (!modelingTeamEnabled || !sid || sid === 'new') return;
    void loadSessionState(sid);
  }, [modelingTeamEnabled, sid, messageCount, isProcessing, loadSessionState]);

  // 2-second live polling while the team or concurrent tools are running so progress bars & right panel grow live
  const progressRunning = Boolean(sessionState?.progress?.running);
  useEffect(() => {
    if (!modelingTeamEnabled || !sid || sid === 'new') return;
    if (!isProcessing && !progressRunning) return;
    const timer = window.setInterval(() => {
      void loadSessionState(sid);
    }, 2000);
    return () => window.clearInterval(timer);
  }, [modelingTeamEnabled, sid, isProcessing, progressRunning, loadSessionState]);

  // Register modeling-source:// URI citation locator
  useEffect(() => {
    return registerPluginReferenceHandler('modeling-source', (uri, meta) => {
      const file = (typeof meta?.file === 'string' && meta.file) || uri.replace(/^modeling-source:\/\//, '');
      const line = typeof meta?.line === 'number' ? meta.line : 1;
      const label = (typeof meta?.label === 'string' && meta.label) || file.split('/').pop() || '原文出处';
      void openCitation({ file, line, label }, sid);
    });
  }, [openCitation, sid]);

  // Register right-panel domain tabs strictly when session is bound to modeling_team AND has real workspace state
  useEffect(() => {
    const panel = useApplicationTaskPanelStore.getState();

    const isTabVisible = (targetSid: string | null) => {
      if (!targetSid || !isSessionBoundToModelingTeam(targetSid)) return false;
      const st = useModelingStudioStore.getState().sessions[targetSid];
      return Boolean(st?.active && (st.model_view || st.blueprint || st.analysis));
    };

    const hasDiff = (targetSid: string | null) => {
      if (!targetSid || !isSessionBoundToModelingTeam(targetSid)) return false;
      const st = useModelingStudioStore.getState().sessions[targetSid];
      return Boolean(st?.active && st.diff_review && st.diff_review.commits.length > 0);
    };

    const hasEval = (targetSid: string | null) => {
      if (!targetSid || !isSessionBoundToModelingTeam(targetSid)) return false;
      const st = useModelingStudioStore.getState().sessions[targetSid];
      return Boolean(st?.active && st.evaluation);
    };

    const activeCommit = sessionState?.diff_review?.commits.find(
      (c) => c.id === sessionState.diff_review?.active_commit_id,
    );

    panel.registerTab({
      key: MODELING_TAB_VIEW,
      pluginId: MODELING_PLUGIN_ID,
      label: '模型视图',
      icon: <Network size={14} />,
      order: 60,
      visible: isTabVisible,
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
      visible: hasDiff,
      render: ({ sessionId: tabSid }) => <DiffReviewTab sessionId={tabSid} />,
    });

    panel.registerTab({
      key: MODELING_TAB_EVAL,
      pluginId: MODELING_PLUGIN_ID,
      label: '效果验证',
      icon: <BarChart3 size={14} />,
      order: 62,
      visible: hasEval,
      render: ({ sessionId: tabSid }) => <EvalViewTab sessionId={tabSid} />,
    });

    return () => {
      const p = useApplicationTaskPanelStore.getState();
      p.unregisterTab(MODELING_TAB_VIEW);
      p.unregisterTab(MODELING_TAB_DIFF);
      p.unregisterTab(MODELING_TAB_EVAL);
    };
  }, [sessionState?.stage, sessionState?.diff_review, modelingTeamEnabled]);

  // Populate native WorkSwarm "产物" and "参考信息" sections strictly from real session files/artifacts
  useEffect(() => {
    const panel = useApplicationTaskPanelStore.getState();
    if (!modelingTeamEnabled || !sessionState?.active) {
      panel.setSessionArtifacts(sid, MODELING_PLUGIN_ID, []);
      panel.setSessionReferences(sid, MODELING_PLUGIN_ID, []);
      return;
    }

    const artifacts: ApplicationPluginPanelItem[] = [];
    const subtitle =
      sessionState.stage === 'published'
        ? `已发布 · ${sessionState.published?.version || sessionState.target_version}`
        : sessionState.model_view?.stats_pills?.length
          ? sessionState.model_view.stats_pills.slice(0, 3).join(' · ')
          : STAGE_BADGE_SUBTITLE[sessionState.stage] || '建模进行中';

    artifacts.push({
      id: `artifact-model-${sid}`,
      title: `${sessionState.model_name} ${sessionState.target_version}`,
      subtitle,
      badge: '模',
      badgeTone: sessionState.stage === 'published' ? 'success' : 'accent',
      meta: '↗',
      onClick: () =>
        openApplicationTaskPanelTab(
          sessionState.evaluation
            ? MODELING_TAB_EVAL
            : sessionState.diff_review?.commits.length
              ? MODELING_TAB_DIFF
              : MODELING_TAB_VIEW,
        ),
    });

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
  }, [sid, sessionState, modelingTeamEnabled, openCitation]);

  return <SourceCitationModal sessionId={sid} />;
}
