import { useEffect, useMemo, useState } from "react";
import { apiClient } from "../api/client";
import { CAPABILITY_SLOTS } from "../api/contract";
import type {
  CapabilitySlot,
  ModelEntry,
  ModelPoolConfig,
  ModelProbeItem,
  ModelSourceStatus,
  ModelStatItem,
  ProviderKind,
  RoutingStrategy,
  TransportKind,
} from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";
import { SLOT_LABELS, STRATEGY_LABELS } from "../utils/labels";

const PROVIDER_LABELS: Record<ProviderKind, string> = {
  openai: "OpenAI / 兼容",
  gemini: "Google Gemini",
  anthropic: "Anthropic",
  deepseek: "DeepSeek",
  ollama: "Ollama（本地免 Key）",
  lmstudio: "LM Studio（本地免 Key）",
  custom_openai: "自定义 OpenAI 兼容",
  cli: "本地 CLI",
};

const PROVIDER_DEFAULTS: Record<ProviderKind, { baseUrl: string; keyEnv: string; family: string }> = {
  openai: { baseUrl: "https://api.openai.com/v1", keyEnv: "OPENAI_API_KEY", family: "openai" },
  gemini: { baseUrl: "https://generativelanguage.googleapis.com/v1beta", keyEnv: "GEMINI_API_KEY", family: "gemini" },
  anthropic: { baseUrl: "https://api.anthropic.com/v1", keyEnv: "ANTHROPIC_API_KEY", family: "anthropic" },
  deepseek: { baseUrl: "https://api.deepseek.com/v1", keyEnv: "DEEPSEEK_API_KEY", family: "deepseek" },
  ollama: { baseUrl: "http://127.0.0.1:11434/v1", keyEnv: "", family: "ollama" },
  lmstudio: { baseUrl: "http://127.0.0.1:1234/v1", keyEnv: "", family: "lmstudio" },
  custom_openai: { baseUrl: "", keyEnv: "CUSTOM_OPENAI_API_KEY", family: "custom" },
  cli: { baseUrl: "", keyEnv: "", family: "cli" },
};

const SLOT_DESCRIPTIONS: Record<CapabilitySlot, string> = {
  architect: "统筹唯一骨架、10 秒卖点与分段排期，是三层工作的总设计师",
  creative_review: "多模型 Flash 并发 Roll 牌、预加载、融合检验与圆桌评审（默认优先高速 Flash 小模型）",
  independent_qa: "跨家族独立审校与终验，必须与生产槽位保持不同模型家族",
  fast_utility: "灵感定界、轻量摘要与辅助工具（默认优先高速 Flash 小模型）",
  system_code: "程序系统、玩法逻辑、HUD 与构建实现（L3 生产主力）",
  content_design: "内容、场景、SVG 矢量美术、WAV 音频与文案实现",
};

const SLOT_GROUPS: { layer: string; title: string; slots: CapabilitySlot[] }[] = [
  { layer: "l1", title: "L1 · 策划构思 Agent", slots: ["architect", "creative_review", "fast_utility"] },
  { layer: "l2", title: "L2 · 编排与独立验收", slots: ["independent_qa"] },
  { layer: "l3", title: "L3 · 工种生产 Agent", slots: ["system_code", "content_design"] },
];

const STRATEGY_HINTS: Record<RoutingStrategy, string> = {
  balanced_cross_family: "均衡跨家族：兼顾质量与速度，并强制独立审校避开生产家族",
  quality_first: "质量优先：按模型质量档位优先分配，适合重玩法重叙事的项目",
  fast_budget: "极速省时：优先低延迟模型，适合小体量原型与冲刺排期",
  single_model: "单模型接管：所有岗位统一使用同一个模型，会关闭跨家族审校隔离",
};

type FilterTab = "enabled" | "all" | "cli" | "manual";

function isCliEntry(entry: ModelEntry): boolean {
  return entry.transport === "cli" || entry.provider === "cli";
}

function sourceLabelOf(entry: ModelEntry): string {
  if (isCliEntry(entry)) return entry.source_name || "本地 CLI";
  return entry.source_name || entry.provider;
}

/** 可用于真实调用/自动推荐的模型：已入池、具备凭据或本地 CLI、且最近一次实测未失败。 */
function isEntryUsable(entry: ModelEntry): boolean {
  if (!entry.enabled) return false;
  if (entry.key_present === false) return false;
  if (entry.last_probe_ok === false) return false;
  return true;
}

function bindingStateText(entry: ModelEntry | undefined): string {
  if (!entry) return "尚未绑定模型";
  if (!entry.enabled) return "当前绑定未入池";
  if (entry.key_present === false) return "当前绑定缺少密钥/不可用";
  if (entry.last_probe_ok === false) return "当前绑定实测失败";
  if (entry.last_probe_ok === true) return "当前绑定已实测通过";
  return "当前绑定尚未实测";
}

function hasUnusableSlotBinding(cfg: ModelPoolConfig): boolean {
  return (CAPABILITY_SLOTS as readonly CapabilitySlot[]).some((slot) => {
    const id = cfg.slots[slot];
    const entry = cfg.entries.find((e) => e.model_id === id);
    return !entry || !isEntryUsable(entry);
  });
}

function bestUsableEntryId(cfg: ModelPoolConfig): string {
  const usable = cfg.entries.filter(isEntryUsable);
  if (!usable.length) return "";
  return [...usable].sort((a, b) => {
    const score = (e: ModelEntry) =>
      (e.last_probe_ok === true ? 40 : 0) + e.quality_tier * 5 + e.speed_tier * 3;
    return score(b) - score(a);
  })[0].model_id;
}

