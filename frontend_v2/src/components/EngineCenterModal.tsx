import { useEffect, useState } from "react";
import { apiClient } from "../api/client";
import type { AssetPluginInfo, EngineCatalogItem } from "../api/types";
import { useWorkspace } from "../state/WorkspaceContext";

export function EngineCenterPanel({ topOffset = "var(--bar-height)" }: { topOffset?: string }) {
  const {
    engineCenterOpen,
    setEngineCenterOpen,
    runAction,
    reportError,
    pushToast,
    setEngineCount,
    setActiveEngineLabel,
  } = useWorkspace();

  const [engines, setEngines] = useState<EngineCatalogItem[]>([]);
  const [assetPlugins, setAssetPlugins] = useState<AssetPluginInfo[]>([]);
  const [loading, setLoading] = useState(false);
  const [busy, setBusy] = useState(false);
  const [scaffoldOpen, setScaffoldOpen] = useState(false);
  const [scaffoldId, setScaffoldId] = useState("");
  const [scaffoldName, setScaffoldName] = useState("");
  const [scaffoldLang, setScaffoldLang] = useState("javascript");
  const [scaffoldPlatform, setScaffoldPlatform] = useState("web");

  const applyEngines = (list: EngineCatalogItem[]) => {
    setEngines(list);
    setEngineCount(list.length);
    const first = list[0];
    if (first) {
      const id = first.manifest.plugin_id;
      setActiveEngineLabel(
        id.includes("godot") ? "Godot" : id.includes("html5") || id.includes("web") ? "Web" : first.manifest.display_name.slice(0, 6)
      );
    }
  };

  useEffect(() => {
    if (!engineCenterOpen) return;
    let cancelled = false;
    setLoading(true);
    apiClient
      .listEngines()
      .then((res) => {
        if (cancelled) return;
        applyEngines(res.engines);
        setAssetPlugins(res.asset_plugins);
      })
      .catch((err) => {
        if (!cancelled) reportError(err, "加载引擎插件失败");
      })
      .finally(() => {
        if (!cancelled) setLoading(false);
      });
    return () => {
      cancelled = true;
    };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [engineCenterOpen]);

  if (!engineCenterOpen) return null;

  const handleReload = async () => {
    setBusy(true);
    try {
      const res = await runAction(() => apiClient.reloadEngines(), "热刷新引擎插件失败");
      if (res) {
        applyEngines(res.engines);
        setAssetPlugins(res.asset_plugins);
        pushToast(`插件扫描完成：当前共 ${res.engines.length} 个引擎插件`, "ok");
      }
    } finally {
      setBusy(false);
    }
  };

  const handleDetect = async (pluginId: string) => {
    const detection = await runAction(() => apiClient.detectEngine(pluginId), "探测引擎环境失败");
    if (detection) {
      setEngines((prev) =>
        prev.map((item) =>
          item.manifest.plugin_id === pluginId ? { ...item, detection } : item
        )
      );
      if (detection.ready) {
        pushToast(`${pluginId} 环境探测完成：已就绪`, "ok");
      } else {
        pushToast(`${pluginId}：${detection.issues.join("；") || "存在未就绪项"}`, "warn");
      }
    }
  };

  const handleScaffold = async (e: React.FormEvent) => {
    e.preventDefault();
    const pid = scaffoldId.trim();
    if (!pid) {
      pushToast("请先填写插件 ID（如 my_engine）", "err");
      return;
    }
    setBusy(true);
    try {
      const res = await runAction(
        () =>
          apiClient.scaffoldEngine({
            plugin_id: pid,
            display_name: scaffoldName.trim() || pid,
            language: scaffoldLang.trim() || "javascript",
            platform: scaffoldPlatform.trim() || "web",
          }),
        "生成外部插件脚手架失败"
      );
      if (res) {
        applyEngines(res.engines);
        setScaffoldOpen(false);
        setScaffoldId("");
        setScaffoldName("");
        pushToast(`已生成并热加载插件 ${res.plugin_id}（${res.files_created.length} 个文件）`, "ok");
      }
    } finally {
      setBusy(false);
    }
  };

  return (
    <section id="panel-plugins" className="studio-panel" style={{ top: topOffset }} aria-label="游戏引擎插件中心">
      <div className="panel-inner">
        <div className="panel-header">
          <div>
            <h2>游戏引擎插件模块（可扩展热插拔架构）</h2>
            <p className="panel-sub">
              引擎插件是<strong>执行层的引擎适配器</strong>。Godot 4 插件须经用户自行安装并启用的 Godot AI MCP 插件才能控制 Godot 编辑器；<strong>本平台不代装、不代配 MCP</strong>，未连接时会如实显示为不可操作。其他开发者将插件放入 <code>plugins/engines/&lt;plugin-id&gt;/</code>（含 <code>plugin.yaml</code> 与 <code>plugin.py</code>），点击「刷新扫描插件」即可热接入。
            </p>
          </div>
          <div className="panel-actions">
            <button type="button" className="studio-btn" id="ep-reload" disabled={busy} onClick={() => void handleReload()}>
              {busy ? "处理中…" : "↻ 刷新扫描插件"}
            </button>
            <button type="button" className="studio-btn gold-outline" id="ep-toggle-scaffold" onClick={() => setScaffoldOpen((v) => !v)}>
              + 生成插件脚手架
            </button>
            <button type="button" className="studio-btn" id="ep-close" onClick={() => setEngineCenterOpen(false)}>
              返回工作台
            </button>
          </div>
        </div>

        {scaffoldOpen && (
          <form className="sp-card gold" onSubmit={handleScaffold}>
            <div className="sp-card-head">
              <span className="sp-card-title">生成外部游戏引擎插件脚手架（写入 plugins/engines/&lt;plugin_id&gt;/）</span>
              <button type="button" className="studio-btn btn-xs" onClick={() => setScaffoldOpen(false)}>
                收起
              </button>
            </div>
            <div className="scaffold-grid">
              <div className="scaffold-field">
                <label>插件 ID（小写字母/数字/下划线/连字符）</label>
                <input
                  id="sc-id"
                  className="sp-input"
                  placeholder="例如 my_2d_engine"
                  value={scaffoldId}
                  onChange={(e) => setScaffoldId(e.target.value)}
                />
              </div>
              <div className="scaffold-field">
                <label>显示名称</label>
                <input
                  id="sc-name"
                  className="sp-input"
                  placeholder="例如 My Engine 2D"
                  value={scaffoldName}
                  onChange={(e) => setScaffoldName(e.target.value)}
                />
              </div>
              <div className="scaffold-field">
                <label>开发语言</label>
                <input
                  id="sc-lang"
                  className="sp-input"
                  value={scaffoldLang}
                  onChange={(e) => setScaffoldLang(e.target.value)}
                />
              </div>
              <div className="scaffold-field">
                <label>默认目标平台</label>
                <input
                  id="sc-platform"
                  className="sp-input"
                  value={scaffoldPlatform}
                  onChange={(e) => setScaffoldPlatform(e.target.value)}
                />
              </div>
            </div>
            <div className="panel-actions" style={{ justifyContent: "flex-end" }}>
              <button type="submit" className="studio-btn primary" disabled={busy}>
                生成插件目录并立即热加载
              </button>
            </div>
          </form>
        )}

        <div className="sp-card">
          <div className="sp-card-head">
            <span className="sp-card-title">已注册游戏引擎插件（{engines.length}）</span>
            <span className="panel-sub" style={{ margin: 0 }}>
              热发现目录：<code>plugins/engines/</code> · 当前由单后端统一托管
            </span>
          </div>
          {loading ? (
            <p className="panel-sub">正在扫描游戏引擎插件与本机引擎工具链…</p>
          ) : engines.length === 0 ? (
            <div className="warn-banner">暂未发现任何已注册的引擎插件。请检查后端插件目录，或生成一个外部插件脚手架。</div>
          ) : (
            <div className="plugin-grid">
              {engines.map(({ manifest, detection }) => {
                const mcpRequired = manifest.requires_mcp;
                const sourceChip = manifest.source === "builtin" ? "ok" : "cli";
                return (
                  <article key={manifest.plugin_id} className="plugin-card">
                    <div className="sp-card-head">
                      <div>
                        <div className="sp-card-title">{manifest.display_name}</div>
                        <div className="panel-sub" style={{ fontFamily: "var(--font-mono)" }}>
                          {manifest.plugin_id} · {manifest.source === "builtin" ? "内置参考" : "外部插件"}
                        </div>
                      </div>
                      <div style={{ display: "flex", gap: 6, alignItems: "center" }}>
                        <span className={`chip ${sourceChip}`}>{manifest.source === "builtin" ? "内置参考" : "外部插件"}</span>
                        <span className={`chip ${detection.ready ? "ok" : "bad"}`}>{detection.ready ? "环境就绪" : "待检查"}</span>
                      </div>
                    </div>
                    <p style={{ fontSize: 12.5, color: "var(--text-sub)", lineHeight: 1.55 }}>{manifest.description || "无描述"}</p>
                    <div className="plugin-meta-line">
                      <span className="chip">平台: {manifest.platform}</span>
                      <span className="chip">语言: {manifest.language}</span>
                      <span className="chip">渲染: {manifest.renderer}</span>
                      {manifest.supported_assets.map((asset) => (
                        <span key={asset} className="chip">{asset}</span>
                      ))}
                      {!mcpRequired && <span className="chip ok">支持无头运行硬门</span>}
                      {mcpRequired && <span className="chip">经 Godot AI MCP 控制</span>}
                      {mcpRequired && <span className="chip">不代装 MCP</span>}
                    </div>

                    <div className="plugin-env-box">
                      <span className={`status-dot ${detection.ready ? "ok" : "warn"}`} />
                      <strong>{manifest.display_name}</strong>：
                      {detection.cli_found
                        ? `已检测到本机工具链 ${detection.cli_version ? `(${detection.cli_version})` : ""}${detection.cli_path ? ` · ${detection.cli_path}` : ""}`
                        : detection.headless_browser_found
                        ? `已检测到无头浏览器 · ${detection.headless_browser_path}`
                        : detection.issues.join("；") || "未检测到本机 CLI（仍可使用 0-Token 模板与资产脚手架）"}
                    </div>

                    {mcpRequired && (
                      <div className="plugin-env-box">
                        <span className={`status-dot ${detection.mcp_connected ? "ok" : "warn"}`} />
                        <strong>Godot AI MCP 插件（必需）</strong>：
                        {detection.mcp_connected
                          ? "已连接 Godot 编辑器，可通过 MCP 控制 Godot"
                          : detection.mcp_note || "未连接（请自行在 Godot 编辑器中安装并启用 Godot AI 插件）"}
                        <div style={{ marginTop: 4, color: "var(--text-sub)", fontSize: 12, lineHeight: 1.5 }}>
                          本平台不会代为安装、启用或配置 MCP；未连接时 Godot 插件会如实标记为未就绪。
                        </div>
                      </div>
                    )}

                    {detection.issues.length > 0 && !mcpRequired && (
                      <div className="warn-banner" style={{ fontSize: 12 }}>⚠ {detection.issues.join("；")}</div>
                    )}
                    {detection.issues.length > 0 && mcpRequired && (
                      <div className="panel-sub" style={{ margin: 0 }}>提示：{detection.issues.join("；")}</div>
                    )}

                    <div className="panel-actions" style={{ justifyContent: "flex-end" }}>
                      <button type="button" className="studio-btn btn-xs gold-outline" onClick={() => void handleDetect(manifest.plugin_id)}>
                        实时探测环境
                      </button>
                    </div>
                  </article>
                );
              })}
            </div>
          )}
        </div>

        <div className="sp-card">
          <div className="sp-card-head">
            <span className="sp-card-title">资产插件与扩展位（{assetPlugins.length}）</span>
            <span className="panel-sub" style={{ margin: 0 }}>
              美术优先 SVG 矢量 · 音频 0-Token WAV 波形合成 · 生图能力预留 image_gen 槽位
            </span>
          </div>
          <div className="source-grid">
            {assetPlugins.map((ap) => (
              <div key={ap.plugin_id} className="source-pill">
                <div className="source-pill-top">
                  <span className="source-name">{ap.display_name}</span>
                  <span className={`chip ${ap.enabled ? "ok" : ""}`}>{ap.enabled ? "已启用" : "预留停用"}</span>
                </div>
                <div className="source-meta" style={{ whiteSpace: "normal" }}>{ap.description}</div>
                <div className="source-meta">{ap.plugin_id} · {ap.kind}</div>
              </div>
            ))}
          </div>
        </div>
      </div>
    </section>
  );
}

export const EngineCenterModal = EngineCenterPanel;
