import React from 'react';
import { api } from '../api';

export default function VerificationTab({ state, activeJob, onRefresh, notify }) {
  const ver = state.verification;
  const synth = ver.synthesis;
  const isRunning = activeJob && activeJob.status === 'running';

  const trigger = async (fn, label) => {
    try {
      await fn();
      notify(`${label} started`);
      await onRefresh();
    } catch (err) {
      notify(err.message, true);
    }
  };

  const downloadVerilog = () => {
    if (!ver.verilog_code) return;
    const blob = new Blob([ver.verilog_code], { type: 'text/plain' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = 'CgraTemplateRTL.v';
    a.click();
    URL.revokeObjectURL(url);
  };

  const showJobBar = activeJob && ['rtl_test', 'verilog', 'synthesize'].includes(activeJob.kind);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 14 }}>
      {/* Action Cards */}
      <div className="grid-3">
        <div className="panel">
          <div className="panel-header">
            <span className="panel-title">1. RTL Verification Tests</span>
            <span className="badge">VectorCGRA</span>
          </div>
          <p style={{ color: 'var(--text-secondary)', margin: '0 0 12px' }}>
            Runs PyMTL3 / Verilator CGRA and Multi-CGRA RTL test suites.
          </p>
          <div style={{ display: 'flex', gap: 8 }}>
            <button
              type="button"
              className="btn btn-primary"
              disabled={isRunning}
              onClick={() => trigger(api.startRtlTest, 'RTL tests')}
            >
              Run RTL Tests
            </button>
            {isRunning && activeJob.kind === 'rtl_test' && (
              <button type="button" className="btn btn-danger" onClick={() => trigger(api.terminateJob, 'Terminate')}>
                Terminate
              </button>
            )}
          </div>
        </div>

        <div className="panel">
          <div className="panel-header">
            <span className="panel-title">2. SystemVerilog Generation</span>
            <span className="badge">PyMTL3</span>
          </div>
          <p style={{ color: 'var(--text-secondary)', margin: '0 0 12px' }}>
            Exports current Multi-CGRA architecture YAML and translates RTL to synthesizable Verilog.
          </p>
          <div style={{ display: 'flex', gap: 8 }}>
            <button
              type="button"
              className="btn btn-primary"
              disabled={isRunning}
              onClick={() => trigger(api.startVerilog, 'Verilog generation')}
            >
              Generate Verilog
            </button>
            {ver.verilog_code && (
              <button type="button" className="btn" onClick={downloadVerilog}>
                Download .v
              </button>
            )}
          </div>
        </div>

        <div className="panel">
          <div className="panel-header">
            <span className="panel-title">3. Area & Power Synthesis</span>
            <span className="badge">CACTI + Yosys</span>
          </div>
          <p style={{ color: 'var(--text-secondary)', margin: '0 0 12px' }}>
            Estimates SPM power/area via CACTI and synthesizes CGRA tile area via sv2v + mflowgen + Yosys.
          </p>
          <div style={{ display: 'flex', gap: 8 }}>
            <button
              type="button"
              className="btn btn-primary"
              disabled={isRunning}
              onClick={() => trigger(api.startSynthesize, 'Synthesis')}
            >
              Synthesize
            </button>
            {isRunning && activeJob.kind === 'synthesize' && (
              <button type="button" className="btn btn-danger" onClick={() => trigger(api.terminateJob, 'Terminate')}>
                Terminate
              </button>
            )}
          </div>
        </div>
      </div>

      {/* Synthesis Metrics */}
      <div className="metric-strip" style={{ marginBottom: 0 }}>
        <div className="metric-card">
          <div className="metric-label">SPM Area (mm²)</div>
          <div className="metric-value" style={{ color: 'var(--primary)' }}>
            {synth?.spm_area_mm2 != null ? synth.spm_area_mm2 : '—'}
          </div>
        </div>
        <div className="metric-card">
          <div className="metric-label">SPM Power (mW)</div>
          <div className="metric-value" style={{ color: 'var(--secondary)' }}>
            {synth?.spm_power_mw != null ? synth.spm_power_mw : '—'}
          </div>
        </div>
        <div className="metric-card">
          <div className="metric-label">Tile Area (mm²)</div>
          <div className="metric-value" style={{ color: 'var(--primary)' }}>
            {synth?.tile_area_mm2 != null ? synth.tile_area_mm2 : '—'}
          </div>
        </div>
        <div className="metric-card">
          <div className="metric-label">Synthesis Time</div>
          <div className="metric-value">{synth?.time_s != null ? `${synth.time_s}s` : '—'}</div>
        </div>
      </div>

      {/* Live Progress & Logs */}
      {showJobBar && (
        <div className="panel">
          <div className="panel-header">
            <span className="panel-title">
              Job: {activeJob.kind} ({activeJob.status}) — {activeJob.progress}% · {activeJob.elapsed_s}s
            </span>
            {isRunning && (
              <button type="button" className="btn btn-sm btn-danger" onClick={() => trigger(api.terminateJob, 'Terminate')}>
                Terminate
              </button>
            )}
          </div>
          <div className="progress-track" style={{ marginBottom: 10 }}>
            <div className="progress-fill" style={{ width: `${activeJob.progress}%` }} />
          </div>
          <div className="log-box">{(activeJob.logs || []).join('\n') || 'Waiting for output...'}</div>
        </div>
      )}

      {/* Generated SystemVerilog Viewer */}
      <div className="panel">
        <div className="panel-header">
          <span className="panel-title">Generated SystemVerilog</span>
          {ver.verilog_file && <span className="badge badge-info">{ver.verilog_file.split('/').pop()}</span>}
        </div>
        <pre className="code-box" style={{ margin: 0 }}>
          {ver.verilog_code
            ? ver.verilog_code.slice(0, 60000) +
              (ver.verilog_code.length > 60000 ? '\n... (truncated in viewer; click Download .v for full file)' : '')
            : 'Click "Generate Verilog" to produce synthesizable SystemVerilog for your Multi-CGRA design.'}
        </pre>
      </div>
    </div>
  );
}
