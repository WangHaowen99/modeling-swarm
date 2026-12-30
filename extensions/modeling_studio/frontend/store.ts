import { useSyncExternalStore } from 'react';

import { webRequest } from '../../../channels/web/frontend/src/services/webClient';
import { useApplicationTaskStore } from '../../../channels/web/frontend/src/applicationPlugins/taskProgressStore';
import { submitHostPromptFromPlugin } from '../../../channels/web/frontend/src/applicationPlugins/taskPanelRegistry';
import type {
  ModelingCitation,
  ModelingConsumerAskResult,
  ModelingExpertModelsPayload,
  ModelingSessionState,
  ModelingSourceExcerpt,
} from './types';

export const MODELING_PLUGIN_ID = 'modeling-studio';
export const MODELING_TEAM_GROUP_ID = 'modeling_team';
export const MODELING_STUDIO_TAGS = ['modeling-studio', '建模工作室'] as const;
export const MODELING_TAB_VIEW = 'plugin:modeling-view' as const;
export const MODELING_TAB_DIFF = 'plugin:modeling-diff' as const;
export const MODELING_TAB_EVAL = 'plugin:modeling-eval' as const;

let taskSequence = 1;

// Per-session signature caches so repeated 2s polls with identical payloads
// never replace the session object (which would re-render every card and panel).
const stateSignatureBySession = new Map<string, string>();
const taskSignatureBySession = new Map<string, string>();

function signatureOf(value: unknown): string {
  try {
    return JSON.stringify(value);
  } catch {
    return String(Date.now());
  }
}

function summarizeWorkspaceFacts(state: ModelingSessionState): string {
  const wf = state.workspace_facts;
  if (state.published?.action === 'publish' && state.published.version) {
    return `已发布 ${state.published.version}`;
  }
  if (wf?.summary_text) {
    return wf.summary_text;
  }
  return '工作区已就绪';
}

function syncTaskProgress(sessionId: string, state: ModelingSessionState): void {
  if (!sessionId || sessionId === 'new' || !state.active) return;
  const hostStatus =
    state.published?.action === 'publish' || state.task_status === 'completed'
      ? 'completed'
      : state.task_status === 'awaiting_input'
        ? 'awaiting_input'
        : state.progress?.running || state.task_status === 'in_progress'
          ? 'running'
          : 'queued';

  const title = `${state.model_name} ${state.target_version}`;
  const detail = state.published?.summary || summarizeWorkspaceFacts(state);
  const steps = (state.steps || []).map((s) => ({ id: s.id, content: s.content, status: s.status }));
  const taskSig = signatureOf({ title, hostStatus, detail, steps });
  if (taskSignatureBySession.get(sessionId) === taskSig) return;
  taskSignatureBySession.set(sessionId, taskSig);
  useApplicationTaskStore.getState().upsert(sessionId, {
    id: `modeling-session-${sessionId}`,
    pluginId: MODELING_PLUGIN_ID,
    title,
    status: hostStatus,
    sequence: ++taskSequence,
    detail,
    createdAt: Date.now(),
    steps,
  });
}

