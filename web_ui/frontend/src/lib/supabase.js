/**
 * Local offline Supabase shim for CGRA-Flow Local Studio.
 *
 * Implements the exact subset of the @supabase/supabase-js client used by
 * the CGRA-Flow Portal UI, routing all auth, DB, realtime, and storage calls
 * to the local Python HTTP server (/api/db/* and /api/storage/*) with zero
 * cloud dependencies and zero login required.
 */

const LOCAL_USER = {
  id: 'local-user',
  email: 'local@cgra-flow',
  is_anonymous: false,
  user_metadata: { name: 'Local User' }
};

const LOCAL_SESSION = {
  access_token: 'local-offline-token',
  user: LOCAL_USER
};

async function apiFetch(url, options = {}) {
  const res = await fetch(url, {
    headers: { 'Content-Type': 'application/json', ...(options.headers || {}) },
    ...options
  });
  const payload = await res.json().catch(() => ({}));
  if (!res.ok) {
    return { data: null, error: { message: payload.error || `HTTP ${res.status}` } };
  }
  return { data: payload.data !== undefined ? payload.data : payload, error: null };
}

class LocalQueryBuilder {
  constructor(table) {
    this.table = table;
    this.op = 'select';
    this.payload = null;
    this.filters = [];
    this.orderBy = null;
    this.limitCount = null;
    this.wantSingle = false;
    this.wantMaybeSingle = false;
  }

  select() {
    return this;
  }

  insert(row) {
    this.op = 'insert';
    this.payload = row;
    return this;
  }

  update(patch) {
    this.op = 'update';
    this.payload = patch;
    return this;
  }

  delete() {
    this.op = 'delete';
    return this;
  }

  eq(col, val) {
    this.filters.push({ op: 'eq', col, val });
    return this;
  }

  in(col, vals) {
    this.filters.push({ op: 'in', col, val: vals });
    return this;
  }

  order(col, opts = {}) {
    this.orderBy = { col, ascending: opts.ascending !== false };
    return this;
  }

  limit(n) {
    this.limitCount = n;
    return this;
  }

  single() {
    this.wantSingle = true;
    return this;
  }

  maybeSingle() {
    this.wantMaybeSingle = true;
    return this;
  }

  async _exec() {
    return apiFetch('/api/db/query', {
      method: 'POST',
      body: JSON.stringify({
        table: this.table,
        op: this.op,
        payload: this.payload,
        filters: this.filters,
        orderBy: this.orderBy,
        limit: this.limitCount,
        single: this.wantSingle,
        maybeSingle: this.wantMaybeSingle
      })
    });
  }

  then(resolve, reject) {
    return this._exec().then(resolve, reject);
  }
}

class LocalChannel {
  constructor(name) {
    this.name = name;
    this.handlers = [];
    this.timer = null;
    this.snapshots = new Map();
  }

  on(_type, filterObj, callback) {
    this.handlers.push({ filterObj: filterObj || {}, callback });
    return this;
  }

  subscribe() {
    const poll = async () => {
      for (const { filterObj, callback } of this.handlers) {
        const table = filterObj.table || 'jobs';
        const filterStr = filterObj.filter || '';
        const filters = [];
        const match = filterStr.match(/^([^=]+)=eq\.(.+)$/);
        if (match) {
          filters.push({ op: 'eq', col: match[1], val: match[2] });
        }
        const { data } = await apiFetch('/api/db/query', {
          method: 'POST',
          body: JSON.stringify({
            table,
            op: 'select',
            filters,
            orderBy: { col: 'created_at', ascending: false },
            limit: 25
          })
        });
        if (!Array.isArray(data)) continue;
        for (const row of data) {
          const key = `${table}:${row.id}`;
          const serialized = JSON.stringify(row);
          const prev = this.snapshots.get(key);
          if (prev === undefined) {
            this.snapshots.set(key, serialized);
            // Emit immediately for active/finished jobs on first poll if watching a specific job id
            if (match && match[1] === 'id') {
              callback({ eventType: 'UPDATE', new: row, old: {} });
            }
          } else if (prev !== serialized) {
            this.snapshots.set(key, serialized);
            callback({ eventType: 'UPDATE', new: row, old: JSON.parse(prev) });
          }
        }
      }
    };

    poll().catch(() => {});
    this.timer = window.setInterval(() => {
      poll().catch(() => {});
    }, 1000);
    return this;
  }

  unsubscribe() {
    if (this.timer) {
      window.clearInterval(this.timer);
      this.timer = null;
    }
  }
}

export const supabase = {
  auth: {
    getSession: async () => ({ data: { session: LOCAL_SESSION }, error: null }),
    getUser: async () => ({ data: { user: LOCAL_USER }, error: null }),
    onAuthStateChange: (cb) => {
      window.setTimeout(() => cb('SIGNED_IN', LOCAL_SESSION), 0);
      return { data: { subscription: { unsubscribe: () => {} } } };
    },
    signUp: async () => ({ data: { user: LOCAL_USER, session: LOCAL_SESSION }, error: null }),
    signInWithPassword: async () => ({ data: { user: LOCAL_USER, session: LOCAL_SESSION }, error: null }),
    signInAnonymously: async () => ({ data: { user: LOCAL_USER, session: LOCAL_SESSION }, error: null }),
    signOut: async () => ({ error: null })
  },
  from: (table) => new LocalQueryBuilder(table),
  channel: (name) => new LocalChannel(name),
  removeChannel: (ch) => ch?.unsubscribe?.(),
  storage: {
    from: (bucket) => ({
      getPublicUrl: (path) => ({
        data: { publicUrl: `/api/storage/${encodeURIComponent(bucket)}/${path}` }
      })
    })
  }
};
