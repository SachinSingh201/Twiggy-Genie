import { useEffect, useRef, useState } from 'react';
import { api, setCsrfToken, streamChat } from './api';

const CITIES = ['Bengaluru', 'Mumbai', 'Delhi', 'Hyderabad', 'Chennai', 'Pune'];
const DIETS = ['veg', 'jain', 'eggetarian', 'nonveg'];
const ALLERGENS = ['dairy', 'gluten', 'soy', 'peanut', 'tree_nut', 'egg', 'shellfish'];

export default function App() {
  const [user, setUser] = useState(null);
  const [authMode, setAuthMode] = useState('login');
  const [authError, setAuthError] = useState('');
  const [loadingAuth, setLoadingAuth] = useState(true);

  const [form, setForm] = useState({
    email: '',
    password: '',
    name: '',
    city: 'Bengaluru',
    address: '12 MG Road, Bengaluru',
    diet: 'veg',
    allergens: [],
    default_budget: 500,
  });

  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState('');
  const [streaming, setStreaming] = useState(false);
  const [cart, setCart] = useState({ items: [], subtotal: 0, item_count: 0, warnings: [] });
  const [orders, setOrders] = useState([]);
  const [pendingPreview, setPendingPreview] = useState(null);
  const [showSettings, setShowSettings] = useState(false);
  const [tokens, setTokens] = useState([]);
  const [newToken, setNewToken] = useState('');
  const [chatError, setChatError] = useState('');
  const [voiceOut, setVoiceOut] = useState(false);
  const [listening, setListening] = useState(false);
  const endRef = useRef(null);
  const orderStreamRef = useRef(null);
  const trackedOrderIdRef = useRef(null);

  useEffect(() => {
    api.getSession()
      .then((res) => {
        setCsrfToken(res.csrf_token);
        setUser(res.user);
        refreshSidebar();
        loadHistory();
      })
      .catch(() => {})
      .finally(() => setLoadingAuth(false));
  }, []);

  useEffect(() => {
    endRef.current?.scrollIntoView({ behavior: 'smooth' });
  }, [messages, streaming]);

  useEffect(() => {
    return () => {
      if (orderStreamRef.current) {
        orderStreamRef.current.close();
      }
    };
  }, []);

  useEffect(() => {
    if (!showSettings) return;
    const onKeyDown = (e) => {
      if (e.key === 'Escape') setShowSettings(false);
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [showSettings]);

  function subscribeOrderTracking(orderId, silentInitial = false) {
    if (orderStreamRef.current) {
      orderStreamRef.current.close();
    }
    trackedOrderIdRef.current = orderId;
    let seenFirst = false;
    const es = new EventSource(`/api/orders/${encodeURIComponent(orderId)}/stream`, { withCredentials: true });
    orderStreamRef.current = es;
    es.addEventListener('status', (ev) => {
      try {
        const order = JSON.parse(ev.data);
        setOrders((prev) => {
          const rest = prev.filter((o) => o.id !== order.id);
          return [order, ...rest];
        });
        if (!silentInitial || seenFirst) {
          setMessages((prev) => [
            ...prev,
            {
              id: `track-${order.id}-${order.status}-${Date.now()}`,
              role: 'assistant',
              content: `Live order update (${order.restaurant_name}): status is now ${order.status}.`,
              toolCalls: [],
            },
          ]);
        }
        seenFirst = true;
        if (['DELIVERED', 'CANCELLED'].includes(order.status)) {
          es.close();
          trackedOrderIdRef.current = null;
        }
      } catch {}
    });
    es.onerror = () => es.close();
  }

  function speakText(text) {
    if (!voiceOut || !window.speechSynthesis || !text) return;
    window.speechSynthesis.cancel();
    const utter = new SpeechSynthesisUtterance(text);
    utter.lang = 'en-IN';
    window.speechSynthesis.speak(utter);
  }

  function startVoiceInput() {
    const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!SR) {
      setChatError('Voice input requires Chrome/Edge Web Speech API.');
      return;
    }
    const rec = new SR();
    rec.lang = 'en-IN';
    rec.interimResults = false;
    setListening(true);
    rec.onresult = (ev) => {
      const transcript = ev.results?.[0]?.[0]?.transcript || '';
      if (transcript) sendMessage(transcript);
    };
    rec.onerror = () => setListening(false);
    rec.onend = () => setListening(false);
    rec.start();
  }

  async function refreshSidebar() {
    try {
      const [c, o] = await Promise.all([api.getCart(), api.listOrders()]);
      setCart(c);
      setOrders(o);
      if (c.items.length === 0) setPendingPreview(null);
      const active = o.find((ord) => !['DELIVERED', 'CANCELLED'].includes(ord.status));
      if (active && trackedOrderIdRef.current !== active.id) {
        subscribeOrderTracking(active.id, true);
      }
    } catch {}
  }

  async function loadHistory() {
    try {
      const h = await api.getChatHistory('default');
      setMessages(
        h.turns.map((t) => ({
          id: t.id,
          role: t.role,
          content: t.content,
          toolCalls: t.tool_calls || [],
        }))
      );
      const last = h.turns.filter((t) => t.role === 'assistant').at(-1);
      const calls = last?.tool_calls || [];
      const pvIdx = calls.findLastIndex((c) => c.name === 'preview_order' && !c.is_error);
      const invalidated = calls.some(
        (c, idx) => idx > pvIdx && ['add_to_cart', 'place_order'].includes(c.name) && !c.is_error
      );
      setPendingPreview(pvIdx !== -1 && !invalidated ? calls[pvIdx].result || null : null);
    } catch {}
  }

  async function handleAuth(e) {
    e.preventDefault();
    setAuthError('');
    try {
      const res = authMode === 'signup'
        ? await api.signup({ ...form, default_budget: Number(form.default_budget) || 500 })
        : await api.login({ email: form.email, password: form.password });
      setCsrfToken(res.csrf_token);
      setUser(res.user);
      await refreshSidebar();
      await loadHistory();
    } catch (err) {
      setAuthError(err.message);
    }
  }

  async function handleLogout() {
    await api.logout();
    setCsrfToken('');
    setUser(null);
    setMessages([]);
    setPendingPreview(null);
  }

  async function sendMessage(text, confirmAction = false) {
    const trimmed = text.trim();
    if (!trimmed || streaming) return;
    setChatError('');
    if (!confirmAction) setInput('');

    const userMsg = { id: `u-${Date.now()}`, role: 'user', content: trimmed, toolCalls: [] };
    const botId = `a-${Date.now()}`;
    setMessages((prev) => [...prev, userMsg, { id: botId, role: 'assistant', content: '', toolCalls: [] }]);
    setStreaming(true);

    try {
      await streamChat({
        message: trimmed,
        sessionId: 'default',
        confirmAction,
        onEvent: (event, data) => {
          if (event === 'token') {
            setMessages((prev) =>
              prev.map((m) => (m.id === botId ? { ...m, content: m.content + (data.text || '') } : m))
            );
          } else if (event === 'tool_call') {
            setMessages((prev) =>
              prev.map((m) =>
                m.id === botId
                  ? { ...m, toolCalls: [...m.toolCalls, { name: data.name, args: data.args, pending: true }] }
                  : m
              )
            );
          } else if (event === 'tool_result') {
            if (data.name === 'add_to_cart' && !data.is_error) setPendingPreview(null);
            setMessages((prev) =>
              prev.map((m) => {
                if (m.id !== botId) return m;
                const updated = [...m.toolCalls];
                const idx = updated.findLastIndex((t) => t.name === data.name && t.pending);
                if (idx !== -1) updated[idx] = { ...data, pending: false };
                return { ...m, toolCalls: updated };
              })
            );
          } else if (event === 'cart_update') {
            setCart(data);
          } else if (event === 'preview') {
            setPendingPreview(data);
          } else if (event === 'order_placed') {
            setPendingPreview(null);
            if (data?.id) subscribeOrderTracking(data.id);
            refreshSidebar();
          } else if (event === 'error') {
            setChatError(data.message || 'Chat error');
          } else if (event === 'done') {
            if (data.order) {
              setPendingPreview(null);
              subscribeOrderTracking(data.order.id);
            }
            if (data.text) speakText(data.text);
            refreshSidebar();
          }
        },
      });
    } catch (err) {
      setChatError(err.message);
    } finally {
      setStreaming(false);
    }
  }

  async function handleCartQty(dishId, qty) {
    try {
      const updated = await api.updateCartItem(dishId, qty);
      setCart(updated);
      setPendingPreview(null);
    } catch (err) {
      setChatError(err.message);
    }
  }

  async function handleCancelOrder(orderId) {
    try {
      await api.cancelOrder(orderId);
      await refreshSidebar();
    } catch (err) {
      setChatError(err.message);
    }
  }

  async function openSettings() {
    setShowSettings(true);
    setNewToken('');
    try {
      setTokens(await api.listTokens());
    } catch {}
  }

  async function saveProfile(e) {
    e.preventDefault();
    try {
      const updated = await api.updateProfile({
        city: user.city,
        address: user.address,
        diet: user.diet,
        allergens: user.allergens,
        default_budget: Number(user.default_budget) || 500,
      });
      setUser(updated);
      setShowSettings(false);
      await refreshSidebar();
    } catch (err) {
      setChatError(err.message);
    }
  }

  async function createMcpToken() {
    const res = await api.createToken({ name: 'web-generated', ttl_days: 30 });
    setNewToken(res.token);
    setTokens(await api.listTokens());
  }

  if (loadingAuth) return <div style={{ padding: 32 }}>Loading Twiggy Genie...</div>;

  if (!user) {
    return (
      <div className="auth-wrap">
        <div className="brand" style={{ marginBottom: 16 }}>
          <span>Twiggy</span> Genie
        </div>
        <div className="tabs">
          <button className={authMode === 'login' ? '' : 'secondary'} onClick={() => setAuthMode('login')}>
            Log In
          </button>
          <button className={authMode === 'signup' ? '' : 'secondary'} onClick={() => setAuthMode('signup')}>
            Sign Up
          </button>
        </div>
        {authError && <div className="error-banner" style={{ marginBottom: 12 }}>{authError}</div>}
        <form className="form-grid" onSubmit={handleAuth}>
          <input
            type="email"
            placeholder="Email"
            required
            value={form.email}
            onChange={(e) => setForm({ ...form, email: e.target.value })}
          />
          <input
            type="password"
            placeholder="Password (min 8 chars)"
            required
            value={form.password}
            onChange={(e) => setForm({ ...form, password: e.target.value })}
          />
          {authMode === 'signup' && (
            <>
              <input
                placeholder="Full Name"
                required
                value={form.name}
                onChange={(e) => setForm({ ...form, name: e.target.value })}
              />
              <select value={form.city} onChange={(e) => setForm({ ...form, city: e.target.value })}>
                {CITIES.map((c) => <option key={c} value={c}>{c}</option>)}
              </select>
              <input
                placeholder="Delivery Address"
                required
                value={form.address}
                onChange={(e) => setForm({ ...form, address: e.target.value })}
              />
              <select value={form.diet} onChange={(e) => setForm({ ...form, diet: e.target.value })}>
                {DIETS.map((d) => <option key={d} value={d}>Diet: {d}</option>)}
              </select>
              <input
                type="number"
                placeholder="Default Budget (INR)"
                value={form.default_budget}
                onChange={(e) => setForm({ ...form, default_budget: e.target.value })}
              />
              <div className="allergen-grid">
                {ALLERGENS.map((a) => (
                  <label key={a} className="allergen-chip">
                    <input
                      type="checkbox"
                      style={{ width: 'auto' }}
                      checked={form.allergens.includes(a)}
                      onChange={(e) =>
                        setForm({
                          ...form,
                          allergens: e.target.checked
                            ? [...form.allergens, a]
                            : form.allergens.filter((x) => x !== a),
                        })
                      }
                    />
                    {a}
                  </label>
                ))}
              </div>
            </>
          )}
          <button type="submit">{authMode === 'signup' ? 'Create Account' : 'Log In'}</button>
          {authMode === 'login' && (
            <button
              type="button"
              className="secondary"
              onClick={() => setForm({ ...form, email: 'demo@twiggy.local', password: 'DemoPass!2026' })}
            >
              Fill Demo Account (demo@twiggy.local)
            </button>
          )}
        </form>
      </div>
    );
  }

  return (
    <div>
      <header className="topbar">
        <div className="brand"><span>Twiggy</span> Genie</div>
        <div className="pill-row">
          <span className="pill">{user.city}</span>
          <span className="pill">Diet: {user.diet}</span>
          <span className="pill">Allergens: {user.allergens.length ? user.allergens.join(', ') : 'none'}</span>
          <span className="pill">Budget: ₹{user.default_budget ?? '—'}</span>
          <button className="secondary" onClick={openSettings}>Profile & MCP Tokens</button>
          <button className="secondary" onClick={handleLogout}>Log out</button>
        </div>
      </header>

      <main className="workspace">
        <section className="card">
          <div className="card-header">
            <span>Genie Assistant</span>
            <button
              className="secondary"
              onClick={async () => {
                await api.resetChat('default');
                setMessages([]);
                setPendingPreview(null);
                setChatError('');
              }}
            >
              New Chat
            </button>
          </div>

          <div className="suggestions">
            {[
              'Order something spicy under ₹300 in 30 mins',
              'Kuch teekha veg mangwao under ₹300',
              'Order my usual',
              'Show my cart',
            ].map((q) => (
              <button key={q} className="secondary" onClick={() => sendMessage(q)} disabled={streaming}>
                {q}
              </button>
            ))}
          </div>

          <div className="messages">
            {messages.length === 0 && (
              <div style={{ color: 'var(--muted)', fontSize: 13 }}>
                Ask Genie to find dishes, manage your cart, preview fees &amp; ETA, and place orders safely.
              </div>
            )}
            {messages.map((m) => (
              <div key={m.id} className={`msg ${m.role}`}>
                {m.toolCalls?.length > 0 && (
                  <div className="trace-box">
                    {m.toolCalls.map((tc, i) => (
                      <details key={i} className="trace-item">
                        <summary>
                          <strong>{tc.name}</strong>
                          {tc.pending ? ' …' : tc.is_error ? <span className="badge-err">BLOCKED</span> : <span className="badge-ok">OK ({tc.duration_ms}ms)</span>}
                        </summary>
                        <pre>Args: {JSON.stringify(tc.args || {}, null, 2)}</pre>
                        {!tc.pending && <pre>{JSON.stringify(tc.result, null, 2)}</pre>}
                      </details>
                    ))}
                  </div>
                )}
                <div>{m.content || (streaming && m.role === 'assistant' ? 'Thinking...' : '')}</div>
              </div>
            ))}

            {pendingPreview && (
              <div className="preview-card">
                <strong>Order Preview — {pendingPreview.restaurant_name}</strong>
                {pendingPreview.items?.map((i) => (
                  <div key={i.dish_id}>{i.quantity} × {i.name}: ₹{i.line_total}</div>
                ))}
                <div>Deliver to: {pendingPreview.delivery_address}</div>
                <div>Total: ₹{pendingPreview.total_amount} (Subtotal ₹{pendingPreview.subtotal} + Delivery ₹{pendingPreview.delivery_fee} + GST ₹{pendingPreview.taxes}) · ETA {pendingPreview.eta_minutes} min</div>
                {pendingPreview.warnings?.map((w, i) => <div key={i} className="warn">⚠ {w}</div>)}
                <div style={{ marginTop: 8 }}>
                  <button onClick={() => sendMessage('Yes, confirm and place the order', true)} disabled={streaming}>
                    Confirm &amp; Place Order
                  </button>
                </div>
              </div>
            )}
            {chatError && <div className="error-banner">{chatError}</div>}
            <div ref={endRef} />
          </div>

          <form
            className="composer"
            onSubmit={(e) => {
              e.preventDefault();
              sendMessage(input);
            }}
          >
            <button type="button" className="secondary" onClick={startVoiceInput} disabled={streaming || listening}>
              {listening ? 'Listening...' : 'Mic'}
            </button>
            <button
              type="button"
              className="secondary"
              onClick={() => setVoiceOut((v) => !v)}
              title="Toggle spoken replies"
            >
              {voiceOut ? 'Voice On' : 'Voice Off'}
            </button>
            <input
              placeholder="Ask Genie in English or Hinglish (e.g. 'teekha paneer under 300')..."
              value={input}
              onChange={(e) => setInput(e.target.value)}
              disabled={streaming}
            />
            <button type="submit" disabled={streaming || !input.trim()}>
              {streaming ? 'Streaming...' : 'Send'}
            </button>
          </form>
        </section>

        <aside className="sidebar">
          <div className="card">
            <div className="card-header">
              <span>Live Cart ({cart.item_count})</span>
              <span>₹{cart.subtotal}</span>
            </div>
            <div className="cart-body">
              {cart.restaurant_name && <div style={{ color: 'var(--muted)' }}>From: <strong>{cart.restaurant_name}</strong></div>}
              {cart.warnings?.map((w, i) => <div key={i} className="warn">⚠ {w}</div>)}
              {cart.items.length === 0 ? (
                <div style={{ color: 'var(--muted)' }}>Your cart is empty.</div>
              ) : (
                cart.items.map((item) => (
                  <div key={item.dish_id} className="cart-row">
                    <div>
                      <div>{item.name}</div>
                      <div style={{ color: 'var(--muted)', fontSize: 11 }}>₹{item.unit_price} each · spice {item.spice_level}</div>
                    </div>
                    <div className="qty-btns">
                      <button className="secondary" onClick={() => handleCartQty(item.dish_id, item.quantity - 1)}>-</button>
                      <span>{item.quantity}</span>
                      <button className="secondary" onClick={() => handleCartQty(item.dish_id, item.quantity + 1)}>+</button>
                    </div>
                  </div>
                ))
              )}
            </div>
          </div>

          <div className="card">
            <div className="card-header">
              <span>Orders</span>
              <button className="secondary" onClick={refreshSidebar}>Refresh</button>
            </div>
            <div className="orders-body">
              {orders.length === 0 ? (
                <div style={{ color: 'var(--muted)' }}>No orders yet.</div>
              ) : (
                orders.map((o) => (
                  <div key={o.id} className="cart-row">
                    <div>
                      <div><strong>{o.restaurant_name}</strong> · ₹{o.total_amount}</div>
                      <div style={{ color: 'var(--muted)', fontSize: 11 }}>Status: <strong>{o.status}</strong> · ETA {o.eta_minutes}m</div>
                    </div>
                    {['PLACED', 'ACCEPTED'].includes(o.status) && (
                      <button className="danger" onClick={() => handleCancelOrder(o.id)}>Cancel</button>
                    )}
                  </div>
                ))
              )}
            </div>
          </div>
        </aside>
      </main>

      {showSettings && (
        <div className="modal-backdrop" onClick={() => setShowSettings(false)}>
          <div className="modal" onClick={(e) => e.stopPropagation()}>
            <h3 style={{ marginTop: 0 }}>Profile &amp; MCP Bearer Tokens</h3>
            <form className="form-grid" onSubmit={saveProfile}>
              <select value={user.city} onChange={(e) => setUser({ ...user, city: e.target.value })}>
                {CITIES.map((c) => <option key={c} value={c}>{c}</option>)}
              </select>
              <input value={user.address} onChange={(e) => setUser({ ...user, address: e.target.value })} />
              <select value={user.diet} onChange={(e) => setUser({ ...user, diet: e.target.value })}>
                {DIETS.map((d) => <option key={d} value={d}>{d}</option>)}
              </select>
              <input
                type="number"
                value={user.default_budget || ''}
                onChange={(e) => setUser({ ...user, default_budget: e.target.value })}
                placeholder="Budget (INR)"
              />
              <div className="allergen-grid">
                {ALLERGENS.map((a) => (
                  <label key={a} className="allergen-chip">
                    <input
                      type="checkbox"
                      style={{ width: 'auto' }}
                      checked={user.allergens.includes(a)}
                      onChange={(e) =>
                        setUser({
                          ...user,
                          allergens: e.target.checked
                            ? [...user.allergens, a]
                            : user.allergens.filter((x) => x !== a),
                        })
                      }
                    />
                    {a}
                  </label>
                ))}
              </div>
              <button type="submit">Save Profile</button>
            </form>

            <hr style={{ borderColor: 'var(--border)', margin: '16px 0' }} />
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 }}>
              <strong>MCP Bearer Tokens</strong>
              <button onClick={createMcpToken}>Generate Token</button>
            </div>
            {newToken && (
              <div className="preview-card" style={{ marginBottom: 10 }}>
                Copy now (shown once): <code>{newToken}</code>
              </div>
            )}
            {tokens.map((t) => (
              <div key={t.id} className="cart-row">
                <div>
                  <div>{t.name}</div>
                  <div style={{ fontSize: 11, color: 'var(--muted)' }}>
                    {t.revoked_at ? 'Revoked' : `Expires ${new Date(t.expires_at).toLocaleDateString()}`}
                  </div>
                </div>
                {!t.revoked_at && (
                  <button
                    className="danger"
                    onClick={async () => {
                      await api.revokeToken(t.id);
                      setTokens(await api.listTokens());
                    }}
                  >
                    Revoke
                  </button>
                )}
              </div>
            ))}
          </div>
        </div>
      )}
    </div>
  );
}