function applySessionState(
  sessionId: string,
  state: ModelingSessionState,
  set: (partial: Partial<ModelingStudioStoreState> | ((prev: ModelingStudioStoreState) => Partial<ModelingStudioStoreState>)) => void,
): ModelingSessionState {
  const sig = signatureOf(state);
  if (stateSignatureBySession.get(sessionId) !== sig) {
    stateSignatureBySession.set(sessionId, sig);
    set((prev) => ({ sessions: { ...prev.sessions, [sessionId]: state } }));
  }
  syncTaskProgress(sessionId, state);
  return state;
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
  expertModels: ModelingExpertModelsPayload | null;
  expertModelsLoading: boolean;
  expertModelsSaving: boolean;
  expertModelsError: string | null;
  expertModelsModalOpen: boolean;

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
  publishModel: (
    sessionId: string,
    action?: 'publish' | 'discard',
    options?: { version?: string; force?: boolean },
  ) => Promise<ModelingSessionState | null>;
  loadExpertModels: (sessionId?: string | null) => Promise<ModelingExpertModelsPayload | null>;
  saveExpertModels: (
    sessionId: string | null,
    mapping: Record<string, string>,
  ) => Promise<ModelingExpertModelsPayload | null>;
  openExpertModelsModal: (sessionId?: string | null) => Promise<void>;
  closeExpertModelsModal: () => void;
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
  expertModels: null,
  expertModelsLoading: false,
  expertModelsSaving: false,
  expertModelsError: null,
  expertModelsModalOpen: false,

  loadSessionState: async (sessionId) => {
    if (!sessionId || sessionId === 'new') return null;
    try {
      const res = await webRequest<{ state: ModelingSessionState }>('modeling.studio.state.get', {
        session_id: sessionId,
      });
      if (res?.state) {
        return applySessionState(sessionId, res.state, set);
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
        applySessionState(sessionId, res.state, set);
      }
      const prompt = [
        '我已确认《建模方案确认卡》：',
        `- 业务对象范围：${choices.boundary_text.trim() || '按方案默认范围执行'}`,
        `- 结构组织方式：${choices.segmentation_label || choices.segmentation_mode}`,
        '',
        '请按以上确认结果调用 `modeling_confirm_blueprint` 锁定术语表，并按当前任务需要推进构建与验证。',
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
        '请围绕当前模型质量检查结果，说明值得继续优化的薄弱环节或需补充的一线业务经验；若涉及脱敏经验沉淀，请调用 `modeling_submit_experience` 生成经验签批卡交由我审批。';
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
        set({ busyAction: null });
        return applySessionState(sessionId, res.state, set);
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

  publishModel: async (sessionId, action = 'publish', options) => {
    set({ busyAction: 'publish', error: null });
    try {
      const res = await webRequest<{ state: ModelingSessionState }>('modeling.studio.publish', {
        session_id: sessionId,
        action,
        ...(options?.version ? { version: options.version } : {}),
        ...(options?.force ? { force: true } : {}),
      });
      if (res?.state) {
        set({ busyAction: null });
        return applySessionState(sessionId, res.state, set);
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
        set({ busyAction: null });
        return applySessionState(sessionId, res.state, set);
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

  loadExpertModels: async (sessionId) => {
    set({ expertModelsLoading: true, expertModelsError: null });
    try {
      const res = await webRequest<ModelingExpertModelsPayload>('modeling.studio.models.get', {
        ...(sessionId && sessionId !== 'new' ? { session_id: sessionId } : {}),
      });
      set({ expertModels: res, expertModelsLoading: false });
      return res;
    } catch (err) {
      set({
        expertModelsLoading: false,
        expertModelsError: err instanceof Error ? err.message : '读取专家模型配置失败',
      });
      return null;
    }
  },

  saveExpertModels: async (sessionId, mapping) => {
    set({ expertModelsSaving: true, expertModelsError: null });
    try {
      const res = await webRequest<ModelingExpertModelsPayload>('modeling.studio.models.set', {
        ...(sessionId && sessionId !== 'new' ? { session_id: sessionId } : {}),
        expert_models: mapping,
      });
      set({ expertModels: res, expertModelsSaving: false });
      return res;
    } catch (err) {
      set({
        expertModelsSaving: false,
        expertModelsError: err instanceof Error ? err.message : '保存专家模型配置失败',
      });
      return null;
    }
  },

  openExpertModelsModal: async (sessionId) => {
    set({ expertModelsModalOpen: true, expertModelsError: null });
    try {
      const res = await webRequest<ModelingExpertModelsPayload>('modeling.studio.models.get', {
        ...(sessionId && sessionId !== 'new' ? { session_id: sessionId } : {}),
      });
      set({ expertModels: res, expertModelsLoading: false });
    } catch (err) {
      set({
        expertModelsLoading: false,
        expertModelsError: err instanceof Error ? err.message : '读取专家模型配置失败',
      });
    }
  },

  closeExpertModelsModal: () =>
    set({
      expertModelsModalOpen: false,
      expertModelsError: null,
    }),
}));
