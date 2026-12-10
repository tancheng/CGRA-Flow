async function request(url, options = {}) {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    throw new Error(data.error || `Request failed (${res.status})`);
  }
  return data;
}

export const api = {
  getState: () => request('/api/state'),
  getFiles: () => request('/api/files'),
  getArchYaml: (format = 'vector', cgraId = null) => {
    const q = new URLSearchParams({ format });
    if (cgraId !== null) q.set('cgra_id', String(cgraId));
    return request(`/api/arch-yaml?${q.toString()}`);
  },
  updateMultiCgra: (body) => request('/api/multi-cgra', { method: 'POST', body: JSON.stringify(body) }),
  updateCgra: (body) => request('/api/cgra', { method: 'POST', body: JSON.stringify(body) }),
  resetCgra: () => request('/api/cgra/reset', { method: 'POST', body: '{}' }),
  updateTile: (body) => request('/api/tile', { method: 'POST', body: JSON.stringify(body) }),
  updateLink: (body) => request('/api/link', { method: 'POST', body: JSON.stringify(body) }),
  updateSpm: (body) => request('/api/spm', { method: 'POST', body: JSON.stringify(body) }),
  uploadFile: (filename, content) =>
    request('/api/upload', { method: 'POST', body: JSON.stringify({ filename, content }) }),

  compileApp: (appPath) =>
    request('/api/mapping/compile', { method: 'POST', body: JSON.stringify({ app_path: appPath }) }),
  extractDfg: (kernelName) =>
    request('/api/mapping/dfg', { method: 'POST', body: JSON.stringify({ kernel_name: kernelName }) }),
  startMapping: (body) => request('/api/mapping/run', { method: 'POST', body: JSON.stringify(body) }),

  startRtlTest: () => request('/api/verify/test', { method: 'POST', body: '{}' }),
  startVerilog: () => request('/api/verify/verilog', { method: 'POST', body: '{}' }),
  startSynthesize: () => request('/api/verify/synthesize', { method: 'POST', body: '{}' }),
  startLayout: (body) => request('/api/layout/run', { method: 'POST', body: JSON.stringify(body) }),

  getJobsCurrent: () => request('/api/jobs/current'),
  getJob: (id) => request(`/api/jobs/${id}`),
  terminateJob: () => request('/api/jobs/terminate', { method: 'POST', body: '{}' }),

  getAiConfig: () => request('/api/ai/config'),
  sendAiChat: (body) => request('/api/ai/chat', { method: 'POST', body: JSON.stringify(body) }),
  clearAiChat: () => request('/api/ai/clear', { method: 'POST', body: '{}' }),
  applyAiConfig: (config) =>
    request('/api/ai/apply-config', { method: 'POST', body: JSON.stringify({ config }) })
};
