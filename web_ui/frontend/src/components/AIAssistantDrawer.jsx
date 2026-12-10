import React, { useEffect, useState } from 'react';
import { api } from '../api';

export default function AIAssistantDrawer({ state, onStateChange, notify, onClose }) {
  const [providers, setProviders] = useState({});
  const [provider, setProvider] = useState('OpenAI');
  const [model, setModel] = useState('gpt-4o-mini');
  const [apiKey, setApiKey] = useState('');
  const [history, setHistory] = useState([]);
  const [input, setInput] = useState('');
  const [sending, setSending] = useState(false);

  useEffect(() => {
    api
      .getAiConfig()
      .then((res) => {
        setProviders(res.providers || {});
        setHistory(res.history || []);
        const names = Object.keys(res.providers || {});
        if (names.length > 0 && !res.providers[provider]) {
          setProvider(names[0]);
          setModel(res.providers[names[0]].models[0] || '');
        }
      })
      .catch(() => {});
  }, []);

  const currentProvider = providers[provider];

  const handleProviderChange = (next) => {
    setProvider(next);
    const models = providers[next]?.models || [];
    if (models.length > 0) setModel(models[0]);
  };

  const sendMessage = async (text) => {
    const trimmed = text.trim();
    if (!trimmed || sending) return;
    setSending(true);
    try {
      const res = await api.sendAiChat({
        provider,
        model,
        api_key: apiKey,
        message: trimmed
      });
      setHistory(res.history || []);
      setInput('');
    } catch (err) {
      notify(err.message, true);
    } finally {
      setSending(false);
    }
  };

  const handleAnalyzeState = () => {
    const mc = state.multi_cgra;
    const cg = state.cgra;
    const mapRes = state.mapping.result;
    const synth = state.verification.synthesis;
    const prompt = [
      `Analyze my current CGRA-Flow architecture and suggest high_performance, balanced, and low_power JSON configurations:`,
      `- Multi-CGRA: ${mc.rows}x${mc.cols} (${mc.topology}), Mem=${mc.mem_capacity}KB, Bitwidth=${mc.data_bitwidth}, Lanes=${mc.vector_lanes}`,
      `- Selected CGRA #${mc.selected_id}: ${cg.rows}x${cg.columns} tiles, configMemSize=${cg.config_mem_size}, data_spm_kb=${cg.data_mem_size}`,
      `- Disabled tiles: ${cg.tiles.filter((t) => t.disabled).map((t) => t.id).join(', ') || 'none'}`,
      mapRes ? `- Last Mapping (${mapRes.kernel_name}): II=${mapRes.compiled_ii}, Speedup=${mapRes.speedup}x` : '- No mapping run yet',
      synth ? `- Last Synthesis: SPM Area=${synth.spm_area_mm2}mm2, SPM Power=${synth.spm_power_mw}mW, Tile Area=${synth.tile_area_mm2}mm2` : ''
    ]
      .filter(Boolean)
      .join('\n');
    sendMessage(prompt);
  };

  const handleApply = async (label, cfg) => {
    try {
      const next = await api.applyAiConfig(cfg);
      onStateChange(next);
      notify(`Applied AI "${label}" configuration`);
    } catch (err) {
      notify(err.message, true);
    }
  };

  const handleClear = async () => {
    await api.clearAiChat().catch(() => {});
    setHistory([]);
  };

  return (
    <aside className="ai-drawer">
      <div className="panel-header" style={{ padding: '12px 14px', borderBottom: '1px solid var(--border)', marginBottom: 0 }}>
        <span className="panel-title">AI Architecture Assistant</span>
        <div style={{ display: 'flex', gap: 6 }}>
          <button type="button" className="btn btn-sm" onClick={handleClear}>
            Clear
          </button>
          <button type="button" className="btn btn-sm" onClick={onClose}>
            ✕
          </button>
        </div>
      </div>

      <div style={{ padding: 12, borderBottom: '1px solid var(--border)', display: 'flex', flexDirection: 'column', gap: 8 }}>
        <div className="grid-2">
          <div className="field">
            <label>Provider</label>
            <select value={provider} onChange={(e) => handleProviderChange(e.target.value)}>
              {Object.keys(providers).map((p) => (
                <option key={p} value={p}>
                  {p}
                </option>
              ))}
            </select>
          </div>
          <div className="field">
            <label>Model</label>
            <select value={model} onChange={(e) => setModel(e.target.value)}>
              {(currentProvider?.models || []).map((m) => (
                <option key={m} value={m}>
                  {m}
                </option>
              ))}
            </select>
          </div>
        </div>
        <div className="field">
          <label>
            API Key {currentProvider?.has_env_key ? '(env var detected — optional override)' : ''}
          </label>
          <input
            type="password"
            placeholder={`Enter ${provider} API key...`}
            value={apiKey}
            onChange={(e) => setApiKey(e.target.value)}
          />
        </div>
        <button
          type="button"
          className="btn btn-secondary btn-sm"
          disabled={sending}
          onClick={handleAnalyzeState}
        >
          Analyze Current State & Auto-Config
        </button>
      </div>

      <div className="ai-messages">
        {history.length === 0 && (
          <div style={{ color: 'var(--text-muted)', fontSize: 12 }}>
            Ask for CGRA sizing advice, kernel mapping optimizations, or click &ldquo;Analyze Current State&rdquo; to get one-click Auto-Config presets.
          </div>
        )}
        {history.map((m, i) => (
          <div key={i} className={`ai-msg ${m.role}`}>
            <div>{m.content}</div>
            {m.configs && typeof m.configs === 'object' && (
              <div style={{ marginTop: 8, display: 'flex', flexDirection: 'column', gap: 6 }}>
                {['high_performance', 'balanced', 'low_power']
                  .filter((k) => m.configs[k])
                  .map((k) => (
                    <button
                      key={k}
                      type="button"
                      className="btn btn-sm btn-secondary"
                      onClick={() => handleApply(k, m.configs[k])}
                    >
                      Apply {k.replace('_', ' ')} ({m.configs[k].cgra_rows}×{m.configs[k].cgra_columns})
                    </button>
                  ))}
              </div>
            )}
          </div>
        ))}
      </div>

      <form
        style={{ padding: 12, borderTop: '1px solid var(--border)', display: 'flex', gap: 8 }}
        onSubmit={(e) => {
          e.preventDefault();
          sendMessage(input);
        }}
      >
        <input
          type="text"
          style={{ flex: 1 }}
          placeholder="Ask AI about CGRA design..."
          value={input}
          onChange={(e) => setInput(e.target.value)}
          disabled={sending}
        />
        <button type="submit" className="btn btn-primary" disabled={sending || !input.trim()}>
          {sending ? '...' : 'Send'}
        </button>
      </form>
    </aside>
  );
}
