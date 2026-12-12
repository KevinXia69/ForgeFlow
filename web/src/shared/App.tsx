import { useCallback, useEffect, useRef, useState } from "react";
import { showTopbar } from "@workbench/workbenchAppearance";
import type { WorkbenchView } from "./Sidebar";
import { lazyView } from "./LazyView";
import { browserSessionRetired, retireBrowserSession } from "./browserSession";
import { api, ApiError, bindWorkspace, getConfig, getRuns, openWorkspace, SESSION_CHANGE } from "./api";
import { useI18n } from "@workbench/i18n";
import { caseRoute, navigate, WorkspaceContext, type WorkspaceIdentity } from "@workbench/workspace";
import type { Config, RunSummary } from "@workbench/types";
import type { ModelProfile } from "./modelConfig";

const Sidebar = lazyView(() => import("./Sidebar").then(module => ({ default: module.Sidebar })));
const CasesView = lazyView(() => import("./CasesView").then(module => ({ default: module.CasesView })));
const HomeView = lazyView(() => import("./HomeView").then(module => ({ default: module.HomeView })));
const RunsView = lazyView(() => import("./RunsView").then(module => ({ default: module.RunsView })));
const SetupView = lazyView(() => import("./SetupView").then(module => ({ default: module.SetupView })));
const SettingsDialog = lazyView(() => import("@workbench/SettingsDialog").then(module => ({ default: module.SettingsDialog })));

