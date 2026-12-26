import { useSyncExternalStore } from 'react';

import { webRequest } from '../../../channels/web/frontend/src/services/webClient';
import { useApplicationTaskStore } from '../../../channels/web/frontend/src/applicationPlugins/taskProgressStore';
import { submitHostPromptFromPlugin } from '../../../channels/web/frontend/src/applicationPlugins/taskPanelRegistry';
import type {
  ModelingCitation,
  ModelingConsumerAskResult,
  ModelingSessionState,
  ModelingSourceExcerpt,
  ModelingStageId,
} from './types';

export const MODELING_PLUGIN_ID = 'modeling-studio';
export const MODELING_TEAM_GROUP_ID = 'modeling_team';
export const MODELING_TAB_VIEW = 'plugin:modeling-view' as const;
export const MODELING_TAB_DIFF = 'plugin:modeling-diff' as const;
export const MODELING_TAB_EVAL = 'plugin:modeling-eval' as const;

let taskSequence = 1;

const STAGE_DETAIL: Record<ModelingStageId, string> = {
  idle: '已进入建模专家团，上传业务资料即可开始建模',
  stage0_pending: '等待整理上传资料',
  stage1_map_reduce: '专家团正在通读资料并讨论建模方案',
  stage1_awaiting_blueprint: '方案已整理就绪，等待你确认',
  stage2_generate: '方案已确认，正在并发批量生成模型',
  stage3_verify: '自动质量检查已完成',
  stage3_heal: '正在针对问题条目进行自动修复',
  stage5_optimize: '等待确认经验补充或局部微调',
  published: '模型版本已正式发布',
};

function syncTaskProgress(sessionId: string, state: ModelingSessionState): void {
  if (!sessionId || sessionId === 'new' || !state.active) return;
  const hostStatus =
    state.task_status === 'completed'
      ? 'completed'
      : state.task_status === 'awaiting_input'
        ? 'awaiting_input'
        : state.task_status === 'in_progress'
          ? 'running'
          : 'queued';

  useApplicationTaskStore.getState().upsert(sessionId, {
    id: `modeling-session-${sessionId}`,
    pluginId: MODELING_PLUGIN_ID,
    title: `${state.model_name} ${state.target_version}`,
    status: hostStatus,
    sequence: ++taskSequence,
    detail: state.published?.summary || STAGE_DETAIL[state.stage] || '',
    createdAt: Date.now(),
    steps: state.steps.map((s) => ({ id: s.id, content: s.content, status: s.status })),
  });
}

interface ModelingStudioStoreState {
  sessions: Record<string, ModelingSessionState>;
  busyAction: string | null;
  error: string | null;
  activeCitation: ModelingCitation | null;
  citationExcerpt: ModelingSourceExcerpt | null;
  citationLoading: boolean;
  citationError: string | null;
  inlineCitation: ModelingCitation | null;
  inlineCitationExcerpt: ModelingSourceExcerpt | null;
  inlineCitationLoading: boolean;
  askResult: ModelingConsumerAskResult | null;
  askLoading: boolean;
  askError: string | null;

  loadSessionState: (sessionId: string) => Promise<ModelingSessionState | null>;
  submitBlueprintConfirmation: (
    sessionId: string,
    choices: { boundary_text: string; segmentation_mode: string; segmentation_label?: string },
  ) => Promise<void>;
  requestOptimizationPrompt: (sessionId: string) => Promise<void>;
  commitExperiences: (
    sessionId: string,
    decisions: Record<string, 'approve' | 'reject'>,
    approver: string,
    revisions?: Record<string, string>,
  ) => Promise<ModelingSessionState | null>;
  publishModel: (sessionId: string, action?: 'publish' | 'discard') => Promise<ModelingSessionState | null>;
  askModelConsumer: (sessionId: string, question: string) => Promise<ModelingConsumerAskResult | null>;
  runEvolutionFlywheel: (sessionId: string) => Promise<ModelingSessionState | null>;

