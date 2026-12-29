import { useCallback, useEffect, useState } from "react";
import { AttentionModal } from "./components/AttentionModal";
import { CreateProjectModal } from "./components/CreateProjectModal";
import { EngineCenterPanel } from "./components/EngineCenterModal";
import { ModelCenterPanel } from "./components/ModelCenterModal";
import { WorkspaceProvider, useWorkspace } from "./state/WorkspaceContext";
import "./styles/theme.css";
import "./styles/legacy/studio.css";
import "./styles/legacy/l1.css";
import "./styles/legacy/l2.css";
import "./styles/legacy/arch.css";
import "./styles/legacy/screen.css";
import "./styles/app.css";
import { ArchitectureView } from "./views/ArchitectureView";
import { ScreenView } from "./views/ScreenView";
import { WorkbenchView } from "./views/WorkbenchView";

function ToastLayer() {
  const { toasts, dismissToast } = useWorkspace();
  return (
    <div id="studio-toast-root" className="studio-toast-root">
      {toasts.map((t) => (
        <div
          key={t.id}
          className={`studio-toast${t.kind === "err" ? " err" : t.kind === "warn" ? " warn" : ""}`}
          onClick={() => dismissToast(t.id)}
          title="点击关闭"
        >
          {t.message}
        </div>
      ))}
    </div>
  );
}

function normalizeRoute(pathname: string): string {
  const cleaned = pathname.replace(/\/+$/, "") || "/";
  if (cleaned === "/architecture") return "/architecture";
  if (cleaned === "/screen") return "/screen";
  return "/";
}

function AppRouter() {
  const [route, setRoute] = useState<string>(() =>
    normalizeRoute(window.location.pathname)
  );

  useEffect(() => {
    const onPopState = () => {
      setRoute(normalizeRoute(window.location.pathname));
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  const navigate = useCallback((path: string) => {
    const target = normalizeRoute(path);
    const search = window.location.search;
    if (window.location.pathname !== target) {
      window.history.pushState({}, "", `${target}${search}`);
    }
    setRoute(target);
  }, []);

  const panelTop = route === "/" ? "var(--bar-height)" : "0px";

  return (
    <>
      {route === "/architecture" ? (
        <ArchitectureView onNavigate={navigate} />
      ) : route === "/screen" ? (
        <ScreenView onNavigate={navigate} />
      ) : (
        <WorkbenchView />
      )}

      {route === "/" && <AttentionModal />}
      <CreateProjectModal />
      <ModelCenterPanel topOffset={panelTop} />
      <EngineCenterPanel topOffset={panelTop} />
      <ToastLayer />
    </>
  );
}

export default function App() {
  return (
    <WorkspaceProvider>
      <AppRouter />
    </WorkspaceProvider>
  );
}
