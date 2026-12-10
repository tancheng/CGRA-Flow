import React, { useRef, useState } from 'react';
import { api } from '../api';

export default function LayoutTab({ state, files, activeJob, onRefresh, notify }) {
  const layout = state.layout;
  const [platform, setPlatform] = useState(layout.platform || 'nangate45');
  const [constraintFile, setConstraintFile] = useState(layout.constraint_file || '');
  const [configFile, setConfigFile] = useState(layout.config_file || '');
  const sdcInputRef = useRef(null);
  const mkInputRef = useRef(null);

  const isRunning = activeJob && activeJob.status === 'running';

  const handleUpload = async (e, setter) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const text = await file.text();
      const uploaded = await api.uploadFile(file.name, text);
      setter(uploaded.path);
      notify(`Uploaded ${uploaded.filename}`);
      await onRefresh();
    } catch (err) {
      notify(err.message, true);
    } finally {
      e.target.value = '';
    }
  };

  const handleRun = async () => {
    try {
      await api.startLayout({
        platform,
        constraint_file: constraintFile || layout.constraint_file,
        config_file: configFile || layout.config_file
      });
      notify('OpenROAD RTL → Layout started');
      await onRefresh();
    } catch (err) {
      notify(err.message, true);
    }
  };

  const handleTerminate = async () => {
    try {
      await api.terminateJob();
      notify('Termination requested');
      await onRefresh();
    } catch (err) {
      notify(err.message, true);
    }
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
      <div className="panel">
        <div className="panel-header">
          <span className="panel-title">OpenROAD RTL → Layout Flow</span>
          <span className="badge badge-info">OpenROAD-flow-scripts</span>
        </div>

        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'flex-end' }}>
          <div className="field" style={{ width: 160 }}>
            <label>PDK / Platform</label>
            <select value={platform} onChange={(e) => setPlatform(e.target.value)}>
              {(files.platforms || ['nangate45', 'sky130hd', 'asap7']).map((p) => (
                <option key={p} value={p}>
                  {p}
                </option>
              ))}
            </select>
          </div>

          <div className="field" style={{ flex: '1 1 220px' }}>
            <label>Constraint File (.sdc)</label>
            <select
              value={constraintFile || layout.constraint_file}
              onChange={(e) => setConstraintFile(e.target.value)}
            >
              {(files.sdc_files || []).map((f) => (
                <option key={f} value={f}>
                  {f.split('/').slice(-2).join('/')}
                </option>
              ))}
            </select>
          </div>
          <input
            ref={sdcInputRef}
            type="file"
            accept=".sdc"
            style={{ display: 'none' }}
            onChange={(e) => handleUpload(e, setConstraintFile)}
          />
          <button type="button" className="btn" onClick={() => sdcInputRef.current?.click()}>
            Upload .sdc
          </button>

          <div className="field" style={{ flex: '1 1 220px' }}>
            <label>OpenROAD Config (.mk)</label>
            <select
              value={configFile || layout.config_file}
              onChange={(e) => setConfigFile(e.target.value)}
            >
              {(files.mk_files || []).map((f) => (
                <option key={f} value={f}>
                  {f.split('/').slice(-2).join('/')}
                </option>
              ))}
            </select>
          </div>
          <input
            ref={mkInputRef}
            type="file"
            accept=".mk"
            style={{ display: 'none' }}
            onChange={(e) => handleUpload(e, setConfigFile)}
          />
          <button type="button" className="btn" onClick={() => mkInputRef.current?.click()}>
            Upload .mk
          </button>

          <button type="button" className="btn btn-primary" disabled={isRunning} onClick={handleRun}>
            Run RTL → Layout
          </button>
          {isRunning && activeJob.kind === 'layout' && (
            <button type="button" className="btn btn-danger" onClick={handleTerminate}>
              Terminate
            </button>
          )}
        </div>
      </div>

      {activeJob && activeJob.kind === 'layout' && (
        <div className="panel">
          <div className="panel-header">
            <span className="panel-title">
              OpenROAD Flow ({activeJob.status}) — {activeJob.elapsed_s}s
            </span>
          </div>
          <div className="log-box">{(activeJob.logs || []).join('\n') || 'Running OpenROAD...'}</div>
        </div>
      )}

      <div className="panel">
        <div className="panel-header">
          <span className="panel-title">Physical Layout Preview (final_all.webp)</span>
          {layout.image_path && (
            <a
              className="btn btn-sm"
              href={`/api/artifact?path=${encodeURIComponent(layout.image_path)}`}
              download="final_all.webp"
              style={{ textDecoration: 'none' }}
            >
              Download Layout
            </a>
          )}
        </div>
        <div className="canvas-box" style={{ minHeight: 420 }}>
          {layout.image_path ? (
            <img
              src={`/api/artifact?path=${encodeURIComponent(layout.image_path)}&t=${Date.now()}`}
              alt="CGRA Physical Layout"
              style={{ maxWidth: '100%', maxHeight: 540, borderRadius: 10 }}
            />
          ) : (
            <span style={{ color: 'var(--text-muted)' }}>
              Generate Verilog first, then click &ldquo;Run RTL → Layout&rdquo; to produce the physical chip layout.
            </span>
          )}
        </div>
      </div>
    </div>
  );
}