export default function App() {
  const { t } = useI18n();
  const [config, setConfig] = useState<Config>({ deployment: "local", runner_enabled: false });
  const [identity, setIdentity] = useState<WorkspaceIdentity | null>(null);
  const [loading, setLoading] = useState(true);
  const [runs, setRuns] = useState<RunSummary[]>([]);
  const [runError, setRunError] = useState("");
  const [hash, setHash] = useState(location.hash);
  const [settings, setSettings] = useState<{ initialTab: "general" | "model"; initialProfile?: ModelProfile } | null>(null);
  const settingsReturnFocus = useRef<HTMLElement | null>(null);
  const openSettings = (initialTab: "general" | "model", initialProfile?: ModelProfile) => {
    settingsReturnFocus.current = document.activeElement instanceof HTMLElement ? document.activeElement : null;
    setSettings({ initialTab, initialProfile });
  };
  const closeSettings = () => {
    setSettings(null);
    requestAnimationFrame(() => { if (settingsReturnFocus.current?.isConnected) settingsReturnFocus.current.focus(); });
  };
  useEffect(() => {
    const update = () => setHash(location.hash);
    window.addEventListener("hashchange", update);
    return () => window.removeEventListener("hashchange", update);
  }, []);
  const params = new URLSearchParams(hash.slice(1));
  const caseId = params.get("case");
  const runId = params.get("run");
  const planId = Number(params.get("plan") || 0);
  // Start page by default; the other views keep their explicit routes.
  const view: WorkbenchView = params.has("setup")
    ? "setup"
    : runId || params.has("runs")
      ? "runs"
      : caseId || params.has("cases")
        ? "cases"
        : "knowledge";
  const caseChat = params.has("chat");
  const caseEvidence = params.has("evidence");
  useEffect(() => {
    const page = !identity ? t("app.title")
      : caseId ? t(caseChat ? "navigation.caseChat" : caseEvidence ? "navigation.caseEvidence" : "navigation.caseDetail", {
        id: caseId.replace(/[^a-zA-Z0-9_-]/g, "").slice(-12),
      })
      : t(view === "cases" ? "v9.title" : view === "setup" ? "app.topbarSetup"
        : view === "runs" ? "app.topbarEvidence" : "home.title");
    document.title = `${page} · ${t("app.title")}`;
  }, [identity, view, caseId, caseChat, caseEvidence, t]);
  const loadRuns = useCallback(async () => {
    try { setRuns(await getRuns()); setRunError(""); }
    catch (error) { setRunError(error instanceof Error ? error.message : "unavailable"); }
  }, []);
  const authGeneration = useRef(0);
  const open = useCallback(async () => {
    const generation = ++authGeneration.current;
    try {
      const [me, cfg] = await Promise.all([openWorkspace(), getConfig()]);
      if (generation !== authGeneration.current) return;
      if (!me?.scope_id || !bindWorkspace(me.scope_id)) throw new Error("workspace_unavailable");
      setIdentity(me); setConfig(cfg);
    } catch { if (generation === authGeneration.current) setIdentity(null); }
    finally { if (generation === authGeneration.current) setLoading(false); }
  }, []);
  useEffect(() => { void open(); }, [open]);
  useEffect(() => {
    let live = true;
    // Reload retires pending callbacks, dialogs and scoped drafts together.
    const leave = () => {
      if (!live) return;
      live = false;
      retireBrowserSession(false);
      setLoading(true);
      window.history.replaceState(null, "", location.pathname + location.search);
      location.reload();
    };
    const verify = async () => {
      if (!identity) { await open(); return; }
      try {
        const me = await api<WorkspaceIdentity>("/api/auth/me");
        if (me.scope_id !== identity.scope_id) leave();
      } catch (error) { if (error instanceof ApiError && error.status === 401) leave(); }
    };
    const visible = () => { if (!document.hidden) void verify(); };
    const changed = (event: StorageEvent) => {
      if (event.key !== SESSION_CHANGE) return;
      if (identity) leave();
      else void verify();
    };
    window.addEventListener(SESSION_CHANGE, leave);
    window.addEventListener("storage", changed);
    window.addEventListener("focus", visible);
    window.addEventListener("pageshow", visible);
    document.addEventListener("visibilitychange", visible);
    // Another tab can open the workspace before React subscribes to session
    // changes. A retired document must reload to bind that new workspace.
    if (browserSessionRetired()) leave();
    return () => {
      live = false;
      window.removeEventListener(SESSION_CHANGE, leave);
      window.removeEventListener("storage", changed);
      window.removeEventListener("focus", visible);
      window.removeEventListener("pageshow", visible);
      document.removeEventListener("visibilitychange", visible);
    };
  }, [identity, open]);
  useEffect(() => { if (identity) void loadRuns(); }, [identity, loadRuns]);
  if (loading) return <div className="loading">{t("app.loading")}</div>;
  if (!identity) return <main className="loading"><section>
    <p role="alert">{t("app.workspaceUnavailable")}</p>
    <button type="button" className="secondary" onClick={() => { setLoading(true); void open(); }}>{t("navigation.retry")}</button>
  </section></main>;
  const switchView = (next: WorkbenchView) => navigate(next === "cases" ? "#cases" : next === "runs" ? "#runs" : next === "setup" ? "#setup" : "#home");
  return <WorkspaceContext.Provider value={identity}>
    <div className="app">
      <Sidebar runs={runs} view={view} onView={switchView} workbenches={config.workbenches}
        onOpenRun={(id) => navigate(`#run=${encodeURIComponent(id)}`)}
        onOpenSettings={() => openSettings("general")} />
      <main className="workspace">
        {showTopbar && <header className="topbar">
          <span className="topbar-title"><span className="topbar-brand">ForgeFlow</span><span className="chev" aria-hidden="true">/</span>
            <span className="topbar-view">{t(view === "setup" ? "app.topbarSetup" : view === "cases" ? "app.topbarCases" : view === "runs" ? "app.topbarEvidence" : "app.topbarKnowledge")}</span></span>
        </header>}
        {config.deployment === "review" && <div className="review-banner">{t("app.reviewBanner")}</div>}
        <div className={`app-panel${view === "cases" ? " app-panel-workbench" : ""}`}>
          {view === "cases" ? <CasesView selectedId={caseId} chat={params.has("chat")} evidence={params.has("evidence")} impact={params.has("impact")}
            demo={params.has("demo")} initialView={params.get("view")} planId={planId || null}
            onSelectCase={(id) => navigate(id ? caseRoute(id) : "#cases")}
            onAskCase={(item) => navigate(caseRoute(item.case_id, "chat"))} />
            : view === "setup" ? <SetupView />
              : view === "runs" ? <RunsView runs={runs} config={config} selected={runId} error={runError}
              onSelect={(id) => navigate(`#run=${encodeURIComponent(id)}`)} onRefresh={() => void loadRuns()} /> : <HomeView onOpenModelSettings={(profile) => openSettings("model", profile)} />}
        </div>
      </main>
      {settings && <SettingsDialog {...settings} onClose={closeSettings} />}
    </div>
  </WorkspaceContext.Provider>;
}