  openCitation: (citation: ModelingCitation, sessionId?: string | null) => Promise<void>;
  previewCitationInline: (citation: ModelingCitation, sessionId?: string | null) => Promise<void>;
  closeCitation: () => void;
}

type StoreSetter = (
  partial:
    | Partial<ModelingStudioStoreState>
    | ((prev: ModelingStudioStoreState) => Partial<ModelingStudioStoreState>),
) => void;

function createSimpleStore(
  initializer: (set: StoreSetter, get: () => ModelingStudioStoreState) => ModelingStudioStoreState,
) {
  let state: ModelingStudioStoreState;
  const listeners = new Set<() => void>();
  const get = () => state;
  const set: StoreSetter = (partial) => {
    const nextPatch = typeof partial === 'function' ? partial(state) : partial;
    state = { ...state, ...nextPatch };
    listeners.forEach((listener) => listener());
  };
  state = initializer(set, get);

  function useStore<T>(selector: (s: ModelingStudioStoreState) => T): T {
    return useSyncExternalStore(
      (listener) => {
        listeners.add(listener);
        return () => listeners.delete(listener);
      },
      () => selector(state),
      () => selector(state),
    );
  }
  useStore.getState = get;
  return useStore;
}

export const useModelingStudioStore = createSimpleStore((set) => ({
  sessions: {},
  busyAction: null,
  error: null,
  activeCitation: null,
  citationExcerpt: null,
  citationLoading: false,
  citationError: null,
  inlineCitation: null,
  inlineCitationExcerpt: null,
  inlineCitationLoading: false,
  askResult: null,
  askLoading: false,
  askError: null,

  loadSessionState: async (sessionId) => {
    if (!sessionId || sessionId === 'new') return null;
    try {
      const res = await webRequest<{ state: ModelingSessionState }>('modeling.studio.state.get', {
        session_id: sessionId,
      });
      if (res?.state) {
        set((prev) => ({
          sessions: { ...prev.sessions, [sessionId]: res.state },
        }));
        syncTaskProgress(sessionId, res.state);
        return res.state;
      }
      return null;
    } catch {
      return null;
    }
  },

  submitBlueprintConfirmation: async (sessionId, choices) => {
    set({ busyAction: 'confirm', error: null });
    try {
      const res = await webRequest<{ state: ModelingSessionState }>('modeling.studio.blueprint.draft', {
        session_id: sessionId,
        choices: {
          boundary_text: choices.boundary_text,
          segmentation_mode: choices.segmentation_mode,
        },
      });
      if (res?.state) {
        set((prev) => ({
          sessions: { ...prev.sessions, [sessionId]: res.state },
        }));
      }
      const prompt = [
        '我已确认《建模方案确认卡》：',
        `- 业务对象范围：${choices.boundary_text.trim() || '按方案默认范围执行'}`,
        `- 结构组织方式：${choices.segmentation_label || choices.segmentation_mode}`,
        '',
        '请立即调用 `modeling_confirm_blueprint` 锁定命名表，接着使用 `modeling_batch_generate_artifacts` 并发批量生成模型文件，完成后调用 `modeling_run_verify` 执行独立质量检查。',
      ].join('\n');
      await submitHostPromptFromPlugin(prompt, { sessionId });
    } catch (err) {
      set({ error: err instanceof Error ? err.message : '提交确认消息失败' });
    } finally {
      set({ busyAction: null });
    }
  },

  requestOptimizationPrompt: async (sessionId) => {
    set({ busyAction: 'optimize', error: null });
    try {
      const prompt =
        '请围绕当前模型验收结果，说明值得继续优化的薄弱环节或需补充的一线业务经验；若涉及脱敏经验沉淀，请调用 `modeling_submit_experience` 生成经验签批卡交由我审批。';
      await submitHostPromptFromPlugin(prompt, { sessionId });
    } catch (err) {
      set({ error: err instanceof Error ? err.message : '发送优化请求失败' });
    } finally {
      set({ busyAction: null });
    }
  },

  commitExperiences: async (sessionId, decisions, approver, revisions) => {
    set({ busyAction: 'commit_experience', error: null });
    try {
      const res = await webRequest<{ state: ModelingSessionState }>('modeling.studio.experience.commit', {
        session_id: sessionId,
        decisions,
        approver,
        revisions: revisions || {},
      });
      if (res?.state) {
        set((prev) => ({
          sessions: { ...prev.sessions, [sessionId]: res.state },
          busyAction: null,
        }));
        syncTaskProgress(sessionId, res.state);
        return res.state;
      }
      set({ busyAction: null });
      return null;
    } catch (err) {
      set({
        busyAction: null,
        error: err instanceof Error ? err.message : '签批生效失败',
      });
      return null;
    }
  },

  publishModel: async (sessionId, action = 'publish') => {
    set({ busyAction: 'publish', error: null });
    try {
      const res = await webRequest<{ state: ModelingSessionState }>('modeling.studio.publish', {
        session_id: sessionId,
        action,
      });
      if (res?.state) {
        set((prev) => ({
          sessions: { ...prev.sessions, [sessionId]: res.state },
          busyAction: null,
        }));
        syncTaskProgress(sessionId, res.state);
        return res.state;
      }
      set({ busyAction: null });
      return null;
    } catch (err) {
      set({
        busyAction: null,
        error: err instanceof Error ? err.message : '发布操作失败',
      });
      return null;
    }
  },

  askModelConsumer: async (sessionId, question) => {
    const q = question.trim();
    if (!q || !sessionId || sessionId === 'new') return null;
    set({ askLoading: true, askError: null, askResult: null });
    try {
      const res = await webRequest<ModelingConsumerAskResult>(
        'modeling.studio.eval.ask',
        {
          session_id: sessionId,
          question: q,
        },
        { timeoutMs: 120_000 },
      );
      set({ askResult: res, askLoading: false });
      return res;
    } catch (err) {
      set({
        askLoading: false,
        askError: err instanceof Error ? err.message : '试问模型失败',
      });
      return null;
    }
  },

  runEvolutionFlywheel: async (sessionId) => {
    if (!sessionId || sessionId === 'new') return null;
    set({ busyAction: 'flywheel', error: null });
    try {
      const res = await webRequest<{ state: ModelingSessionState }>(
        'modeling.studio.flywheel.run',
        {
          session_id: sessionId,
        },
        { timeoutMs: 600_000 },
      );
      if (res?.state) {
        set((prev) => ({
          sessions: { ...prev.sessions, [sessionId]: res.state },
          busyAction: null,
        }));
        syncTaskProgress(sessionId, res.state);
        return res.state;
      }
      set({ busyAction: null });
      return null;
    } catch (err) {
      set({
        busyAction: null,
        error: err instanceof Error ? err.message : '自动优化执行失败',
      });
      return null;
    }
  },

  openCitation: async (citation, sessionId) => {
    set({
      activeCitation: citation,
      citationExcerpt: null,
      citationLoading: true,
      citationError: null,
    });
    try {
      const res = await webRequest<ModelingSourceExcerpt>('modeling.studio.source.read', {
        file: citation.file,
        line: citation.line,
        context: 14,
        ...(sessionId ? { session_id: sessionId } : {}),
      });
      set({ citationExcerpt: res, citationLoading: false });
    } catch (err) {
      set({
        citationLoading: false,
        citationError: err instanceof Error ? err.message : '读取原文出处失败',
      });
    }
  },

  previewCitationInline: async (citation, sessionId) => {
    set({ inlineCitation: citation, inlineCitationLoading: true });
    try {
      const res = await webRequest<ModelingSourceExcerpt>('modeling.studio.source.read', {
        file: citation.file,
        line: citation.line,
        context: 5,
        ...(sessionId ? { session_id: sessionId } : {}),
      });
      set({ inlineCitationExcerpt: res, inlineCitationLoading: false });
    } catch {
      set({ inlineCitationExcerpt: null, inlineCitationLoading: false });
    }
  },

  closeCitation: () =>
    set({
      activeCitation: null,
      citationExcerpt: null,
      citationLoading: false,
      citationError: null,
    }),
}));
