import React, {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import {
  apiClient,
  isApiError,
  isJobConflictTakeover,
} from "../api/client";
import { ProjectSseClient, type SseConnectionMode } from "../api/sse";
import type {
  AttentionItem,
  EventRecord,
  L1State,
  L2State,
  L3State,
  LayerName,
  ProjectOverview,
  ProjectSummary,
  SseStreamDeltaPayload,
} from "../api/types";

const STORAGE_SELECTED_PROJECT = "gamecraft_v2_selected_project_id";
const PROJECT_SYNC_INTERVAL_MS = 5000;

export interface BannerMessage {
  id: string;
  kind: "error" | "warning" | "info" | "success";
  title: string;
  message: string;
  action?: string;
}

export interface ToastMessage {
  id: string;
  kind: "ok" | "warn" | "err" | "info";
  message: string;
}

export interface WorkspaceContextValue {
  projects: ProjectSummary[];
  projectsLoaded: boolean;
  selectedProjectId: string;
  overview: ProjectOverview | null;
  l1State: L1State | null;
  l2State: L2State | null;
  l3State: L3State | null;
  events: EventRecord[];
  streamDeltas: Record<string, SseStreamDeltaPayload>;
  sseMode: SseConnectionMode;

  activeLayer: LayerName;
  setActiveLayer: (layer: LayerName) => void;

  banners: BannerMessage[];
  pushBanner: (b: Omit<BannerMessage, "id">) => void;
  dismissBanner: (id: string) => void;
  toasts: ToastMessage[];
  pushToast: (message: string, kind?: ToastMessage["kind"]) => void;
  dismissToast: (id: string) => void;
  reportError: (err: unknown, fallbackTitle?: string) => void;

  selectProject: (projectId: string) => void;
  refreshProjects: () => Promise<ProjectSummary[]>;
  refreshOverview: (projectId?: string) => Promise<void>;
  refreshL1: (projectId?: string) => Promise<void>;
  refreshL2: (projectId?: string) => Promise<void>;
  refreshL3: (projectId?: string) => Promise<void>;
  setL1State: React.Dispatch<React.SetStateAction<L1State | null>>;
  setL2State: React.Dispatch<React.SetStateAction<L2State | null>>;
  setL3State: React.Dispatch<React.SetStateAction<L3State | null>>;

  modelCenterOpen: boolean;
  setModelCenterOpen: (open: boolean) => void;
  engineCenterOpen: boolean;
  setEngineCenterOpen: (open: boolean) => void;
  projectsDrawerOpen: boolean;
  setProjectsDrawerOpen: (open: boolean) => void;
  createProjectOpen: boolean;
  setCreateProjectOpen: (open: boolean) => void;

  dismissedAttentionIds: Set<string>;
  dismissAttentionItem: (itemId: string) => void;
  reopenAllAttentionItems: () => void;
  activeAttentionItem: AttentionItem | null;
  isBusy: boolean;
  runAction: <T>(fn: () => Promise<T>, label?: string) => Promise<T | null>;

  enabledModelCount: number;
  setEnabledModelCount: React.Dispatch<React.SetStateAction<number>>;
  engineCount: number;
  setEngineCount: React.Dispatch<React.SetStateAction<number>>;
  activeEngineLabel: string;
  setActiveEngineLabel: React.Dispatch<React.SetStateAction<string>>;
  refreshGlobalCounts: () => Promise<void>;
}

const WorkspaceContext = createContext<WorkspaceContextValue | null>(null);

function sortProjectsByUpdatedDesc(items: ProjectSummary[]): ProjectSummary[] {
  return [...items].sort((a, b) => {
    const ta = Date.parse(a.updated_at || "") || 0;
    const tb = Date.parse(b.updated_at || "") || 0;
    return tb - ta;
  });
}

function getUrlProjectId(): string {
  try {
    const sp = new URLSearchParams(window.location.search);
    return (sp.get("project") || "").trim();
  } catch {
    return "";
  }
}

function writeUrlProjectId(projectId: string): void {
  try {
    const url = new URL(window.location.href);
    if (projectId) {
      url.searchParams.set("project", projectId);
    } else {
      url.searchParams.delete("project");
    }
    window.history.replaceState({}, "", url.pathname + url.search + url.hash);
  } catch {
    // ignore history errors
  }
}

export function WorkspaceProvider({ children }: { children: React.ReactNode }) {
  const [projects, setProjects] = useState<ProjectSummary[]>([]);
  const [projectsLoaded, setProjectsLoaded] = useState(false);
  const [selectedProjectId, setSelectedProjectId] = useState("");
  const [overview, setOverview] = useState<ProjectOverview | null>(null);
  const [l1State, setL1State] = useState<L1State | null>(null);
  const [l2State, setL2State] = useState<L2State | null>(null);
  const [l3State, setL3State] = useState<L3State | null>(null);
  const [events, setEvents] = useState<EventRecord[]>([]);
  const [streamDeltas, setStreamDeltas] = useState<
    Record<string, SseStreamDeltaPayload>
  >({});
  const [sseMode, setSseMode] = useState<SseConnectionMode>("idle");

  const [activeLayer, setActiveLayerRaw] = useState<LayerName>("l1");
  const [banners, setBanners] = useState<BannerMessage[]>([]);
  const [toasts, setToasts] = useState<ToastMessage[]>([]);
  const toastTimersRef = useRef<number[]>([]);
  const [modelCenterOpen, setModelCenterOpenRaw] = useState(false);
  const [engineCenterOpen, setEngineCenterOpenRaw] = useState(false);
  const [projectsDrawerOpen, setProjectsDrawerOpen] = useState(false);
  const [createProjectOpen, setCreateProjectOpen] = useState(false);
  const [enabledModelCount, setEnabledModelCount] = useState(0);
  const [engineCount, setEngineCount] = useState(0);
  const [activeEngineLabel, setActiveEngineLabel] = useState("Web");
  const [dismissedAttentionIds, setDismissedAttentionIds] = useState<Set<string>>(
    () => new Set()
  );
  const [busyCount, setBusyCount] = useState(0);

  const setActiveLayer = useCallback((layer: LayerName) => {
    setModelCenterOpenRaw(false);
    setEngineCenterOpenRaw(false);
    setProjectsDrawerOpen(false);
    setActiveLayerRaw(layer);
  }, []);

  const setModelCenterOpen = useCallback((open: boolean) => {
    setModelCenterOpenRaw(open);
    if (open) {
      setEngineCenterOpenRaw(false);
      setProjectsDrawerOpen(false);
    }
  }, []);

  const setEngineCenterOpen = useCallback((open: boolean) => {
    setEngineCenterOpenRaw(open);
    if (open) {
      setModelCenterOpenRaw(false);
      setProjectsDrawerOpen(false);
    }
  }, []);

  const refreshGlobalCounts = useCallback(async () => {
    const [poolRes, engRes] = await Promise.allSettled([
      apiClient.getModelPool(),
      apiClient.listEngines(),
    ]);
    if (poolRes.status === "fulfilled") {
      const enabled = poolRes.value.entries.filter((m) => m.enabled).length;
      setEnabledModelCount(enabled);
    }
    if (engRes.status === "fulfilled") {
      setEngineCount(engRes.value.engines.length);
      if (engRes.value.engines.length > 0) {
        const selected = selectedIdRef.current;
        if (!selected) {
          const first = engRes.value.engines[0].manifest;
          setActiveEngineLabel(
            first.plugin_id.includes("godot") ? "Godot" : first.plugin_id.includes("html5") || first.plugin_id.includes("web") ? "Web" : first.display_name.slice(0, 6)
          );
        }
      }
    }
  }, []);

  const l1RevRef = useRef<number>(-1);
  const l2RevRef = useRef<number>(-1);
  const l3RevRef = useRef<number>(-1);
  const l3StatusRef = useRef<L3State["status"] | null>(null);
  const selectedIdRef = useRef<string>("");
  const activeLayerRef = useRef<LayerName>("l1");

  useEffect(() => {
    selectedIdRef.current = selectedProjectId;
  }, [selectedProjectId]);

  useEffect(() => {
    activeLayerRef.current = activeLayer;
  }, [activeLayer]);

  useEffect(() => {
    l1RevRef.current = l1State ? l1State.revision : -1;
  }, [l1State]);

  useEffect(() => {
    l2RevRef.current = l2State ? l2State.revision : -1;
  }, [l2State]);

  useEffect(() => {
    l3RevRef.current = l3State ? l3State.revision : -1;
    l3StatusRef.current = l3State?.status ?? null;
  }, [l3State]);

  const dismissToast = useCallback((id: string) => {
    setToasts((prev) => prev.filter((item) => item.id !== id));
  }, []);

  const pushToast = useCallback(
    (message: string, kind: ToastMessage["kind"] = "ok") => {
      const id = `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      setToasts((prev) => [...prev.slice(-4), { id, kind, message }]);
      const timer = window.setTimeout(() => {
        setToasts((prev) => prev.filter((item) => item.id !== id));
      }, kind === "err" ? 6500 : 4200);
      toastTimersRef.current.push(timer);
    },
    []
  );

  const pushBanner = useCallback(
    (b: Omit<BannerMessage, "id">) => {
      const id = `${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
      setBanners((prev) => [{ ...b, id }, ...prev].slice(0, 6));
      const kind: ToastMessage["kind"] =
        b.kind === "error" ? "err" : b.kind === "warning" ? "warn" : b.kind === "success" ? "ok" : "info";
      const suffix = b.action ? `（${b.action}）` : "";
      pushToast(`${b.title}：${b.message}${suffix}`, kind);
    },
    [pushToast]
  );

  const dismissBanner = useCallback((id: string) => {
    setBanners((prev) => prev.filter((item) => item.id !== id));
  }, []);

  useEffect(() => {
    return () => {
      for (const timer of toastTimersRef.current) {
        window.clearTimeout(timer);
      }
      toastTimersRef.current = [];
    };
  }, []);

  const reportError = useCallback(
    (err: unknown, fallbackTitle = "操作未完成") => {
      if (isJobConflictTakeover(err)) {
        pushBanner({
          kind: "info",
          title: "已接管正在进行的后台作业",
          message: err.envelope.meaning || `后台作业 ${err.active_job_id} 正在执行中，界面将继续实时同步进度。`,
          action: "请等待实时进度更新，无需重复触发。",
        });
        return;
      }
      if (isApiError(err)) {
        pushBanner({
          kind: "error",
          title: `${err.envelope.title}（${err.envelope.code}）`,
          message: err.envelope.meaning,
          action: err.envelope.action,
        });
        return;
      }
      pushBanner({
        kind: "error",
        title: fallbackTitle,
        message: err instanceof Error ? err.message : String(err),
      });
    },
    [pushBanner]
  );

  const clearProjectData = useCallback(() => {
    setOverview(null);
    setL1State(null);
    setL2State(null);
    setL3State(null);
    setEvents([]);
    setStreamDeltas({});
    setDismissedAttentionIds(new Set());
    l1RevRef.current = -1;
    l2RevRef.current = -1;
    l3RevRef.current = -1;
    l3StatusRef.current = null;
  }, []);

  const refreshProjects = useCallback(async (): Promise<ProjectSummary[]> => {
    try {
      const res = await apiClient.listProjects();
      const sorted = sortProjectsByUpdatedDesc(res.items);
      setProjects(sorted);
      setProjectsLoaded(true);
      return sorted;
    } catch (err) {
      setProjectsLoaded(true);
      reportError(err, "加载项目列表失败");
      return [];
    }
  }, [reportError]);

  const refreshOverview = useCallback(
    async (pid?: string) => {
      const target = pid ?? selectedIdRef.current;
      if (!target) return;
      try {
        const data = await apiClient.getProjectOverview(target);
        if (selectedIdRef.current === target) {
          setOverview(data);
        }
      } catch (err) {
        reportError(err, "刷新项目总览失败");
      }
    },
    [reportError]
  );

  const refreshL1 = useCallback(
    async (pid?: string) => {
      const target = pid ?? selectedIdRef.current;
      if (!target) return;
      try {
        const data = await apiClient.getL1State(target);
        if (selectedIdRef.current === target) {
          setL1State((prev) =>
            prev && prev.revision > data.revision ? prev : data
          );
          l1RevRef.current = Math.max(l1RevRef.current, data.revision);
        }
      } catch (err) {
        reportError(err, "加载 L1 策划状态失败");
      }
    },
    [reportError]
  );

  const refreshL2 = useCallback(
    async (pid?: string) => {
      const target = pid ?? selectedIdRef.current;
      if (!target) return;
      try {
        const data = await apiClient.getL2State(target);
        if (selectedIdRef.current === target) {
          setL2State((prev) =>
            prev && prev.revision > data.revision ? prev : data
          );
          l2RevRef.current = Math.max(l2RevRef.current, data.revision);
        }
      } catch (err) {
        reportError(err, "加载 L2 排程状态失败");
      }
    },
    [reportError]
  );

  const refreshL3 = useCallback(
    async (pid?: string) => {
      const target = pid ?? selectedIdRef.current;
      if (!target) return;
      try {
        const data = await apiClient.getL3State(target);
        if (selectedIdRef.current === target) {
          setL3State((prev) =>
            prev && prev.revision > data.revision ? prev : data
          );
          l3RevRef.current = Math.max(l3RevRef.current, data.revision);
        }
      } catch (err) {
        reportError(err, "加载 L3 执行状态失败");
      }
    },
    [reportError]
  );

  const selectProject = useCallback(
    (projectId: string) => {
      const trimmed = projectId.trim();
      if (trimmed === selectedIdRef.current && trimmed !== "") return;
      clearProjectData();
      setSelectedProjectId(trimmed);
      writeUrlProjectId(trimmed);
      try {
        if (trimmed) {
          window.localStorage.setItem(STORAGE_SELECTED_PROJECT, trimmed);
        } else {
          window.localStorage.removeItem(STORAGE_SELECTED_PROJECT);
        }
      } catch {
        // ignore storage errors
      }
    },
    [clearProjectData]
  );

  // Sync active engine badge with current project
  useEffect(() => {
    const eid = (l2State?.selected_engine || overview?.selected_engine || "").trim();
    if (!eid) return;
    if (eid.includes("godot")) {
      setActiveEngineLabel("Godot");
    } else if (eid.includes("html5") || eid.includes("web")) {
      setActiveEngineLabel("Web");
    } else {
      setActiveEngineLabel(eid.slice(0, 8));
    }
  }, [l2State?.selected_engine, overview?.selected_engine]);

  // Initial startup restoration: URL ?project=<id> > localStorage > most recently updated (NEVER alphabetical, NEVER auto-create demo)
  useEffect(() => {
    let cancelled = false;
    void refreshGlobalCounts();
    (async () => {
      const list = await refreshProjects();
      if (cancelled || list.length === 0) return;

      const byId = new Set(list.map((p) => p.project_id));
      const urlId = getUrlProjectId();
      let storedId = "";
      try {
        storedId = (window.localStorage.getItem(STORAGE_SELECTED_PROJECT) || "").trim();
      } catch {
        storedId = "";
      }

      const chosen =
        (urlId && byId.has(urlId) ? urlId : "") ||
        (storedId && byId.has(storedId) ? storedId : "") ||
        list[0].project_id;

      setSelectedProjectId(chosen);
      writeUrlProjectId(chosen);
      try {
        window.localStorage.setItem(STORAGE_SELECTED_PROJECT, chosen);
      } catch {
        // ignore
      }
    })();

    return () => {
      cancelled = true;
    };
  }, [refreshProjects, refreshGlobalCounts]);

  // Initial load + single-project SSE lifecycle
  useEffect(() => {
    const pid = selectedProjectId;
    if (!pid) {
      setSseMode("idle");
      return;
    }

    let cancelled = false;

    let overviewFrames = 0;
    let syncInFlight = false;

    const acceptOverview = (nextOverview: ProjectOverview) => {
      setOverview(nextOverview);
      setProjects((prev) =>
        sortProjectsByUpdatedDesc(
          prev.map((item) =>
            item.project_id === nextOverview.project_id
              ? {
                  ...item,
                  project_name: nextOverview.project_name,
                  current_layer: nextOverview.current_layer,
                  status: nextOverview.status,
                  progress_percent: nextOverview.progress_percent,
                  l1_stage: nextOverview.l1_stage,
                  l2_status: nextOverview.l2_status,
                  l3_status: nextOverview.l3_status,
                  selected_engine: nextOverview.selected_engine,
                  pending_attention_count: nextOverview.attention_items.length,
                  updated_at: nextOverview.updated_at,
                }
              : item
          )
        )
      );
    };

    const syncProject = async () => {
      if (cancelled || syncInFlight || selectedIdRef.current !== pid) return;
      syncInFlight = true;
      const framesAtRequest = overviewFrames;
      try {
        const snapshot = await apiClient.getProjectOverview(pid);
        if (cancelled || selectedIdRef.current !== pid || framesAtRequest !== overviewFrames) return;
        acceptOverview(snapshot);
        const layers: Promise<void>[] = [];
        if (snapshot.l1_revision > l1RevRef.current) layers.push(refreshL1(pid));
        if (snapshot.l2_revision > l2RevRef.current) layers.push(refreshL2(pid));
        if (snapshot.l3_revision > l3RevRef.current || snapshot.l3_status !== l3StatusRef.current) {
          layers.push(refreshL3(pid));
        }
        await Promise.all(layers);
      } catch {
        // Keep the last snapshot during a temporary disconnect. The next tick retries.
      } finally {
        syncInFlight = false;
      }
    };
    const syncVisibleProject = () => {
      if (document.visibilityState === "visible") void syncProject();
    };

    // Fetch initial snapshots in parallel
    Promise.allSettled([
      apiClient.getProjectOverview(pid),
      apiClient.getL1State(pid),
      apiClient.getL2State(pid),
      apiClient.getL3State(pid),
      apiClient.listProjectEvents(pid, 100),
    ]).then(([ovRes, l1Res, l2Res, l3Res, evRes]) => {
      if (cancelled || selectedIdRef.current !== pid) return;
      if (ovRes.status === "fulfilled") {
        if (overviewFrames === 0) acceptOverview(ovRes.value);
        setActiveLayer(ovRes.value.current_layer);
      } else {
        reportError(ovRes.reason, "加载项目总览失败");
      }
      if (l1Res.status === "fulfilled") {
        setL1State((prev) =>
          prev && prev.revision > l1Res.value.revision ? prev : l1Res.value
        );
        l1RevRef.current = Math.max(l1RevRef.current, l1Res.value.revision);
      }
      if (l2Res.status === "fulfilled") {
        setL2State((prev) =>
          prev && prev.revision > l2Res.value.revision ? prev : l2Res.value
        );
        l2RevRef.current = Math.max(l2RevRef.current, l2Res.value.revision);
      }
      if (l3Res.status === "fulfilled") {
        setL3State((prev) =>
          prev && prev.revision > l3Res.value.revision ? prev : l3Res.value
        );
        l3RevRef.current = Math.max(l3RevRef.current, l3Res.value.revision);
      }
      if (evRes.status === "fulfilled") {
        setEvents(evRes.value.items);
      }
    });

    const client = new ProjectSseClient(pid, {
      onOverview: (nextOverview) => {
        if (selectedIdRef.current !== pid) return;
        overviewFrames += 1;
        acceptOverview(nextOverview);
      },
      onLayerSync: ({ layer, revision }) => {
        if (selectedIdRef.current !== pid) return;
        if (layer === "l1" && revision > l1RevRef.current) {
          void refreshL1(pid);
        } else if (layer === "l2" && revision > l2RevRef.current) {
          void refreshL2(pid);
        } else if (layer === "l3" && revision > l3RevRef.current) {
          void refreshL3(pid);
        } else if (layer === activeLayerRef.current) {
          // Ensure active layer reflects background prefetch_ready & state updates even on same revision
          if (layer === "l1") void refreshL1(pid);
          if (layer === "l2" && revision !== l2RevRef.current) void refreshL2(pid);
          if (layer === "l3" && revision !== l3RevRef.current) void refreshL3(pid);
        }
      },
      onEvent: (record) => {
        if (selectedIdRef.current !== pid) return;
        setEvents((prev) => {
          if (prev.some((e) => e.event_id === record.event_id)) return prev;
          return [...prev, record].slice(-180);
        });
      },
      onStreamDelta: (delta) => {
        if (selectedIdRef.current !== pid) return;
        const key = `${delta.layer}:${delta.track}`;
        setStreamDeltas((prev) => ({ ...prev, [key]: delta }));
      },
      onConnectionChange: (mode) => {
        if (selectedIdRef.current !== pid) return;
        setSseMode(mode);
      },
    });

    client.start();
    const syncTimer = window.setInterval(syncVisibleProject, PROJECT_SYNC_INTERVAL_MS);
    document.addEventListener("visibilitychange", syncVisibleProject);

    return () => {
      cancelled = true;
      window.clearInterval(syncTimer);
      document.removeEventListener("visibilitychange", syncVisibleProject);
      client.close();
    };
  }, [selectedProjectId, refreshL1, refreshL2, refreshL3, reportError]);

  const dismissAttentionItem = useCallback((itemId: string) => {
    setDismissedAttentionIds((prev) => {
      const next = new Set(prev);
      next.add(itemId);
      return next;
    });
  }, []);

  const reopenAllAttentionItems = useCallback(() => {
    setDismissedAttentionIds(new Set());
  }, []);

  // Pick highest-priority non-dismissed blocking attention item (new items auto pop)
  const activeAttentionItem = useMemo<AttentionItem | null>(() => {
    if (!overview || overview.attention_items.length === 0) return null;
    const blockingPending = overview.attention_items.find(
      (item) => item.blocking && !dismissedAttentionIds.has(item.item_id)
    );
    if (blockingPending) return blockingPending;
    return (
      overview.attention_items.find(
        (item) => !dismissedAttentionIds.has(item.item_id)
      ) ?? null
    );
  }, [overview, dismissedAttentionIds]);

  const runAction = useCallback(
    async <T,>(fn: () => Promise<T>, label = "操作失败"): Promise<T | null> => {
      setBusyCount((c) => c + 1);
      try {
        return await fn();
      } catch (err) {
        reportError(err, label);
        return null;
      } finally {
        setBusyCount((c) => Math.max(0, c - 1));
      }
    },
    [reportError]
  );

  const value = useMemo<WorkspaceContextValue>(
    () => ({
      projects,
      projectsLoaded,
      selectedProjectId,
      overview,
      l1State,
      l2State,
      l3State,
      events,
      streamDeltas,
      sseMode,
      activeLayer,
      setActiveLayer,
      banners,
      pushBanner,
      dismissBanner,
      toasts,
      pushToast,
      dismissToast,
      reportError,
      selectProject,
      refreshProjects,
      refreshOverview,
      refreshL1,
      refreshL2,
      refreshL3,
      setL1State,
      setL2State,
      setL3State,
      modelCenterOpen,
      setModelCenterOpen,
      engineCenterOpen,
      setEngineCenterOpen,
      projectsDrawerOpen,
      setProjectsDrawerOpen,
      createProjectOpen,
      setCreateProjectOpen,
      dismissedAttentionIds,
      dismissAttentionItem,
      reopenAllAttentionItems,
      activeAttentionItem,
      isBusy: busyCount > 0,
      runAction,
      enabledModelCount,
      setEnabledModelCount,
      engineCount,
      setEngineCount,
      activeEngineLabel,
      setActiveEngineLabel,
      refreshGlobalCounts,
    }),
    [
      projects,
      projectsLoaded,
      selectedProjectId,
      overview,
      l1State,
      l2State,
      l3State,
      events,
      streamDeltas,
      sseMode,
      activeLayer,
      banners,
      pushBanner,
      dismissBanner,
      toasts,
      pushToast,
      dismissToast,
      reportError,
      selectProject,
      refreshProjects,
      refreshOverview,
      refreshL1,
      refreshL2,
      refreshL3,
      modelCenterOpen,
      setModelCenterOpen,
      engineCenterOpen,
      setEngineCenterOpen,
      projectsDrawerOpen,
      createProjectOpen,
      dismissedAttentionIds,
      dismissAttentionItem,
      reopenAllAttentionItems,
      activeAttentionItem,
      busyCount,
      runAction,
      enabledModelCount,
      engineCount,
      activeEngineLabel,
      refreshGlobalCounts,
    ]
  );

  return (
    <WorkspaceContext.Provider value={value}>
      {children}
    </WorkspaceContext.Provider>
  );
}

export function useWorkspace(): WorkspaceContextValue {
  const ctx = useContext(WorkspaceContext);
  if (!ctx) {
    throw new Error("useWorkspace must be used inside WorkspaceProvider");
  }
  return ctx;
}
