import React, { useMemo, useRef, useState } from 'react';
import { api } from '../api';

export default function MappingTab({ state, files, activeJob, onRefresh, notify }) {
  const mapping = state.mapping;
  const mc = state.multi_cgra;
  const [appPath, setAppPath] = useState(mapping.app_path || '');
  const [kernel, setKernel] = useState(mapping.selected_kernel || '');
  const [strategy, setStrategy] = useState(mapping.mapping_strategy || 'heuristic');
  const [targetCgraId, setTargetCgraId] = useState(mapping.target_cgra_id || 0);
  const [busy, setBusy] = useState(false);
  const [rightView, setRightView] = useState('schedule'); // 'schedule' | 'asm' | 'logs'
  const fileInputRef = useRef(null);

  const isRunning = activeJob && activeJob.status === 'running';
  const totalCgras = mc.rows * mc.cols;
  const result = mapping.result;
  const dfg = mapping.dfg;

  const scheduleRows = useMemo(() => {
    if (!result || !result.schedule) return [];
    const sched = result.schedule;
    // Normalize schedule dict into sorted (cycle -> tile -> ops[]) rows
    const cycles = new Set();
    const tiles = new Set();
    const grid = {};

    const addOp = (cyc, tileKey, label) => {
      cycles.add(Number(cyc));
      tiles.add(tileKey);
      if (!grid[cyc]) grid[cyc] = {};
      if (!grid[cyc][tileKey]) grid[cyc][tileKey] = [];
      grid[cyc][tileKey].push(label);
    };

    // Handle Neura schedule format returned by parse_instructions_yaml_to_schedule
    if (Array.isArray(sched.tiles)) {
      for (const t of sched.tiles) {
        const key = `T(${t.x},${t.y})`;
        for (const entry of t.entries || []) {
          const cyc = entry.cycle ?? entry.time_step ?? 0;
          const ops = entry.operations || entry.ops || [];
          for (const op of ops) {
            addOp(cyc, key, typeof op === 'string' ? op : op.opcode || op.op || JSON.stringify(op));
          }
        }
      }
    } else if (typeof sched === 'object') {
      for (const [k, v] of Object.entries(sched)) {
        if (Array.isArray(v)) {
          for (const item of v) {
            if (item && typeof item === 'object') {
              const cyc = item.cycle ?? item.time_step ?? 0;
              const tileKey = item.tile ?? k;
              const label = item.opcode || item.op || item.instruction || JSON.stringify(item);
              addOp(cyc, String(tileKey), label);
            }
          }
        } else if (v && typeof v === 'object') {
          for (const [subK, subV] of Object.entries(v)) {
            if (Array.isArray(subV)) {
              for (const op of subV) {
                addOp(subK, k, typeof op === 'string' ? op : op.opcode || op.op || JSON.stringify(op));
              }
            }
          }
        }
      }
    }

    const sortedCycles = [...cycles].sort((a, b) => a - b);
    const sortedTiles = [...tiles].sort();
    return { cycles: sortedCycles, tiles: sortedTiles, grid };
  }, [result]);

  const handleUpload = async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    try {
      const text = await file.text();
      const uploaded = await api.uploadFile(file.name, text);
      setAppPath(uploaded.path);
      notify(`Uploaded ${uploaded.filename}`);
      await onRefresh();
    } catch (err) {
      notify(err.message, true);
    } finally {
      e.target.value = '';
    }
  };

  const handleCompile = async () => {
    setBusy(true);
    try {
      const res = await api.compileApp(appPath || mapping.app_path);
      setKernel(res.selected_kernel || '');
      notify(`Compiled: found ${res.kernels.length} kernel(s)`);
      await onRefresh();
    } catch (err) {
      notify(err.message, true);
    } finally {
      setBusy(false);
    }
  };

  const handleShowDfg = async () => {
    setBusy(true);
    try {
      const res = await api.extractDfg(kernel || mapping.selected_kernel);
      notify(`DFG extracted: ${res.node_count} nodes, ${res.edge_count} edges`);
      await onRefresh();
    } catch (err) {
      notify(err.message, true);
    } finally {
      setBusy(false);
    }
  };

  const handleMap = async () => {
    try {
      await api.startMapping({
        kernel_name: kernel || mapping.selected_kernel,
        strategy,
        target_cgra_id: Number(targetCgraId)
      });
      notify('Neura mapping started');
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
      {/* Controls bar */}
      <div className="panel">
        <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, alignItems: 'flex-end' }}>
          <div className="field" style={{ flex: '2 1 260px' }}>
            <label>C/C++ Benchmark or Local Source</label>
            <select
              value={appPath || mapping.app_path}
              onChange={(e) => setAppPath(e.target.value)}
            >
              {(files.benchmarks || []).map((b) => (
                <option key={b.path} value={b.path}>
                  {b.label}
                </option>
              ))}
              {appPath && !(files.benchmarks || []).some((b) => b.path === appPath) && (
                <option value={appPath}>{appPath}</option>
              )}
            </select>
          </div>

          <input
            ref={fileInputRef}
            type="file"
            accept=".c,.cpp,.cc,.cxx"
            style={{ display: 'none' }}
            onChange={handleUpload}
          />
          <button type="button" className="btn" onClick={() => fileInputRef.current?.click()}>
            Upload .cpp
          </button>

          <button type="button" className="btn" disabled={busy || isRunning} onClick={handleCompile}>
            {busy ? 'Working...' : 'Compile App'}
          </button>

          <div className="field" style={{ flex: '1 1 160px' }}>
            <label>Kernel</label>
            <select
              value={kernel || mapping.selected_kernel}
              onChange={(e) => setKernel(e.target.value)}
            >
              {mapping.kernels.length === 0 && <option value="">(Compile first)</option>}
              {mapping.kernels.map((k) => (
                <option key={k} value={k}>
                  {k}
                </option>
              ))}
            </select>
          </div>

          <button type="button" className="btn" disabled={busy || isRunning} onClick={handleShowDfg}>
            Show DFG
          </button>

          <div className="field" style={{ width: 130 }}>
            <label>Strategy</label>
            <select value={strategy} onChange={(e) => setStrategy(e.target.value)}>
              <option value="heuristic">Heuristic</option>
              <option value="exhaustive">Exhaustive</option>
            </select>
          </div>

          <div className="field" style={{ width: 115 }}>
            <label>Target CGRA</label>
            <select value={targetCgraId} onChange={(e) => setTargetCgraId(Number(e.target.value))}>
              {Array.from({ length: totalCgras }, (_, i) => (
                <option key={i} value={i}>
                  CGRA #{i}
                </option>
              ))}
            </select>
          </div>

          <button type="button" className="btn btn-primary" disabled={busy || isRunning} onClick={handleMap}>
            Map DFG
          </button>
          {isRunning && activeJob.kind === 'map' && (
            <button type="button" className="btn btn-danger" onClick={handleTerminate}>
              Terminate
            </button>
          )}
        </div>
      </div>

      {/* Metrics Strip */}
      <div className="metric-strip" style={{ marginBottom: 0 }}>
        <div className="metric-card">
          <div className="metric-label">Map II</div>
          <div className="metric-value" style={{ color: 'var(--primary)' }}>
            {result ? result.compiled_ii : '—'}
          </div>
        </div>
        <div className="metric-card">
          <div className="metric-label">Speedup</div>
          <div className="metric-value" style={{ color: 'var(--secondary)' }}>
            {result ? `${result.speedup}×` : '—'}
          </div>
        </div>
        <div className="metric-card">
          <div className="metric-label">Map Time</div>
          <div className="metric-value">{result ? `${result.time_s}s` : '—'}</div>
        </div>
        <div className="metric-card">
          <div className="metric-label">DFG Nodes</div>
          <div className="metric-value">{result?.dfg_node_count ?? dfg?.node_count ?? '—'}</div>
        </div>
        <div className="metric-card">
          <div className="metric-label">RecMII / ResMII</div>
          <div className="metric-value">
            {result ? `${result.rec_mii} / ${result.res_mii}` : dfg ? `${dfg.rec_mii} / ${dfg.res_mii}` : '—'}
          </div>
        </div>
      </div>

      {/* Split DFG + Schedule / ASM / Logs */}
      <div className="grid-2" style={{ alignItems: 'stretch' }}>
        <div className="panel" style={{ display: 'flex', flexDirection: 'column', minHeight: 420 }}>
          <div className="panel-header">
            <span className="panel-title">Data-Flow Graph (DFG)</span>
            {dfg?.kernel_name && <span className="badge badge-info">{dfg.kernel_name}</span>}
          </div>
          <div
            className="canvas-box"
            style={{ minHeight: 360, background: '#0b1120', padding: 12, overflow: 'auto' }}
          >
            {dfg?.svg ? (
              <div
                style={{ maxWidth: '100%', maxHeight: 420, overflow: 'auto', background: '#fff', borderRadius: 8, padding: 8 }}
                dangerouslySetInnerHTML={{ __html: dfg.svg }}
              />
            ) : dfg?.png_path ? (
              <img
                src={`/api/artifact?path=${encodeURIComponent(dfg.png_path)}`}
                alt="DFG"
                style={{ maxWidth: '100%', maxHeight: 420, borderRadius: 8 }}
              />
            ) : (
              <span style={{ color: 'var(--text-muted)' }}>
                Click &ldquo;Compile App&rdquo; then &ldquo;Show DFG&rdquo; or &ldquo;Map DFG&rdquo; to visualize the kernel DFG.
              </span>
            )}
          </div>
        </div>

        <div className="panel" style={{ display: 'flex', flexDirection: 'column', minHeight: 420 }}>
          <div className="panel-header">
            <span className="panel-title">Mapping Output</span>
            <div style={{ display: 'flex', gap: 6 }}>
              <button
                type="button"
                className={`btn btn-sm ${rightView === 'schedule' ? 'btn-primary' : ''}`}
                onClick={() => setRightView('schedule')}
              >
                Schedule
              </button>
              <button
                type="button"
                className={`btn btn-sm ${rightView === 'asm' ? 'btn-primary' : ''}`}
                onClick={() => setRightView('asm')}
              >
                Instructions ASM
              </button>
              <button
                type="button"
                className={`btn btn-sm ${rightView === 'logs' ? 'btn-primary' : ''}`}
                onClick={() => setRightView('logs')}
              >
                Logs
              </button>
            </div>
          </div>

          {rightView === 'schedule' && (
            <div style={{ flex: 1, overflow: 'auto', maxHeight: 390 }}>
              {scheduleRows.cycles && scheduleRows.cycles.length > 0 ? (
                <table className="schedule-table">
                  <thead>
                    <tr>
                      <th>Cycle</th>
                      {scheduleRows.tiles.map((t) => (
                        <th key={t}>{t}</th>
                      ))}
                    </tr>
                  </thead>
                  <tbody>
                    {scheduleRows.cycles.map((cyc) => (
                      <tr key={cyc}>
                        <td style={{ fontWeight: 700, color: 'var(--primary)' }}>t={cyc}</td>
                        {scheduleRows.tiles.map((t) => (
                          <td key={t}>
                            {(scheduleRows.grid[cyc]?.[t] || []).map((op, idx) => (
                              <span key={idx} className="op-pill">
                                {op}
                              </span>
                            ))}
                          </td>
                        ))}
                      </tr>
                    ))}
                  </tbody>
                </table>
              ) : (
                <div style={{ color: 'var(--text-muted)', padding: 12 }}>
                  Run &ldquo;Map DFG&rdquo; to view the cycle-by-cycle tile schedule.
                </div>
              )}
            </div>
          )}

          {rightView === 'asm' && (
            <pre className="code-box" style={{ flex: 1, margin: 0 }}>
              {result?.instructions_asm || 'No generated instructions yet.'}
            </pre>
          )}

          {rightView === 'logs' && (
            <div className="log-box" style={{ flex: 1, maxHeight: 390 }}>
              {(activeJob?.logs || []).join('\n') || 'No mapping logs yet.'}
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
