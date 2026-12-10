import React, { useCallback, useEffect, useState } from 'react';
import { api } from './api';
import DesignTab from './components/DesignTab';
import MappingTab from './components/MappingTab';
import VerificationTab from './components/VerificationTab';
import LayoutTab from './components/LayoutTab';
import AIAssistantDrawer from './components/AIAssistantDrawer';

const TABS = [
  { id: 'design', label: 'Design' },
  { id: 'mapping', label: 'Mapping' },
  { id: 'verification', label: 'Verification & Synthesis' },
  { id: 'layout', label: 'Layout' }
];

export default function App() {
  const [tab, setTab] = useState('design');
  const [state, setState] = useState(null);
  const [files, setFiles] = useState({ benchmarks: [], sdc_files: [], mk_files: [], platforms: [] });
  const [activeJob, setActiveJob] = useState(null);
  const [aiOpen, setAiOpen] = useState(false);
  const [toast, setToast] = useState(null);

  const notify = useCallback((text, isError = false) => {
    setToast({ text, isError });
    window.clearTimeout(window.__cgraToastTimer);
    window.__cgraToastTimer = window.setTimeout(() => setToast(null), 4000);
  }, []);

  const refreshAll = useCallback(async () => {
    const [st, fl, jb] = await Promise.all([api.getState(), api.getFiles(), api.getJobsCurrent()]);
    setState(st);
    setFiles(fl);
    setActiveJob(jb.current || null);
  }, []);

  useEffect(() => {
    refreshAll().catch((e) => notify(e.message, true));
  }, [refreshAll, notify]);

  // Poll active job every 1.2s while running, then refresh state when finished
  useEffect(() => {
    if (!activeJob || activeJob.status !== 'running') return undefined;
    const timer = window.setInterval(async () => {
      try {
        const jb = await api.getJob(activeJob.id);
        setActiveJob(jb);
        if (jb.status !== 'running') {
          const st = await api.getState();
          setState(st);
          if (jb.status === 'completed') notify(`${jb.kind} completed (${jb.elapsed_s}s)`);
          else if (jb.status === 'failed') notify(jb.error || `${jb.kind} failed`, true);
        }
      } catch {
        // Ignore transient poll errors
      }
    }, 1200);
    return () => window.clearInterval(timer);
  }, [activeJob, notify]);

  if (!state) {
    return (
      <div className="app-shell" style={{ alignItems: 'center', justifyContent: 'center' }}>
        <div style={{ color: 'var(--text-secondary)' }}>Loading CGRA-Flow Local Studio...</div>
      </div>
    );
  }

  const isRunning = activeJob && activeJob.status === 'running';

  return (
    <div className="app-shell">
      <header className="topbar">
        <div style={{ display: 'flex', alignItems: 'center', gap: 14 }}>
          <div className="brand">
            <span className="brand-dot">CF</span>
            <span>CGRA-Flow Studio</span>
          </div>
          <span className="badge badge-success">Local Offline · Full Toolchain</span>
          <span className={`badge ${isRunning ? 'badge-info' : ''}`}>
            {isRunning ? `1 job running (${activeJob.kind})` : 'No pending jobs'}
          </span>
        </div>

        <nav className="nav-tabs" aria-label="Workspace stages">
          {TABS.map((t) => (
            <button
              key={t.id}
              type="button"
              className={`nav-tab ${tab === t.id ? 'active' : ''}`}
              onClick={() => setTab(t.id)}
            >
              {t.label}
            </button>
          ))}
        </nav>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
          <button
            type="button"
            className={`btn btn-sm ${aiOpen ? 'btn-primary' : 'btn-secondary'}`}
            onClick={() => setAiOpen((v) => !v)}
          >
            AI Assistant
          </button>
        </div>
      </header>

      <div className="main-area">
        <main className="workspace-content">
          {tab === 'design' && (
            <DesignTab state={state} onStateChange={setState} notify={notify} />
          )}
          {tab === 'mapping' && (
            <MappingTab
              state={state}
              files={files}
              activeJob={activeJob}
              onRefresh={refreshAll}
              notify={notify}
            />
          )}
          {tab === 'verification' && (
            <VerificationTab
              state={state}
              activeJob={activeJob}
              onRefresh={refreshAll}
              notify={notify}
            />
          )}
          {tab === 'layout' && (
            <LayoutTab
              state={state}
              files={files}
              activeJob={activeJob}
              onRefresh={refreshAll}
              notify={notify}
            />
          )}
        </main>

        {aiOpen && (
          <AIAssistantDrawer
            state={state}
            onStateChange={setState}
            notify={notify}
            onClose={() => setAiOpen(false)}
          />
        )}
      </div>

      {toast && <div className={`toast ${toast.isError ? 'error' : ''}`}>{toast.text}</div>}
    </div>
  );
}
