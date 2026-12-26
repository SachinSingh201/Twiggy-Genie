let csrfToken = '';

export function setCsrfToken(token) {
  csrfToken = token || '';
}

async function apiFetch(path, options = {}) {
  const headers = { 'Content-Type': 'application/json', ...(options.headers || {}) };
  const method = (options.method || 'GET').toUpperCase();
  if (csrfToken && ['POST', 'PATCH', 'PUT', 'DELETE'].includes(method)) {
    headers['X-CSRF-Token'] = csrfToken;
  }
  const resp = await fetch(path, {
    ...options,
    credentials: 'include',
    headers,
  });
  const text = await resp.text();
  let data = null;
  try {
    data = text ? JSON.parse(text) : null;
  } catch {
    data = { detail: { message: text } };
  }
  if (!resp.ok) {
    const msg = data?.detail?.message || data?.detail || `HTTP ${resp.status}`;
    throw new Error(msg);
  }
  return data;
}

export const api = {
  signup: (payload) => apiFetch('/api/auth/signup', { method: 'POST', body: JSON.stringify(payload) }),
  login: (payload) => apiFetch('/api/auth/login', { method: 'POST', body: JSON.stringify(payload) }),
  logout: () => apiFetch('/api/auth/logout', { method: 'POST' }),
  getSession: () => apiFetch('/api/auth/session'),
  getProfile: () => apiFetch('/api/profile'),
  updateProfile: (payload) => apiFetch('/api/profile', { method: 'PATCH', body: JSON.stringify(payload) }),
  listTokens: () => apiFetch('/api/tokens'),
  createToken: (payload) => apiFetch('/api/tokens', { method: 'POST', body: JSON.stringify(payload) }),
  revokeToken: (id) => apiFetch(`/api/tokens/${id}`, { method: 'DELETE' }),
  getCart: () => apiFetch('/api/cart'),
  updateCartItem: (dish_id, quantity) =>
    apiFetch('/api/cart/items', { method: 'POST', body: JSON.stringify({ dish_id, quantity }) }),
  previewOrder: () => apiFetch('/api/cart/preview', { method: 'POST' }),
  listOrders: () => apiFetch('/api/orders'),
  cancelOrder: (id) => apiFetch(`/api/orders/${id}/cancel`, { method: 'POST' }),
  getChatHistory: (sessionId = 'default') =>
    apiFetch(`/api/chat/history?session_id=${encodeURIComponent(sessionId)}`),
  resetChat: (sessionId = 'default') =>
    apiFetch(`/api/chat/reset?session_id=${encodeURIComponent(sessionId)}`, { method: 'POST' }),
};

export async function streamChat({ message, sessionId = 'default', confirmAction = false, onEvent }) {
  const headers = { 'Content-Type': 'application/json' };
  if (csrfToken) headers['X-CSRF-Token'] = csrfToken;

  const resp = await fetch('/api/chat', {
    method: 'POST',
    credentials: 'include',
    headers,
    body: JSON.stringify({
      message,
      session_id: sessionId,
      confirm_action: confirmAction,
    }),
  });

  if (!resp.ok) {
    const errText = await resp.text();
    throw new Error(errText || `Chat error HTTP ${resp.status}`);
  }

  const reader = resp.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });

    let sepIdx;
    while ((sepIdx = buffer.indexOf('\n\n')) !== -1) {
      const rawBlock = buffer.slice(0, sepIdx);
      buffer = buffer.slice(sepIdx + 2);
      let eventName = 'message';
      const dataLines = [];
      for (const line of rawBlock.split('\n')) {
        if (line.startsWith('event:')) eventName = line.slice(6).trim();
        else if (line.startsWith('data:')) dataLines.push(line.slice(5).trim());
      }
      if (dataLines.length > 0) {
        try {
          onEvent(eventName, JSON.parse(dataLines.join('\n')));
        } catch {
          onEvent(eventName, { raw: dataLines.join('\n') });
        }
      }
    }
  }
}