function compactModelName(entry: ModelEntry): string {
  const raw = entry.display_name || entry.model_id;
  const part = raw.includes(" · ") ? raw.split(" · ").pop() || raw : raw;
  return part.replace(/^auto\//, "");
}

function makeNewEntry(): ModelEntry {
  return {
    model_id: "",
    display_name: "",
    provider: "custom_openai",
    family: "custom",
    transport: "http",
    model_name: "",
    base_url: "",
    api_key_env: "CUSTOM_OPENAI_API_KEY",
    custom_base_url: true,
    custom_api_key_env: true,
    cli_command: "",
    cli_args: [],
    enabled: true,
    supports_vision: false,
    supports_json_mode: true,
    max_output_tokens: 8192,
    timeout_sec: 120,
    quality_tier: 3,
    speed_tier: 3,
    capabilities: [...CAPABILITY_SLOTS],
    key_present: false,
    cooldown_until: "",
    last_probe_ok: null,
    last_probe_latency_ms: null,
    last_probe_error: "",
    last_probed_at: "",
    origin: "manual",
    source_name: "手动添加",
  };
}

function formatScanTime(value?: string): string {
  if (!value) return "尚未扫描";
  const d = new Date(value);
  if (Number.isNaN(d.getTime())) return value;
  return d.toLocaleString("zh-CN", { hour12: false });
}

function probeChip(entry: ModelEntry, local: ModelProbeItem | undefined) {
  if (local) {
    return local.ok ? (
      <span className="chip ok" title={local.message}>
        ✓ 实测 {(local.latency_ms / 1000).toFixed(2)}s
      </span>
    ) : (
      <span className="chip bad" title={local.message}>✗ 实测失败</span>
    );
  }
  if (entry.last_probe_ok === true) {
    return (
      <span className="chip ok" title={`${entry.last_probe_error || entry.last_probed_at || "实测通过"}`}>
        ✓ 实测 {((entry.last_probe_latency_ms ?? 0) / 1000).toFixed(2)}s
      </span>
    );
  }
  if (entry.last_probe_ok === false) {
    return <span className="chip bad" title={entry.last_probe_error || "实测失败"}>✗ 实测失败</span>;
  }
  return <span className="chip">未测</span>;
}

function EntryEditor({
  draft,
  onChange,
}: {
  draft: ModelEntry;
  onChange: (next: ModelEntry) => void;
}) {
  const cli = draft.transport === "cli" || draft.provider === "cli";
  const patch = (p: Partial<ModelEntry>) => onChange({ ...draft, ...p });
  const toggleCapability = (cap: CapabilitySlot) => {
    const has = draft.capabilities.includes(cap);
    patch({
      capabilities: has
        ? draft.capabilities.filter((c) => c !== cap)
        : [...draft.capabilities, cap],
    });
  };
  const clampNumber = (raw: string, min: number, max: number, fallback: number) => {
    const n = Number(raw);
    if (!Number.isFinite(n)) return fallback;
    return Math.min(max, Math.max(min, n));
  };

  return (
    <>
      <select
        className="sp-select"
        value={draft.transport}
        title="传输方式"
        onChange={(e) => {
          const transport = e.target.value as TransportKind;
          if (transport === "cli") {
            patch({ transport, provider: "cli", family: "cli", base_url: "", api_key_env: "" });
          } else {
            const p = (draft.provider === "cli" ? "custom_openai" : draft.provider) as ProviderKind;
            const def = PROVIDER_DEFAULTS[p];
            patch({
              transport,
              provider: p,
              family: draft.family === "cli" ? def.family : draft.family,
              base_url: draft.base_url || def.baseUrl,
              api_key_env: draft.api_key_env || def.keyEnv,
            });
          }
        }}
      >
        <option value="http">API / 本地网关</option>
        <option value="cli">本地 CLI</option>
      </select>
      <select
        className="sp-select"
        value={draft.provider}
        title="厂商 / Provider"
        onChange={(e) => {
          const provider = e.target.value as ProviderKind;
          const def = PROVIDER_DEFAULTS[provider];
          patch({
            provider,
            family: def.family,
            transport: provider === "cli" ? "cli" : "http",
            base_url: provider === "cli" ? "" : def.baseUrl,
            api_key_env: def.keyEnv,
            custom_base_url: provider !== "cli",
            custom_api_key_env: provider !== "cli" && Boolean(def.keyEnv),
          });
        }}
      >
        {(Object.keys(PROVIDER_LABELS) as ProviderKind[]).map((p) => (
          <option key={p} value={p}>{PROVIDER_LABELS[p]}</option>
        ))}
      </select>
      <input
        className="sp-input"
        value={draft.model_name}
        placeholder={cli ? "可执行文件名（如 agy / claude / codex）" : "模型名（如 deepseek-chat / auto/glm-5.4）"}
        onChange={(e) => patch({ model_name: e.target.value })}
      />
      <input
        className="sp-input"
        value={draft.display_name}
        placeholder="显示名称"
        onChange={(e) => patch({ display_name: e.target.value })}
      />
      {cli ? (
        <>
          <input
            className="sp-input"
            value={draft.cli_command}
            placeholder="CLI 命令路径（留空使用 model_name）"
            onChange={(e) => patch({ cli_command: e.target.value })}
          />
          <input
            className="sp-input mono"
            value={draft.cli_args.join(" ")}
            placeholder="CLI 参数（空格分隔，如 -p）"
            onChange={(e) => patch({ cli_args: e.target.value.split(/\s+/).filter(Boolean) })}
          />
          <input
            className="sp-input"
            value={draft.family}
            placeholder="模型家族（用于跨家族隔离）"
            onChange={(e) => patch({ family: e.target.value })}
          />
        </>
      ) : (
        <>
          <input
            className="sp-input"
            value={draft.base_url}
            placeholder="API Base URL"
            onChange={(e) => patch({ base_url: e.target.value, custom_base_url: true })}
          />
          <input
            className="sp-input mono"
            value={draft.api_key_env}
            placeholder="密钥环境变量名（严禁填写明文 Key）"
            onChange={(e) => patch({ api_key_env: e.target.value, custom_api_key_env: true })}
          />
          <input
            className="sp-input"
            value={draft.family}
            placeholder="模型家族（用于跨家族隔离）"
            onChange={(e) => patch({ family: e.target.value })}
          />
        </>
      )}
      <details className="edit-advanced">
        <summary>高级能力与等级（槽位匹配 / 跨家族隔离）</summary>
        <div className="edit-advanced-grid">
          <div className="edit-cap-group">
            <span>可承担能力槽位</span>
            <div className="edit-cap-list">
              {CAPABILITY_SLOTS.map((cap) => (
                <label key={cap} className="edit-cap-item">
                  <input
                    type="checkbox"
                    checked={draft.capabilities.includes(cap)}
                    onChange={() => toggleCapability(cap)}
                  />
                  {SLOT_LABELS[cap]}
                </label>
              ))}
            </div>
          </div>
          <label className="edit-check-item">
            <input
              type="checkbox"
              checked={draft.supports_vision}
              onChange={(e) => patch({ supports_vision: e.target.checked })}
            />
            支持视觉多模态
          </label>
          <label className="edit-check-item">
            <input
              type="checkbox"
              checked={draft.supports_json_mode}
              onChange={(e) => patch({ supports_json_mode: e.target.checked })}
            />
            支持 JSON 模式
          </label>
          <label className="edit-mini-field">
            <span>最大输出 token</span>
            <input
              className="sp-input"
              type="number"
              min={512}
              max={131072}
              value={draft.max_output_tokens}
              onChange={(e) =>
                patch({ max_output_tokens: Math.round(clampNumber(e.target.value, 512, 131072, 8192)) })
              }
            />
          </label>
          <label className="edit-mini-field">
            <span>单模型预算（秒）</span>
            <input
              className="sp-input"
              type="number"
              min={5}
              max={600}
              value={draft.timeout_sec}
              onChange={(e) =>
                patch({ timeout_sec: clampNumber(e.target.value, 5, 600, 120) })
              }
            />
          </label>
          {!cli && (
            <>
              <label className="edit-check-item">
                <input
                  type="checkbox"
                  checked={draft.streaming ?? true}
                  onChange={(e) => patch({ streaming: e.target.checked })}
                />
                启用流式输出
              </label>
              {draft.streaming !== false && (
                <>
                  <label className="edit-mini-field">
                    <span>首个输出上限（秒）</span>
                    <input
                      className="sp-input"
                      type="number"
                      min={1}
                      max={600}
                      placeholder="默认"
                      value={draft.first_output_timeout_sec ?? ""}
                      onChange={(e) => patch({
                        first_output_timeout_sec: e.target.value === "" ? null : clampNumber(e.target.value, 1, 600, 120),
                      })}
                    />
                  </label>
                  <label className="edit-mini-field">
                    <span>流空闲上限（秒）</span>
                    <input
                      className="sp-input"
                      type="number"
                      min={1}
                      max={600}
                      placeholder="默认"
                      value={draft.stream_idle_timeout_sec ?? ""}
                      onChange={(e) => patch({
                        stream_idle_timeout_sec: e.target.value === "" ? null : clampNumber(e.target.value, 1, 600, 45),
                      })}
                    />
                  </label>
                </>
              )}
              {draft.provider !== "gemini" && draft.provider !== "anthropic" && (
                <label className="edit-mini-field">
                  <span>思考档位</span>
                  <select
                    className="sp-select"
                    value={draft.reasoning_effort ?? ""}
                    onChange={(e) => patch({ reasoning_effort: (e.target.value || null) as ModelEntry["reasoning_effort"] })}
                  >
                    <option value="">默认</option>
                    <option value="none">关闭</option>
                    <option value="minimal">最少</option>
                    <option value="low">低</option>
                    <option value="medium">中</option>
                    <option value="high">高</option>
                    <option value="xhigh">很高</option>
                    <option value="max">最高</option>
                  </select>
                </label>
              )}
            </>
          )}
          <label className="edit-mini-field">
            <span>质量档位（1–5）</span>
            <input
              className="sp-input"
              type="number"
              min={1}
              max={5}
              value={draft.quality_tier}
              onChange={(e) =>
                patch({ quality_tier: Math.round(clampNumber(e.target.value, 1, 5, 3)) })
              }
            />
          </label>
          <label className="edit-mini-field">
            <span>速度档位（1–5）</span>
            <input
              className="sp-input"
              type="number"
              min={1}
              max={5}
              value={draft.speed_tier}
              onChange={(e) =>
                patch({ speed_tier: Math.round(clampNumber(e.target.value, 1, 5, 3)) })
              }
            />
          </label>
        </div>
      </details>
    </>
  );
}

export function ModelCenterPanel({ topOffset = "var(--bar-height)" }: { topOffset?: string }) {
  const {
    modelCenterOpen,
    setModelCenterOpen,
    runAction,
    reportError,
    pushToast,
    setEnabledModelCount,
  } = useWorkspace();

  const [pool, setPool] = useState<ModelPoolConfig | null>(null);
  const [stats, setStats] = useState<ModelStatItem[]>([]);
  const [loading, setLoading] = useState(false);
  const [scanning, setScanning] = useState(false);
  const [batchProbing, setBatchProbing] = useState(false);
  const [autoConfigBusy, setAutoConfigBusy] = useState(false);
  const [probingIds, setProbingIds] = useState<Set<string>>(new Set());
  const [probeResults, setProbeResults] = useState<Record<string, ModelProbeItem>>({});
  const [filterTab, setFilterTab] = useState<FilterTab>("enabled");
  const [search, setSearch] = useState("");
  const [expanded, setExpanded] = useState<Record<string, boolean>>({});
  const [drafts, setDrafts] = useState<Record<string, ModelEntry>>({});
  const [newEntry, setNewEntry] = useState<ModelEntry | null>(null);
  const [singleId, setSingleId] = useState("");
  const [pendingEndpoints, setPendingEndpoints] = useState<string[]>([]);
  const [customInput, setCustomInput] = useState("");
  const [allowCli, setAllowCli] = useState(true);
  const [allowLocal, setAllowLocal] = useState(true);
  const [scanNotes, setScanNotes] = useState<string[]>([]);
  const [showStats, setShowStats] = useState(false);

  const applyPool = (next: ModelPoolConfig) => {
    setPool(next);
    setEnabledModelCount(next.entries.filter((e) => e.enabled).length);
    if (next.strategy === "single_model") {
      setSingleId(next.slots.architect || "");
    }
  };

  useEffect(() => {
    if (!modelCenterOpen) return;
    let cancelled = false;
    setLoading(true);
    Promise.all([apiClient.getModelPool(), apiClient.getModelStats()])
      .then(([p, s]) => {
        if (cancelled) return;
        applyPool(p);
        setStats(s.items);
        setPendingEndpoints(p.custom_endpoints || []);
        setSingleId(
          p.strategy === "single_model"
            ? p.slots.architect || p.entries.find((e) => e.enabled)?.model_id || ""
            : p.entries.find((e) => e.enabled)?.model_id || ""
        );
        setScanNotes([]);
        setProbeResults({});
        setDrafts({});
        setExpanded({});
        setNewEntry(null);
        setFilterTab("enabled");
        setSearch("");
      })
      .catch((err) => {
        if (!cancelled) reportError(err, "读取模型池配置失败");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [modelCenterOpen]);

  const visibleEntries = useMemo(() => {
    if (!pool) return [];
    const q = search.trim().toLowerCase();
    return pool.entries.filter((entry) => {
      if (filterTab === "enabled" && !entry.enabled) return false;
      if (filterTab === "cli" && !isCliEntry(entry)) return false;
      if (filterTab === "manual" && entry.origin !== "manual") return false;
      if (!q) return true;
      const hay = [
        entry.model_id,
        entry.display_name,
        entry.model_name,
        entry.provider,
        entry.family,
        entry.source_name || "",
        entry.base_url,
        entry.cli_command,
      ]
        .join(" ")
        .toLowerCase();
      return hay.includes(q);
    });
  }, [pool, filterTab, search]);

  if (!modelCenterOpen) return null;
  if (!pool && loading) {
    return (
      <section id="panel-models" className="studio-panel" style={{ top: topOffset }} aria-label="动态模型中心">
        <div className="panel-inner">
          <div className="sp-card">
            <p className="panel-sub">正在读取本地模型池配置…</p>
          </div>
        </div>
      </section>
    );
  }
  if (!pool) return null;

  const enabledEntries = pool.entries.filter((e) => e.enabled);
  const usableEntries = pool.entries.filter(isEntryUsable);
  const cliEntries = pool.entries.filter(isCliEntry);
  const manualEntries = pool.entries.filter((e) => e.origin === "manual");
  const failingEnabled = pool.entries.filter(
    (e) => e.enabled && (probeResults[e.model_id]?.ok === false || (probeResults[e.model_id] === undefined && e.last_probe_ok === false))
  );
  const unusableSlotCount = (CAPABILITY_SLOTS as readonly CapabilitySlot[]).filter((slot) => {
    const entry = pool.entries.find((e) => e.model_id === pool.slots[slot]);
    return !entry || !isEntryUsable(entry);
  }).length;
  const needsAutoConfig = unusableSlotCount > 0;
  const activeSingleId =
    pool.strategy === "single_model"
      ? pool.slots.architect || singleId || usableEntries[0]?.model_id || enabledEntries[0]?.model_id || pool.entries[0]?.model_id || ""
      : singleId || usableEntries[0]?.model_id || enabledEntries[0]?.model_id || pool.entries[0]?.model_id || "";
  const sourceList: ModelSourceStatus[] = pool.sources || [];
  const anyBusy = scanning || batchProbing || autoConfigBusy;

  const handleRefreshPool = async () => {
    setLoading(true);
    try {
      const [p, s] = await Promise.all([apiClient.getModelPool(), apiClient.getModelStats()]);
      applyPool(p);
      setStats(s.items);
      setPendingEndpoints(p.custom_endpoints || []);
    } catch (err) {
      reportError(err, "刷新模型池失败");
    } finally {
      setLoading(false);
    }
  };

  const handleScan = async (opts?: { endpoints?: string[]; cli?: boolean; local?: boolean }) => {
    const endpoints = opts?.endpoints ?? pendingEndpoints;
    const cli = opts?.cli ?? allowCli;
    const local = opts?.local ?? allowLocal;
    setScanning(true);
    try {
      const res = await apiClient.scanModels({
        custom_endpoints: endpoints,
        allow_cli: cli,
        allow_local_gateways: local,
      });
      let finalPool = res.pool;
      let autoConfigured = false;
      // 刷新扫描后若原岗位绑定不可用（例如默认云端模型缺少密钥），立即按当前策略自动完成三层岗位配置。
      if (hasUnusableSlotBinding(finalPool) && finalPool.entries.some(isEntryUsable)) {
        try {
          if (finalPool.strategy === "single_model") {
            const bestId = bestUsableEntryId(finalPool);
            if (bestId) {
              finalPool = await apiClient.applyRoutingStrategy({
                strategy: "single_model",
                single_model_id: bestId,
              });
              autoConfigured = true;
            }
          } else {
            finalPool = await apiClient.applyRoutingStrategy({ strategy: finalPool.strategy });
            autoConfigured = true;
          }
        } catch (err) {
          reportError(err, "扫描后自动配置岗位模型失败");
        }
      }
      applyPool(finalPool);
      setPendingEndpoints(finalPool.custom_endpoints || endpoints);
      setScanNotes(res.notes || []);
      const cliFound = finalPool.entries.filter((e) => e.origin === "discovered" && isCliEntry(e)).length;
      const localOnline = (res.sources || []).filter((s) => s.online && (s.kind === "local_http" || s.kind === "custom_http")).length;
      pushToast(
        `扫描完成：发现 ${res.discovered_count} 个模型（含 ${cliFound} 个本地 CLI，${localOnline} 个在线网关/服务）${
          autoConfigured ? "；已按当前策略自动配置三层岗位模型" : ""
        }`,
        "ok"
      );
    } catch (err) {
      reportError(err, "扫描本机模型失败");
    } finally {
      setScanning(false);
    }
  };

  const handleProbe = async (modelIds: string[], batch = false) => {
    const ids = Array.from(new Set(modelIds.filter(Boolean)));
    if (!ids.length) return;
    if (batch) setBatchProbing(true);
    setProbingIds((prev) => new Set([...prev, ...ids]));
    try {
      const res = await apiClient.probeModels({ model_ids: ids, disable_failed: false, deep_probe: true });
      applyPool(res.pool);
      setProbeResults((prev) => {
        const next = { ...prev };
        for (const item of res.results) next[item.model_id] = item;
        return next;
      });
      const ok = res.results.filter((r) => r.ok).length;
      const fail = res.results.length - ok;
      pushToast(
        `实测完成：通过 ${ok} / 失败 ${fail}（失败模型将在自动推荐中被优先跳过）`,
        fail ? "warn" : "ok"
      );
    } catch (err) {
      reportError(err, "测通模型失败");
    } finally {
      setProbingIds((prev) => {
        const next = new Set(prev);
        for (const id of ids) next.delete(id);
        return next;
      });
      if (batch) setBatchProbing(false);
    }
  };

  const handleToggleEnabled = async (entry: ModelEntry, checked: boolean) => {
    const nextEntries = pool.entries.map((e) =>
      e.model_id === entry.model_id ? { ...e, enabled: checked } : e
    );
    const next = await runAction(() => apiClient.updateModelPool({ entries: nextEntries }), "更新候选模型池失败");
    if (next) applyPool(next);
  };

  const handleVisibleEnabled = async (flag: boolean) => {
    const ids = new Set(visibleEntries.map((e) => e.model_id));
    if (!ids.size) return;
    const nextEntries = pool.entries.map((e) => (ids.has(e.model_id) ? { ...e, enabled: flag } : e));
    const next = await runAction(() => apiClient.updateModelPool({ entries: nextEntries }), "批量更新候选模型池失败");
    if (next) {
      applyPool(next);
      pushToast(`已${flag ? "勾选" : "取消勾选"}当前列表 ${ids.size} 个模型`, "ok");
    }
  };

  const handleDisableFailed = async () => {
    const failedIds = new Set(failingEnabled.map((e) => e.model_id));
    if (!failedIds.size) return;
    const nextEntries = pool.entries.map((e) => (failedIds.has(e.model_id) ? { ...e, enabled: false } : e));
    const next = await runAction(() => apiClient.updateModelPool({ entries: nextEntries }), "停用失败模型失败");
    if (next) {
      applyPool(next);
      pushToast(`已停用 ${failedIds.size} 个实测失败的模型；自动推荐将跳过它们`, "ok");
    }
  };

  const handleChangeSlot = async (slot: CapabilitySlot, modelId: string) => {
    if (!modelId) return;
    const nextSlots = { ...pool.slots, [slot]: modelId };
    const target = pool.entries.find((e) => e.model_id === modelId);
    const needEnable = Boolean(target && !target.enabled);
    const nextEntries = needEnable
      ? pool.entries.map((e) => (e.model_id === modelId ? { ...e, enabled: true } : e))
      : null;
    const next = await runAction(
      () =>
        apiClient.updateModelPool({
          slots: nextSlots,
          ...(nextEntries ? { entries: nextEntries } : {}),
        }),
      "更新岗位模型绑定失败"
    );
    if (next) {
      applyPool(next);
      pushToast(
        `岗位「${SLOT_LABELS[slot]}」已切换为 ${next.entries.find((e) => e.model_id === modelId)?.display_name || modelId}${needEnable ? "（已自动勾选入池）" : ""}`,
        "ok"
      );
    }
  };

  const applySingleModel = async (modelId: string) => {
    if (!modelId) {
      pushToast("请先选择一个模型", "err");
      return;
    }
    const target = pool.entries.find((e) => e.model_id === modelId);
    if (!target) {
      pushToast("所选模型已不在模型池中", "err");
      return;
    }
    let nextEntries = pool.entries;
    if (!target.enabled) {
      nextEntries = pool.entries.map((e) => (e.model_id === modelId ? { ...e, enabled: true } : e));
      const enabledPool = await runAction(
        () => apiClient.updateModelPool({ entries: nextEntries }),
        "启用单模型失败"
      );
      if (!enabledPool) return;
      applyPool(enabledPool);
    }
    const next = await runAction(
      () => apiClient.applyRoutingStrategy({ strategy: "single_model", single_model_id: modelId }),
      "切换单模型接管失败"
    );
    if (next) {
      applyPool(next);
      pushToast(
        `已一键全员切换为单模型「${target.display_name || target.model_id}」，并同步三层岗位（跨家族审校隔离已关闭）`,
        "warn"
      );
    }
  };

  const handleStrategyClick = async (strategy: RoutingStrategy) => {
    if (strategy === "single_model") {
      await applySingleModel(activeSingleId);
      return;
    }
    const next = await runAction(
      () => apiClient.applyRoutingStrategy({ strategy }),
      "应用路由策略失败"
    );
    if (next) {
      applyPool(next);
      pushToast(
        next.cross_family_isolated
          ? `已切换至「${STRATEGY_LABELS[strategy]}」，三层岗位已重新分配并保存`
          : `已切换至「${STRATEGY_LABELS[strategy]}」：${next.cross_family_warning || "跨家族隔离未开启"}`,
        next.cross_family_isolated ? "ok" : "warn"
      );
    }
  };

  const handleAutoConfig = async () => {
    if (!usableEntries.length) {
      pushToast("当前没有可用模型：请先点击「↻ 刷新扫描」，并对需要的模型执行「测通」", "err");
      return;
    }
    const strategy: RoutingStrategy =
      pool.strategy === "single_model" ? "balanced_cross_family" : pool.strategy;
    setAutoConfigBusy(true);
    try {
      const next = await runAction(
        () => apiClient.applyRoutingStrategy({ strategy }),
        "一键自动配置三层岗位失败"
      );
      if (!next) return;
      applyPool(next);
      setSingleId(next.slots.architect || "");
      const summary = (CAPABILITY_SLOTS as readonly CapabilitySlot[])
        .map((slot) => {
          const bound = next.entries.find((e) => e.model_id === next.slots[slot]);
          return bound ? compactModelName(bound) : "未绑定";
        })
        .join(" / ");
      pushToast(
        `已按「${STRATEGY_LABELS[strategy]}」一键自动配置三层岗位：${summary}`,
        next.cross_family_isolated ? "ok" : "warn"
      );
    } finally {
      setAutoConfigBusy(false);
    }
  };

  const handleSaveEntry = async (entry: ModelEntry) => {
    const next = await runAction(() => apiClient.upsertModelEntry({ entry }), "保存模型条目失败");
    if (!next) return false;
    applyPool(next);
    pushToast(`已保存模型「${entry.display_name || entry.model_name || entry.model_id}」`, "ok");
    return true;
  };

  const handleSaveDraft = async (modelId: string) => {
    const draft = drafts[modelId];
    if (!draft) return;
    if (!draft.model_name.trim()) {
      pushToast("请填写模型名称 model_name", "err");
      return;
    }
    const ok = await handleSaveEntry(draft);
    if (ok) {
      setDrafts((prev) => {
        const next = { ...prev };
        delete next[modelId];
        return next;
      });
      setExpanded((prev) => ({ ...prev, [modelId]: false }));
    }
  };

  const handleSaveNewEntry = async () => {
    if (!newEntry) return;
    if (!newEntry.model_id.trim() || !newEntry.model_name.trim()) {
      pushToast("请填写唯一标识 model_id 与模型名称 model_name", "err");
      return;
    }
    if (pool.entries.some((e) => e.model_id === newEntry.model_id.trim())) {
      pushToast("模型标识 model_id 已存在，请更换唯一标识", "err");
      return;
    }
    const candidate: ModelEntry = {
      ...newEntry,
      model_id: newEntry.model_id.trim(),
      display_name: newEntry.display_name.trim() || newEntry.model_name.trim(),
      model_name: newEntry.model_name.trim(),
      origin: "manual",
      source_name: "手动添加",
    };
    const ok = await handleSaveEntry(candidate);
    if (ok) {
      setNewEntry(null);
      setFilterTab("manual");
    }
  };

  const handleDeleteEntry = async (entry: ModelEntry) => {
    if (!window.confirm(`确认把模型「${entry.display_name || entry.model_id}」移出模型池？`)) return;
    const res = await runAction(() => apiClient.deleteModelEntry(entry.model_id), "删除模型条目失败");
    if (res?.deleted) {
      applyPool(res.pool);
      if (singleId === entry.model_id) {
        setSingleId(res.pool.entries.find((e) => e.enabled)?.model_id || "");
      }
      setDrafts((prev) => {
        const next = { ...prev };
        delete next[entry.model_id];
        return next;
      });
      pushToast(`已移出模型「${entry.display_name || entry.model_id}」`, "ok");
    }
  };

  const handleSaveAndSync = async () => {
    const mergedEntries = pool.entries.map((e) => drafts[e.model_id] ?? e);
    const next = await runAction(
      () =>
        apiClient.updateModelPool({
          strategy: pool.strategy,
          slots: pool.slots,
          entries: mergedEntries,
          custom_endpoints: pendingEndpoints,
        }),
      "保存并同步模型配置失败"
    );
    if (next) {
      applyPool(next);
      setDrafts({});
      pushToast(`已保存并同步到三层岗位配置（${next.entries.filter((e) => e.enabled).length} 个已入池模型）`, "ok");
      await handleRefreshPool();
    }
  };

  const handleAddEndpoint = () => {
    const val = customInput.trim();
    if (!val) return;
    if (pendingEndpoints.includes(val)) {
      setCustomInput("");
      return;
    }
    const next = [...pendingEndpoints, val];
    setPendingEndpoints(next);
    setCustomInput("");
    void handleScan({ endpoints: next });
  };

  const handleRemoveEndpoint = (ep: string) => {
    const next = pendingEndpoints.filter((x) => x !== ep);
    setPendingEndpoints(next);
    void handleScan({ endpoints: next });
  };

  const candidatesForSlot = (slot: CapabilitySlot): ModelEntry[] => {
    const capable = usableEntries.filter((e) => e.capabilities.length === 0 || e.capabilities.includes(slot));
    const source = capable.length ? capable : usableEntries;
    const usedElsewhere = new Set(
      (CAPABILITY_SLOTS as readonly CapabilitySlot[])
        .filter((other) => other !== slot)
        .map((other) => pool.slots[other])
        .filter(Boolean)
    );
    return [...source]
      .sort((a, b) => {
        const score = (e: ModelEntry) =>
          (e.model_id === pool.slots[slot] ? 1000 : 0) +
          (usedElsewhere.has(e.model_id) ? -25 : 0) +
          (e.last_probe_ok === true ? 40 : 0) +
          e.quality_tier * 5 +
          e.speed_tier * 3;
        return score(b) - score(a);
      })
      .slice(0, 3);
  };

  const tabs: { id: FilterTab; label: string; count: number }[] = [
    { id: "enabled", label: "已入池", count: enabledEntries.length },
    { id: "all", label: "全部", count: pool.entries.length },
    { id: "cli", label: "本地 CLI", count: cliEntries.length },
    { id: "manual", label: "手动添加", count: manualEntries.length },
  ];

  return (
    <section id="panel-models" className="studio-panel" style={{ top: topOffset }} aria-label="动态模型中心">
      <div className="panel-inner">
        <div className="panel-header sticky-head">
          <div>
            <h2>动态模型中心 · 三层 Agent 岗位配置</h2>
            <p className="panel-sub">
              先选策略并在下方直接为 L1 / L2 / L3 岗位指定模型，再点右侧「保存并同步」生效 · 当前已入池 {enabledEntries.length} / 共 {pool.entries.length} 个模型
            </p>
          </div>
          <div className="panel-actions">
            <button id="mp-refresh" type="button" className="studio-btn" disabled={anyBusy} onClick={() => void handleScan()}>
              {scanning ? "扫描中…" : "↻ 刷新扫描"}
            </button>
            <button
              id="mp-add-manual"
              type="button"
              className="studio-btn"
              disabled={anyBusy}
              onClick={() => {
                setNewEntry(makeNewEntry());
                setFilterTab("manual");
                setSearch("");
              }}
            >
              + 手动添加模型
            </button>
            <button id="mp-apply-all" type="button" className="studio-btn primary" disabled={anyBusy} onClick={() => void handleSaveAndSync()}>
              ✦ 保存并同步应用到三层
            </button>
            <button id="mp-close" type="button" className="studio-btn" onClick={() => setModelCenterOpen(false)}>
              返回工作台
            </button>
          </div>
        </div>

        <div className="sp-card gold">
          <div className="sp-card-head">
            <div>
              <span className="sp-card-title">① 选择调度策略 &amp; 直接配置三层岗位模型</span>
              <div className="panel-sub">
                {STRATEGY_HINTS[pool.strategy]}。点「⚡ 一键自动配置」或任意策略按钮，系统会按可用性、实测结果与跨家族隔离自动为 6 个岗位分配模型并保存；也可点击岗位胶囊或下拉单独指定。
              </div>
            </div>
            <div className="panel-actions">
              <button
                id="mp-auto-config"
                type="button"
                className={`studio-btn${needsAutoConfig ? " primary" : " gold-outline"}`}
                title="按当前策略自动为三层 6 个岗位挑选可用模型（优先已实测通过、跨家族隔离、岗位不重复）并立即保存"
                disabled={anyBusy || !usableEntries.length}
                onClick={() => void handleAutoConfig()}
              >
                {autoConfigBusy ? "自动配置中…" : "⚡ 一键自动配置"}
              </button>
              {(Object.keys(STRATEGY_LABELS) as RoutingStrategy[]).map((st) => (
                <button
                  key={st}
                  type="button"
                  className={`studio-btn${pool.strategy === st ? " gold-outline" : ""}`}
                  title={STRATEGY_HINTS[st]}
                  disabled={anyBusy}
                  onClick={() => void handleStrategyClick(st)}
                >
                  {STRATEGY_LABELS[st]}
                </button>
              ))}
            </div>
          </div>

          {needsAutoConfig && (
            <div className="warn-banner">
              ⚠ 当前有 {unusableSlotCount} 个岗位绑定了不可用、未入池或实测失败的模型（例如默认云端模型缺少环境变量密钥）。
              {usableEntries.length > 0
                ? "点击「⚡ 一键自动配置」即可按当前策略立即分配可用模型并保存。"
                : "请先点击右上角「↻ 刷新扫描」发现本机可用模型，再点「⚡ 一键自动配置」。"}
            </div>
          )}
          {!needsAutoConfig && usableEntries.length === 0 && (
            <div className="warn-banner">
              当前没有可用模型（已入池且具备密钥/本地可用、最近实测未失败）。请先点击「↻ 刷新扫描」或对模型执行「测通」。
            </div>
          )}

          {pool.strategy === "single_model" && (
            <div className="single-model-bar is-active">
              <span className="single-model-label">🎯 指定单模型一键全托管：</span>
              <select
                id="mp-single-select"
                className="sp-select"
                disabled={!pool.entries.length || anyBusy}
                value={activeSingleId}
                onChange={(e) => setSingleId(e.target.value)}
              >
                {usableEntries.length || activeSingleId ? (
                  <>
                    {activeSingleId && !usableEntries.some((e) => e.model_id === activeSingleId) && (
                      <option value={activeSingleId}>
                        {pool.entries.find((e) => e.model_id === activeSingleId)?.display_name || activeSingleId}
                        （当前绑定 · 不可用）
                      </option>
                    )}
                    {[...usableEntries]
                      .sort((a, b) => b.quality_tier + b.speed_tier - (a.quality_tier + a.speed_tier))
                      .map((m) => (
                        <option key={m.model_id} value={m.model_id}>
                          {m.display_name || m.model_id} · {isCliEntry(m) ? "本地 CLI" : sourceLabelOf(m)}
                        </option>
                      ))}
                  </>
                ) : (
                  <option value="">暂无可用模型，请先刷新扫描 / 测通</option>
                )}
              </select>
              <button
                type="button"
                className="studio-btn primary btn-xs"
                disabled={!activeSingleId || anyBusy}
                onClick={() => void applySingleModel(activeSingleId)}
              >
                ⚡ 一键全员使用此模型（同步三层）
              </button>
            </div>
          )}

          {pool.strategy !== "single_model" && !pool.cross_family_isolated && (
            <div className="warn-banner">
              ⚠ {pool.cross_family_warning || "当前未开启跨家族独立审校隔离，建议为独立审校分配不同模型家族。"}
            </div>
          )}
          {pool.strategy === "single_model" && (
            <div className="warn-banner">
              ⚠ {pool.cross_family_warning || "当前为单模型接管模式，未开启跨家族独立审校隔离；审校与生产将由同一模型承担。"}
            </div>
          )}

          {scanNotes.length > 0 && (
            <div className="sp-card" style={{ padding: "10px 12px", boxShadow: "none" }}>
              <div className="sp-card-head">
                <span className="panel-sub" style={{ margin: 0 }}>
                  最近一次扫描：{scanNotes.slice(0, 3).join(" · ")}
                  {scanNotes.length > 3 ? ` 等 ${scanNotes.length} 条` : ""}
                </span>
                <button type="button" className="studio-btn btn-xs" onClick={() => setScanNotes([])}>
                  收起
                </button>
              </div>
            </div>
          )}

          <div className="rec-scroll-box">
            {SLOT_GROUPS.map((group) => (
              <div key={group.layer} className="rec-group">
                <div className="rec-group-title">{group.title}</div>
                {group.slots.map((slot) => {
                  const boundId = pool.slots[slot] || "";
                  const boundEntry = pool.entries.find((e) => e.model_id === boundId);
                  const cands = candidatesForSlot(slot);
                  const selectable = [...usableEntries].sort(
                    (a, b) =>
                      b.quality_tier + b.speed_tier - (a.quality_tier + a.speed_tier) ||
                      b.speed_tier - a.speed_tier
                  );
                  const boundUsable = Boolean(boundEntry && isEntryUsable(boundEntry));
                  return (
                    <div key={slot} className="rec-row">
                      <div>
                        <div className="rec-role-name">{SLOT_LABELS[slot]}</div>
                        <div className="rec-reason">
                          {SLOT_DESCRIPTIONS[slot]}
                          {boundEntry
                            ? ` · 当前绑定：${boundEntry.display_name || boundEntry.model_id}（${bindingStateText(boundEntry)}）`
                            : " · 尚未绑定模型（请点击一键自动配置）"}
                        </div>
                      </div>
                      <div className="rec-candidates">
                        {cands.length === 0 ? (
                          <span className="chip">暂无可推荐本地模型</span>
                        ) : (
                          cands.map((c, ci) => (
                            <button
                              key={c.model_id}
                              type="button"
                              className={`rec-cand-btn${boundId === c.model_id ? " active" : ""}`}
                              title={`${sourceLabelOf(c)} · 家族 ${c.family}${c.last_probe_ok === true ? " · 已实测通过" : c.last_probe_ok === false ? " · 实测失败" : " · 未测"}`}
                              onClick={() => void handleChangeSlot(slot, c.model_id)}
                            >
                              {ci === 0 ? "★ " : ""}
                              {c.display_name || c.model_id}
                              {isCliEntry(c) ? " [CLI]" : ""}
                            </button>
                          ))
                        )}
                      </div>
                      <select
                        className="sp-select"
                        value={boundId}
                        onChange={(e) => void handleChangeSlot(slot, e.target.value)}
                      >
                        {!boundId && <option value="">未绑定（请点击「⚡ 一键自动配置」）</option>}
                        {boundId && !boundEntry && (
                          <option value={boundId}>当前绑定：{boundId}（模型已不存在，不可用）</option>
                        )}
                        {boundEntry && !boundUsable && (
                          <option value={boundEntry.model_id}>
                            {compactModelName(boundEntry)} · {boundEntry.key_present === false ? "缺密钥" : boundEntry.last_probe_ok === false ? "实测失败" : "未入池"}
                          </option>
                        )}
                        {selectable.map((m) => (
                          <option key={m.model_id} value={m.model_id}>
                            {compactModelName(m)}
                            {isCliEntry(m) ? " [CLI]" : ""} ({sourceLabelOf(m)})
                            {m.last_probe_ok === true ? " · 已通" : ""}
                          </option>
                        ))}
                        {selectable.length === 0 && (
                          <option value="" disabled>暂无可用模型，请先刷新扫描或测通</option>
                        )}
                      </select>
                    </div>
                  );
                })}
              </div>
            ))}
          </div>
        </div>

        <div className="sp-card" id="mp-pool-card">
          <div className="sp-card-head">
            <div>
              <span className="sp-card-title">② 候选模型池（决定哪些模型可参与自动推荐与下拉选择）</span>
              <div className="panel-sub">
                勾选复选框即可加入/移出多模型候选池；点击「编辑 ▾」修改型号或环境变量名；点击「测通」执行一次真实连通检验。
              </div>
            </div>
            <div className="panel-actions">
              <button
                id="mp-probe-visible"
                type="button"
                className="studio-btn btn-xs gold-outline"
                disabled={!visibleEntries.length || anyBusy}
                onClick={() => void handleProbe(visibleEntries.map((e) => e.model_id), true)}
              >
                {batchProbing ? "实测中…" : "⚡ 测通当前列表"}
              </button>
              <button
                id="mp-keep-ok-only"
                type="button"
                className="studio-btn btn-xs"
                disabled={!failingEnabled.length || anyBusy}
                title={failingEnabled.length ? `停用 ${failingEnabled.length} 个实测失败的模型` : "暂无实测失败的已入池模型"}
                onClick={() => void handleDisableFailed()}
              >
                停用失败模型
              </button>
              <button
                type="button"
                className="studio-btn btn-xs"
                onClick={() => {
                  setNewEntry(makeNewEntry());
                  setFilterTab("manual");
                }}
              >
                + 手动添加模型
              </button>
              <button
                id="mp-enable-visible"
                type="button"
                className="studio-btn btn-xs"
                disabled={!visibleEntries.length || anyBusy}
                onClick={() => void handleVisibleEnabled(true)}
              >
                勾选当前列表
              </button>
              <button
                id="mp-disable-visible"
                type="button"
                className="studio-btn btn-xs"
                disabled={!visibleEntries.length || anyBusy}
                onClick={() => void handleVisibleEnabled(false)}
              >
                取消当前列表
              </button>
            </div>
          </div>

          <div className="pool-toolbar">
            <div className="layer-filter-tabs">
              {tabs.map((t) => (
                <button
                  key={t.id}
                  type="button"
                  className={`studio-btn btn-xs${filterTab === t.id ? " gold-outline" : ""}`}
                  onClick={() => setFilterTab(t.id)}
                >
                  {t.label} ({t.count})
                </button>
              ))}
            </div>
            <input
              id="mp-model-search"
              className="sp-input pool-search-input"
              value={search}
              placeholder={`搜索模型名 / 厂商 / 来源（共 ${pool.entries.length} 个）…`}
              onChange={(e) => setSearch(e.target.value)}
            />
          </div>

          <div className="model-list scrollable-pool">
            {newEntry && (
              <div className="model-row is-enabled">
                <div className="model-title-line">
                  <span className="status-dot ok" />
                  <strong>新建手动模型</strong>
                  <span className="chip gold">未保存</span>
                </div>
                <div className="edit-grid">
                  <input
                    className="sp-input mono"
                    value={newEntry.model_id}
                    placeholder="唯一标识 model_id *"
                    onChange={(e) => setNewEntry({ ...newEntry, model_id: e.target.value })}
                  />
                  <EntryEditor draft={newEntry} onChange={setNewEntry} />
                  <button type="button" className="studio-btn primary btn-xs" onClick={() => void handleSaveNewEntry()}>
                    保存新模型
                  </button>
                  <button type="button" className="studio-btn btn-xs" onClick={() => setNewEntry(null)}>
                    取消
                  </button>
                </div>
              </div>
            )}

            {visibleEntries.length === 0 ? (
              <div className="warn-banner">
                {pool.entries.length
                  ? "当前筛选条件下没有匹配的模型。可以清空搜索词，或切换到「全部」查看并勾选本机已发现模型。"
                  : "本机当前未扫描到任何模型。请点击右上角「↻ 刷新扫描」，或点击「+ 手动添加模型」。"}
              </div>
            ) : (
              visibleEntries.map((entry) => {
                const local = probeResults[entry.model_id];
                const isProbing = probingIds.has(entry.model_id);
                const expandedNow = Boolean(expanded[entry.model_id]);
                const draft = drafts[entry.model_id] || entry;
                const isCurrentSingle =
                  pool.strategy === "single_model" && pool.slots.architect === entry.model_id;
                const cli = isCliEntry(entry);
                const inlineError =
                  local && !local.ok
                    ? `✕ ${local.message || "连通失败"}`
                    : !local && entry.last_probe_ok === false && entry.last_probe_error
                    ? `上次实测失败：${entry.last_probe_error}`
                    : "";
                return (
                  <div
                    key={entry.model_id}
                    className={`model-row ${entry.enabled ? "is-enabled" : "is-unchecked"}${isCurrentSingle ? " is-single-target" : ""}`}
                  >
                    <div className="model-row-main">
                      <label className="model-row-left model-toggle-hit" title={entry.enabled ? "点击移出自动推荐候选池" : "点击勾选加入多模型候选池"}>
                        <input
                          type="checkbox"
                          checked={entry.enabled}
                          disabled={anyBusy}
                          onChange={(e) => void handleToggleEnabled(entry, e.target.checked)}
                        />
                        <div style={{ minWidth: 0 }}>
                          <div className="model-title-line">
                            <span className={`status-dot ${entry.enabled ? "ok" : "muted"}`} />
                            <strong>{entry.display_name || entry.model_name || entry.model_id}</strong>
                            <span className={`chip${entry.enabled ? " ok" : ""}`}>{entry.enabled ? "已入池" : "未勾选"}</span>
                            {probeChip(entry, local)}
                            <span className={`chip ${cli ? "cli" : "gold"}`}>{sourceLabelOf(entry)}</span>
                            <span className="chip">{entry.family || "自定义"}</span>
                            {entry.origin === "manual" && <span className="chip">手动</span>}
                            {cli && <span className="chip cli">本地 CLI</span>}
                            {isCurrentSingle && <span className="chip gold">★ 当前单模型</span>}
                          </div>
                          <div className="model-sub-line">
                            <code>{cli ? entry.cli_command || entry.model_name : entry.model_name || entry.model_id}</code>
                            {!cli && entry.base_url && <code>{entry.base_url}</code>}
                            {entry.capabilities.slice(0, 3).map((cap) => (
                              <span key={cap} className="chip">{SLOT_LABELS[cap]}</span>
                            ))}
                          </div>
                        </div>
                      </label>
                      <div className="panel-actions">
                        <button
                          type="button"
                          className="studio-btn btn-xs"
                          disabled={isProbing || batchProbing}
                          onClick={() => void handleProbe([entry.model_id], false)}
                        >
                          {isProbing ? "测通中…" : "测通"}
                        </button>
                        <button
                          type="button"
                          className="studio-btn btn-xs"
                          onClick={() =>
                            setExpanded((prev) => ({ ...prev, [entry.model_id]: !prev[entry.model_id] }))
                          }
                        >
                          {expandedNow ? "收起 ▴" : "编辑 ▾"}
                        </button>
                        <button
                          type="button"
                          className={`studio-btn btn-xs${isCurrentSingle ? " gold-outline" : ""}`}
                          disabled={anyBusy}
                          title="将三层全部岗位切换为仅使用此单一模型并立即保存"
                          onClick={() => void applySingleModel(entry.model_id)}
                        >
                          {isCurrentSingle ? "✓ 全局单模型" : "设为单模型"}
                        </button>
                      </div>
                    </div>

                    {local && (
                      <div style={{ fontSize: 11.5, color: local.ok ? "var(--ok)" : "#f0b3a6" }}>
                        {local.ok
                          ? `✓ 连通正常（${(local.latency_ms / 1000).toFixed(2)}s）${local.message ? ` · ${local.message}` : ""}`
                          : `✕ ${local.message || "连通失败"}`}
                      </div>
                    )}
                    {!local && inlineError && (
                      <div style={{ fontSize: 11.5, color: "#f0b3a6" }}>{inlineError}</div>
                    )}

                    {expandedNow && (
                      <div className="edit-grid">
                        <EntryEditor
                          draft={draft}
                          onChange={(next) =>
                            setDrafts((prev) => ({ ...prev, [entry.model_id]: next }))
                          }
                        />
                        <button
                          type="button"
                          className="studio-btn primary btn-xs"
                          onClick={() => void handleSaveDraft(entry.model_id)}
                        >
                          保存修改
                        </button>
                        <button
                          type="button"
                          className="studio-btn btn-xs"
                          onClick={() => {
                            setDrafts((prev) => {
                              const next = { ...prev };
                              delete next[entry.model_id];
                              return next;
                            });
                            setExpanded((prev) => ({ ...prev, [entry.model_id]: false }));
                          }}
                        >
                          取消修改
                        </button>
                        <button
                          type="button"
                          className="studio-btn btn-xs danger-outline"
                          onClick={() => void handleDeleteEntry(entry)}
                        >
                          移出模型池
                        </button>
                      </div>
                    )}
                  </div>
                );
              })
            )}
          </div>
        </div>

        <div className="sp-card">
          <div className="sp-card-head">
            <span className="sp-card-title">
              ③ 本机模型来源与扫描设置（{enabledEntries.length} 可用对话模型 · 其中 {enabledEntries.filter(isCliEntry).length} 个本地 CLI · 上次扫描：{formatScanTime(pool.last_scanned_at)}）
            </span>
            <div className="sp-inline-form">
              <input
                id="mp-custom-ep"
                className="sp-input"
                value={customInput}
                placeholder="添加自定义本地反代地址，如 http://127.0.0.1:8045/v1"
                onChange={(e) => setCustomInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === "Enter") handleAddEndpoint();
                }}
              />
              <button type="button" className="studio-btn btn-xs" disabled={anyBusy || !customInput.trim()} onClick={handleAddEndpoint}>
                添加并扫描
              </button>
            </div>
          </div>

          {sourceList.length === 0 ? (
            <div className="warn-banner">
              还没有扫描来源记录。点击右上角「↻ 刷新扫描」探测本机 Magpie（3425 / 8045）、Ollama、LM Studio 与本地 CLI。
            </div>
          ) : (
            <div className="source-grid">
              {sourceList.map((src) => {
                const online = src.online;
                const countLabel =
                  src.kind === "cli"
                    ? online
                      ? "已安装 · 可直连"
                      : "未安装"
                    : online
                    ? `运行中 · ${src.model_count} 个模型`
                    : "未启动 / 不可达";
                return (
                  <div key={src.source_id} className={`source-pill${online ? " online" : ""}`}>
                    <div className="source-pill-top">
                      <span className="source-name">
                        <span className={`status-dot ${online ? "ok" : "muted"}`} />
                        {src.name}
                      </span>
                      <span className={`chip${online ? (src.kind === "cli" ? " cli" : " ok") : ""}`}>{countLabel}</span>
                    </div>
                    <div className="source-meta" title={src.endpoint || src.detail}>
                      {src.endpoint || src.detail || (online ? "就绪" : "未开启")}
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          <div className="filter-toggle-bar">
            <span className="panel-sub" style={{ margin: 0 }}>
              扫描来源（完整扫描本机可用模型，不设白名单限制）：
            </span>
            <label className="filter-toggle-item">
              <input
                type="checkbox"
                checked={allowCli}
                disabled={anyBusy}
                onChange={(e) => {
                  setAllowCli(e.target.checked);
                  void handleScan({ cli: e.target.checked });
                }}
              />{" "}
              包含本地 CLI（agy / claude / codex / gemini）
            </label>
            <label className="filter-toggle-item">
              <input
                type="checkbox"
                checked={allowLocal}
                disabled={anyBusy}
                onChange={(e) => {
                  setAllowLocal(e.target.checked);
                  void handleScan({ local: e.target.checked });
                }}
              />{" "}
              包含 Ollama / LM Studio / 本地网关
            </label>
          </div>

          {pendingEndpoints.length > 0 && (
            <div style={{ display: "flex", gap: 6, flexWrap: "wrap", alignItems: "center" }}>
              <span className="panel-sub" style={{ margin: 0 }}>已登记自定义网关：</span>
              {pendingEndpoints.map((ep) => (
                <span key={ep} className="chip">
                  {ep}{" "}
                  <button
                    type="button"
                    title="移除并重新扫描"
                    style={{ background: "none", border: 0, color: "var(--text-muted)", cursor: "pointer" }}
                    onClick={() => handleRemoveEndpoint(ep)}
                  >
                    ×
                  </button>
                </span>
              ))}
            </div>
          )}
        </div>

        <div className="sp-card">
          <div className="sp-card-head">
            <div>
              <span className="sp-card-title">④ 滚动耗时与一次通过率（自动回灌 L2 真实时间成本排期）</span>
              <div className="panel-sub">
                仅在真实任务调用后产生统计；切模、纠偏与首轮通过率都会计入。
              </div>
            </div>
            <button type="button" className="studio-btn btn-xs" onClick={() => setShowStats((v) => !v)}>
              {showStats ? "收起 ▴" : `展开（${stats.length} 项）`}
            </button>
          </div>
          {showStats && (
            <div className="model-list">
              {stats.length === 0 ? (
                <div className="panel-sub">暂无滚动统计数据，运行真实任务后将自动回灌 L2 时间成本排期器。</div>
              ) : (
                stats.map((s) => (
                  <div key={`${s.model_id}:${s.slot}`} className="source-meta" style={{ display: "flex", gap: 12, flexWrap: "wrap" }}>
                    <code>{s.model_id}</code>
                    <span>{SLOT_LABELS[s.slot as CapabilitySlot] || s.slot}</span>
                    <span>调用 {s.total_calls} 次</span>
                    <span>一次通过率 {Math.round(s.first_pass_rate * 100)}%</span>
                    <span>平均 {s.avg_latency_sec.toFixed(1)}s</span>
                    {s.last_error && <span style={{ color: "#f0b3a6" }}>最近异常：{s.last_error}</span>}
                  </div>
                ))
              )}
            </div>
          )}
        </div>
      </div>
    </section>
  );
}

export const ModelCenterModal = ModelCenterPanel;
