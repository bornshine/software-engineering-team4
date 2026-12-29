import { LiveRoom } from "../components/LiveRoom";
import { NewProjectHero } from "../components/NewProjectHero";
import { StudioLiveStrip } from "../components/StudioLiveStrip";
import { TopBar } from "../components/TopBar";
import { useWorkspace } from "../state/WorkspaceContext";
import { L1View } from "./L1View";
import { L2View } from "./L2View";
import { L3View } from "./L3View";

export function WorkbenchView() {
  const {
    projectsLoaded,
    selectedProjectId,
    activeLayer,
  } = useWorkspace();

  return (
    <div className="studio-shell">
      <TopBar />
      <StudioLiveStrip />

      <main className="studio-stage">
        {!projectsLoaded ? (
          <div className="layer-frame active legacy-l2 in-studio">
            <div className="app-shell">
              <section className="l2-empty-card" role="status">
                <span className="l2-empty-badge">正在连接</span>
                <h2 className="l2-empty-title">正在读取项目列表与实时状态…</h2>
                <p className="l2-empty-desc">单后端 /api/v1 与单项目 SSE 正在握手，请稍候。</p>
              </section>
            </div>
          </div>
        ) : !selectedProjectId ? (
          <div className="layer-frame active legacy-l1 in-studio" key="new-project">
            <NewProjectHero />
          </div>
        ) : activeLayer === "l1" ? (
          <div className="layer-frame active legacy-l1 in-studio" key="l1">
            <L1View />
          </div>
        ) : activeLayer === "l2" ? (
          <div className="layer-frame active legacy-l2 in-studio" key="l2">
            <L2View />
          </div>
        ) : (
          <div className="layer-frame active legacy-l2 in-studio" key="l3">
            <L3View />
          </div>
        )}
      </main>

      <LiveRoom />
    </div>
  );
}
