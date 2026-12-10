import React, { useMemo, useState } from 'react';
import { api } from '../api';

export default function DesignTab({ state, onStateChange, notify }) {
  const [selection, setSelection] = useState({ type: 'cgra' }); // 'cgra' | 'tile' | 'link' | 'spm'
  const [yamlModal, setYamlModal] = useState(null);

  const mc = state.multi_cgra;
  const cgra = state.cgra;
  const fuTypes = state.constants.fu_types;
  const xbarTypes = state.constants.xbar_types;

  const selectedTile = useMemo(() => {
    if (selection.type !== 'tile') return null;
    return cgra.tiles.find((t) => t.id === selection.id) || null;
  }, [selection, cgra.tiles]);

  const selectedLink = useMemo(() => {
    if (selection.type !== 'link') return null;
    return (
      cgra.links.find((l) => l.src_id === selection.src_id && l.dst_id === selection.dst_id) || null
    );
  }, [selection, cgra.links]);

  const runMutation = async (fn, msg) => {
    try {
      const next = await fn();
      onStateChange(next);
      if (msg) notify(msg);
    } catch (e) {
      notify(e.message, true);
    }
  };

  const openYaml = async (format) => {
    try {
      const res = await api.getArchYaml(format, mc.selected_id);
      setYamlModal(res);
    } catch (e) {
      notify(e.message, true);
    }
  };

  const downloadYaml = () => {
    if (!yamlModal) return;
    const blob = new Blob([yamlModal.yaml], { type: 'text/yaml' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = yamlModal.format === 'neura' ? 'neura_arch.yaml' : 'arch.yaml';
    a.click();
    URL.revokeObjectURL(url);
  };

  // SVG layout math for single CGRA
  const tileSize = 68;
  const gap = 42;
  const spmWidth = 58;
  const spmGap = 44;
  const pad = 28;
  const gridW = cgra.columns * tileSize + (cgra.columns - 1) * gap;
  const gridH = cgra.rows * tileSize + (cgra.rows - 1) * gap;
  const svgW = pad * 2 + spmWidth + spmGap + gridW;
  const svgH = pad * 2 + gridH;

  const tileCenter = (x, y) => {
    const cx = pad + spmWidth + spmGap + x * (tileSize + gap) + tileSize / 2;
    const cy = pad + (cgra.rows - 1 - y) * (tileSize + gap) + tileSize / 2;
    return [cx, cy];
  };

  return (
    <div className="design-layout">
      {/* Left column: Multi-CGRA Overview & Global Config */}
      <div className="design-col">
        <div className="panel">
          <div className="panel-header">
            <span className="panel-title">Multi-CGRA Fabric</span>
            <span className="badge badge-info">
              {mc.rows}×{mc.cols}
            </span>
          </div>
          <div className="grid-2" style={{ marginBottom: 10 }}>
            <div className="field">
              <label>CGRA Rows</label>
              <input
                type="number"
                min={1}
                max={8}
                value={mc.rows}
                onChange={(e) => runMutation(() => api.updateMultiCgra({ rows: Number(e.target.value) || 1 }))}
              />
            </div>
            <div className="field">
              <label>CGRA Cols</label>
              <input
                type="number"
                min={1}
                max={8}
                value={mc.cols}
                onChange={(e) => runMutation(() => api.updateMultiCgra({ cols: Number(e.target.value) || 1 }))}
              />
            </div>
          </div>

          {/* Clickable Multi-CGRA Grid */}
          <div
            style={{
              display: 'grid',
              gridTemplateColumns: `repeat(${mc.cols}, minmax(0, 1fr))`,
              gap: 8,
              padding: 8,
              borderRadius: 10,
              background: '#020617',
              border: '1px solid var(--border)',
              marginBottom: 12
            }}
          >
            {[...mc.grid].reverse().map((rowItems) =>
              rowItems.map((item) => {
                const isSelected = item.row === mc.selected_row && item.col === mc.selected_col;
                return (
                  <button
                    key={item.id}
                    type="button"
                    onClick={() => {
                      setSelection({ type: 'cgra' });
                      runMutation(() =>
                        api.updateMultiCgra({ selected_row: item.row, selected_col: item.col })
                      );
                    }}
                    style={{
                      padding: '10px 6px',
                      borderRadius: 8,
                      cursor: 'pointer',
                      border: isSelected ? '1.5px solid #3aa8ff' : '1px solid rgba(148,163,184,0.2)',
                      background: isSelected ? 'rgba(58,168,255,0.18)' : '#0f172a',
                      color: '#f1f5f9',
                      display: 'flex',
                      flexDirection: 'column',
                      alignItems: 'center',
                      gap: 3
                    }}
                  >
                    <span style={{ fontWeight: 700, fontSize: 12 }}>CGRA {item.id}</span>
                    <span style={{ fontSize: 10.5, color: '#94a3b8' }}>
                      {item.rows}×{item.columns}
                      {item.disabled_tiles > 0 ? ` · ${item.disabled_tiles} off` : ''}
                    </span>
                  </button>
                );
              })
            )}
          </div>

          <div className="field" style={{ marginBottom: 8 }}>
            <label>Base Topology</label>
            <select
              value={mc.topology}
              onChange={(e) => runMutation(() => api.updateMultiCgra({ topology: e.target.value }))}
            >
              <option value="mesh">Mesh</option>
              <option value="ring">Ring</option>
              <option value="king_mesh">King Mesh</option>
            </select>
          </div>
          <div className="grid-3">
            <div className="field">
              <label>Mem (KB)</label>
              <input
                type="number"
                min={1}
                value={mc.mem_capacity}
                onChange={(e) =>
                  runMutation(() => api.updateMultiCgra({ mem_capacity: Number(e.target.value) || 1 }))
                }
              />
            </div>
            <div className="field">
              <label>Bitwidth</label>
              <input
                type="number"
                min={8}
                step={8}
                value={mc.data_bitwidth}
                onChange={(e) =>
                  runMutation(() => api.updateMultiCgra({ data_bitwidth: Number(e.target.value) || 32 }))
                }
              />
            </div>
            <div className="field">
              <label>Lanes</label>
              <input
                type="number"
                min={1}
                value={mc.vector_lanes}
                onChange={(e) =>
                  runMutation(() => api.updateMultiCgra({ vector_lanes: Number(e.target.value) || 1 }))
                }
              />
            </div>
          </div>
        </div>

        <div className="panel">
          <div className="panel-header">
            <span className="panel-title">Architecture YAML</span>
          </div>
          <div style={{ display: 'flex', gap: 8 }}>
            <button type="button" className="btn btn-sm" style={{ flex: 1 }} onClick={() => openYaml('vector')}>
              VectorCGRA YAML
            </button>
            <button type="button" className="btn btn-sm" style={{ flex: 1 }} onClick={() => openYaml('neura')}>
              Neura YAML
            </button>
          </div>
        </div>
      </div>

      {/* Center column: Interactive CGRA Topology Canvas */}
      <div className="design-col">
        <div className="panel" style={{ display: 'flex', flexDirection: 'column', flex: 1, minHeight: 0 }}>
          <div className="panel-header">
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <span className="panel-title">
                CGRA #{mc.selected_id} ({cgra.rows}×{cgra.columns})
              </span>
              <span className="badge badge-success">Auto-Apply Live</span>
              {cgra.error_message && <span className="badge badge-warn">{cgra.error_message}</span>}
            </div>
            <div style={{ display: 'flex', gap: 8 }}>
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => setSelection({ type: 'cgra' })}
              >
                CGRA Props
              </button>
              <button
                type="button"
                className="btn btn-sm"
                onClick={() => setSelection({ type: 'spm' })}
              >
                SPM Props
              </button>
              <button
                type="button"
                className="btn btn-sm btn-danger"
                onClick={() => runMutation(() => api.resetCgra(), 'CGRA reset to defaults')}
              >
                Reset
              </button>
            </div>
          </div>

          <div className="canvas-box">
            <svg width={svgW} height={svgH} viewBox={`0 0 ${svgW} ${svgH}`}>
              <defs>
                <marker id="arrow-on" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#3aa8ff" />
                </marker>
                <marker id="arrow-off" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#334155" />
                </marker>
                <marker id="arrow-spm" viewBox="0 0 10 10" refX="8" refY="5" markerWidth="5" markerHeight="5" orient="auto-start-reverse">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#5ad786" />
                </marker>
              </defs>

              {/* Data SPM block */}
              <g
                style={{ cursor: 'pointer' }}
                onClick={() => setSelection({ type: 'spm' })}
              >
                <rect
                  x={pad}
                  y={pad}
                  width={spmWidth}
                  height={gridH}
                  rx={10}
                  fill={selection.type === 'spm' ? 'rgba(90,215,134,0.2)' : '#0f172a'}
                  stroke={selection.type === 'spm' ? '#5ad786' : 'rgba(90,215,134,0.45)'}
                  strokeWidth={selection.type === 'spm' ? 2.2 : 1.4}
                />
                <text
                  x={pad + spmWidth / 2}
                  y={pad + gridH / 2 - 6}
                  textAnchor="middle"
                  fill="#5ad786"
                  fontSize="12"
                  fontWeight="700"
                >
                  SPM
                </text>
                <text
                  x={pad + spmWidth / 2}
                  y={pad + gridH / 2 + 12}
                  textAnchor="middle"
                  fill="#94a3b8"
                  fontSize="10.5"
                >
                  {cgra.spm.size_kb} KB
                </text>
              </g>

              {/* SPM <-> left-column tile links */}
              {cgra.spm.ports.map((p) => {
                const [, cy] = tileCenter(0, p.port);
                const x1 = pad + spmWidth;
                const x2 = pad + spmWidth + spmGap;
                return (
                  <g
                    key={`spm-port-${p.port}`}
                    style={{ cursor: 'pointer' }}
                    onClick={() =>
                      runMutation(() => api.updateSpm({ port: p.port, disabled: !p.disabled }))
                    }
                  >
                    <line
                      x1={x1}
                      y1={cy}
                      x2={x2}
                      y2={cy}
                      stroke={p.disabled ? '#334155' : '#5ad786'}
                      strokeWidth={p.disabled ? 1.5 : 2.2}
                      strokeDasharray={p.disabled ? '4 4' : undefined}
                      markerEnd={p.disabled ? 'url(#arrow-off)' : 'url(#arrow-spm)'}
                      markerStart={p.disabled ? 'url(#arrow-off)' : 'url(#arrow-spm)'}
                    />
                  </g>
                );
              })}

              {/* Tile-to-tile links */}
              {cgra.links.map((lk) => {
                const [x1, y1] = tileCenter(lk.src_x, lk.src_y);
                const [x2, y2] = tileCenter(lk.dst_x, lk.dst_y);
                const dx = x2 - x1;
                const dy = y2 - y1;
                const dist = Math.hypot(dx, dy) || 1;
                const ux = dx / dist;
                const uy = dy / dist;
                // Offset perpendicular slightly so opposing directions don't overlap
                const px = -uy * 4;
                const py = ux * 4;
                const trim = tileSize / 2 + 4;
                const sx = x1 + ux * trim + px;
                const sy = y1 + uy * trim + py;
                const ex = x2 - ux * trim + px;
                const ey = y2 - uy * trim + py;
                const isDiag = lk.src_x !== lk.dst_x && lk.src_y !== lk.dst_y;
                if (isDiag && lk.disabled) {
                  return null; // Keep mesh clean; diagonal links can be toggled from Tile Xbar inspector
                }
                const isSel =
                  selection.type === 'link' &&
                  selection.src_id === lk.src_id &&
                  selection.dst_id === lk.dst_id;
                return (
                  <g
                    key={`lk-${lk.src_id}-${lk.dst_id}`}
                    style={{ cursor: 'pointer' }}
                    onClick={(e) => {
                      e.stopPropagation();
                      setSelection({ type: 'link', src_id: lk.src_id, dst_id: lk.dst_id });
                    }}
                    onDoubleClick={(e) => {
                      e.stopPropagation();
                      runMutation(() =>
                        api.updateLink({ src_id: lk.src_id, dst_id: lk.dst_id, disabled: !lk.disabled })
                      );
                    }}
                  >
                    <line x1={sx} y1={sy} x2={ex} y2={ey} stroke="transparent" strokeWidth={10} />
                    <line
                      x1={sx}
                      y1={sy}
                      x2={ex}
                      y2={ey}
                      stroke={isSel ? '#f59e0b' : lk.disabled ? '#334155' : '#3aa8ff'}
                      strokeWidth={isSel ? 2.6 : lk.disabled ? 1.2 : 1.8}
                      strokeDasharray={lk.disabled ? '3 3' : undefined}
                      markerEnd={lk.disabled ? 'url(#arrow-off)' : 'url(#arrow-on)'}
                    />
                  </g>
                );
              })}

              {/* Tiles */}
              {cgra.tiles.map((t) => {
                const [cx, cy] = tileCenter(t.x, t.y);
                const x = cx - tileSize / 2;
                const y = cy - tileSize / 2;
                const isSel = selection.type === 'tile' && selection.id === t.id;
                const activeFus = Object.values(t.fu_dict).filter(Boolean).length;
                return (
                  <g
                    key={`tile-${t.id}`}
                    style={{ cursor: 'pointer' }}
                    onClick={() => setSelection({ type: 'tile', id: t.id })}
                  >
                    <rect
                      x={x}
                      y={y}
                      width={tileSize}
                      height={tileSize}
                      rx={10}
                      fill={
                        t.disabled
                          ? '#0b1120'
                          : isSel
                          ? 'rgba(58,168,255,0.22)'
                          : '#131c31'
                      }
                      stroke={
                        isSel
                          ? '#3aa8ff'
                          : t.disabled
                          ? 'rgba(248,113,113,0.45)'
                          : 'rgba(148,163,184,0.28)'
                      }
                      strokeWidth={isSel ? 2.4 : 1.4}
                      strokeDasharray={t.disabled ? '4 3' : undefined}
                    />
                    <text
                      x={cx}
                      y={cy - 8}
                      textAnchor="middle"
                      fill={t.disabled ? '#64748b' : '#f1f5f9'}
                      fontSize="12"
                      fontWeight="700"
                    >
                      Tile {t.id}
                    </text>
                    <text
                      x={cx}
                      y={cy + 8}
                      textAnchor="middle"
                      fill="#94a3b8"
                      fontSize="10"
                    >
                      ({t.x},{t.y})
                    </text>
                    <text
                      x={cx}
                      y={cy + 22}
                      textAnchor="middle"
                      fill={t.disabled ? '#f87171' : '#5ad786'}
                      fontSize="9.5"
                      fontWeight="600"
                    >
                      {t.disabled ? 'DISABLED' : `${activeFus}/${fuTypes.length} FUs`}
                    </text>
                  </g>
                );
              })}
            </svg>
          </div>
          <div style={{ marginTop: 8, fontSize: 11, color: 'var(--text-muted)' }}>
            Tip: Click any Tile, Link, or SPM to inspect. Double-click a Link or click an SPM port line to toggle immediately.
          </div>
        </div>
      </div>

      {/* Right column: Property Inspector */}
      <div className="design-col">
        <div className="panel" style={{ flex: 1, overflow: 'auto' }}>
          {selection.type === 'cgra' && (
            <>
              <div className="panel-header">
                <span className="panel-title">CGRA #{mc.selected_id} Properties</span>
              </div>
              <div className="grid-2" style={{ marginBottom: 10 }}>
                <div className="field">
                  <label>Tile Rows</label>
                  <input
                    type="number"
                    min={1}
                    max={16}
                    value={cgra.rows}
                    onChange={(e) => runMutation(() => api.updateCgra({ rows: Number(e.target.value) || 1 }))}
                  />
                </div>
                <div className="field">
                  <label>Tile Columns</label>
                  <input
                    type="number"
                    min={1}
                    max={16}
                    value={cgra.columns}
                    onChange={(e) =>
                      runMutation(() => api.updateCgra({ columns: Number(e.target.value) || 1 }))
                    }
                  />
                </div>
              </div>
              <div className="grid-2" style={{ marginBottom: 10 }}>
                <div className="field">
                  <label>Config Mem Entries</label>
                  <input
                    type="number"
                    min={1}
                    max={512}
                    value={cgra.config_mem_size}
                    onChange={(e) =>
                      runMutation(() =>
                        api.updateCgra({ config_mem_size: Number(e.target.value) || 1 })
                      )
                    }
                  />
                </div>
                <div className="field">
                  <label>Data SPM (KB)</label>
                  <input
                    type="number"
                    min={1}
                    max={256}
                    value={cgra.data_mem_size}
                    onChange={(e) =>
                      runMutation(() => api.updateCgra({ data_mem_size: Number(e.target.value) || 1 }))
                    }
                  />
                </div>
              </div>
              <div className="field">
                <label>Registers per Tile</label>
                <input
                  type="number"
                  min={1}
                  max={128}
                  value={cgra.num_registers}
                  onChange={(e) =>
                    runMutation(() => api.updateCgra({ num_registers: Number(e.target.value) || 1 }))
                  }
                />
              </div>
            </>
          )}

          {selection.type === 'tile' && selectedTile && (
            <>
              <div className="panel-header">
                <span className="panel-title">
                  Tile {selectedTile.id} ({selectedTile.x}, {selectedTile.y})
                </span>
                <button
                  type="button"
                  className={`btn btn-sm ${selectedTile.disabled ? 'btn-secondary' : 'btn-danger'}`}
                  onClick={() =>
                    runMutation(() =>
                      api.updateTile({ tile_id: selectedTile.id, disabled: !selectedTile.disabled })
                    )
                  }
                >
                  {selectedTile.disabled ? 'Enable Tile' : 'Disable Tile'}
                </button>
              </div>

              <div style={{ marginBottom: 12 }}>
                <div className="panel-header" style={{ marginBottom: 6 }}>
                  <span style={{ fontSize: 12, fontWeight: 600, color: 'var(--text-secondary)' }}>
                    Outgoing Crossbar Links
                  </span>
                </div>
                <div className="fu-grid">
                  {xbarTypes.map((dir) => {
                    const on = Boolean(selectedTile.xbar_dict[dir]);
                    return (
                      <button
                        key={dir}
                        type="button"
                        className={`chip-toggle ${on ? 'on' : ''}`}
                        onClick={() =>
                          runMutation(() =>
                            api.updateTile({
                              tile_id: selectedTile.id,
                              xbar_dict: { [dir]: !on }
                            })
                          )
                        }
                      >
                        <span>{dir}</span>
                        <span>{on ? 'ON' : 'OFF'}</span>
                      </button>
                    );
                  })}
                </div>
              </div>

              <div>
                <div className="panel-header" style={{ marginBottom: 6 }}>
                  <span style={{ fontSize: 12, fontWeight: 600, color: 'var(--text-secondary)' }}>
                    Functional Units ({Object.values(selectedTile.fu_dict).filter(Boolean).length}/{fuTypes.length})
                  </span>
                  <div style={{ display: 'flex', gap: 4 }}>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => {
                        const allOn = Object.fromEntries(fuTypes.map((f) => [f, true]));
                        runMutation(() => api.updateTile({ tile_id: selectedTile.id, fu_dict: allOn }));
                      }}
                    >
                      All
                    </button>
                    <button
                      type="button"
                      className="btn btn-sm"
                      onClick={() => {
                        const allOff = Object.fromEntries(fuTypes.map((f) => [f, false]));
                        runMutation(() => api.updateTile({ tile_id: selectedTile.id, fu_dict: allOff }));
                      }}
                    >
                      None
                    </button>
                  </div>
                </div>
                <div className="fu-grid">
                  {fuTypes.map((fu) => {
                    const on = Boolean(selectedTile.fu_dict[fu]);
                    return (
                      <button
                        key={fu}
                        type="button"
                        className={`chip-toggle ${on ? 'on' : ''}`}
                        onClick={() =>
                          runMutation(() =>
                            api.updateTile({
                              tile_id: selectedTile.id,
                              fu_dict: { [fu]: !on }
                            })
                          )
                        }
                      >
                        <span>{fu}</span>
                        <span>{on ? '✓' : '—'}</span>
                      </button>
                    );
                  })}
                </div>
              </div>
            </>
          )}

          {selection.type === 'link' && selectedLink && (
            <>
              <div className="panel-header">
                <span className="panel-title">
                  Link Tile {selectedLink.src_id} → Tile {selectedLink.dst_id}
                </span>
              </div>
              <p style={{ color: 'var(--text-secondary)', marginTop: 0 }}>
                Direction: <strong>{selectedLink.src_port}</strong> ({selectedLink.src_x},{selectedLink.src_y}) → (
                {selectedLink.dst_x},{selectedLink.dst_y})
              </p>
              <button
                type="button"
                className={`btn ${selectedLink.disabled ? 'btn-secondary' : 'btn-danger'}`}
                onClick={() =>
                  runMutation(() =>
                    api.updateLink({
                      src_id: selectedLink.src_id,
                      dst_id: selectedLink.dst_id,
                      disabled: !selectedLink.disabled
                    })
                  )
                }
              >
                {selectedLink.disabled ? 'Enable Link' : 'Disable Link'}
              </button>
            </>
          )}

          {selection.type === 'spm' && (
            <>
              <div className="panel-header">
                <span className="panel-title">Data Scratchpad Memory (SPM)</span>
                <span className="badge badge-success">
                  {cgra.spm.read_ports}R / {cgra.spm.write_ports}W
                </span>
              </div>
              <div className="field" style={{ marginBottom: 12 }}>
                <label>Per-Bank SRAM Size (KB)</label>
                <input
                  type="number"
                  min={1}
                  max={256}
                  value={cgra.spm.size_kb}
                  onChange={(e) =>
                    runMutation(() => api.updateSpm({ data_mem_size: Number(e.target.value) || 1 }))
                  }
                />
              </div>
              <div className="panel-title" style={{ fontSize: 12, marginBottom: 8 }}>
                SPM Ports (Row 0..{cgra.rows - 1})
              </div>
              <div className="fu-grid">
                {cgra.spm.ports.map((p) => (
                  <button
                    key={p.port}
                    type="button"
                    className={`chip-toggle ${!p.disabled ? 'on' : ''}`}
                    onClick={() =>
                      runMutation(() => api.updateSpm({ port: p.port, disabled: !p.disabled }))
                    }
                  >
                    <span>Port {p.port}</span>
                    <span>{p.disabled ? 'OFF' : 'ON'}</span>
                  </button>
                ))}
              </div>
            </>
          )}
        </div>
      </div>

      {/* YAML Preview Modal */}
      {yamlModal && (
        <div className="modal-backdrop" onClick={() => setYamlModal(null)}>
          <div className="modal-card" onClick={(e) => e.stopPropagation()}>
            <div className="panel-header" style={{ marginBottom: 0 }}>
              <span className="panel-title">
                {yamlModal.format === 'neura' ? 'Neura Architecture YAML' : 'VectorCGRA Architecture YAML'}
              </span>
              <div style={{ display: 'flex', gap: 8 }}>
                <button type="button" className="btn btn-sm btn-primary" onClick={downloadYaml}>
                  Download YAML
                </button>
                <button type="button" className="btn btn-sm" onClick={() => setYamlModal(null)}>
                  Close
                </button>
              </div>
            </div>
            <pre className="code-box" style={{ maxHeight: '65vh', margin: 0 }}>
              {yamlModal.yaml}
            </pre>
          </div>
        </div>
      )}
    </div>
  );
}
