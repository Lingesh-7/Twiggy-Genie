/* Twiggy Genie web chat — vanilla JS, no build step. */
(() => {
  'use strict';

  const CITIES = ['Bengaluru', 'Mumbai', 'Delhi', 'Hyderabad', 'Chennai', 'Pune'];
  const DIET_LABELS = { veg: 'Vegetarian', jain: 'Jain', eggetarian: 'Eggetarian', nonveg: 'Non-veg' };
  const ALLERGEN_OPTIONS = [
    ['peanut', 'Peanut'], ['dairy', 'Dairy'], ['gluten', 'Gluten'], ['soy', 'Soy'],
    ['egg', 'Egg'], ['shellfish', 'Shellfish'], ['tree_nut', 'Tree nuts'],
  ];
  const CHIPS = [
    'order something spicy under 300 in 30 minutes, no peanuts',
    'jain food, gluten free',
    'a dessert under 150',
    'show weather suggestion',
    'my usual',
    'track my order',
  ];
  const STORAGE = { token: 'tg_token', thread: 'tg_thread' };
  const ACTIVE_STATUSES = new Set(['PLACED', 'ACCEPTED', 'PREPARING', 'OUT_FOR_DELIVERY']);

  const $ = (id) => document.getElementById(id);
  const esc = (s) => String(s ?? '').replace(/[&<>"']/g, (c) => (
    { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]
  ));
  const money = (n) => '₹' + Number(n || 0).toLocaleString('en-IN');

  let token = localStorage.getItem(STORAGE.token) || '';
  let threadId = localStorage.getItem(STORAGE.thread) || null;
  let profile = null;
  let cart = null;
  let orders = new Map();
  let streams = new Map();
  let preview = null;
  let authMode = 'login';
  let streaming = false;
  let speakAloud = false;
  let recognition = null;
  let toastTimer = null;

  // ------------------------------------------------------------------ generic helpers
  const show = (el) => el.classList.remove('hidden');
  const hide = (el) => el.classList.add('hidden');

  function toast(msg, isError = false) {
    const t = $('toast');
    t.textContent = msg;
    t.classList.toggle('error', isError);
    show(t);
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => hide(t), 3200);
  }

  function apiError(data, fallback = 'Something went wrong. Please try again.') {
    const d = data && data.detail;
    if (d === undefined || d === null) {
      if (data && data.error) return data.error.message || String(data.error);
      return fallback;
    }
    if (typeof d === 'string') return d;
    if (Array.isArray(d)) return d.map((x) => (x && (x.msg || JSON.stringify(x))) || '').join('; ') || fallback;
    return d.message || d.code || fallback;
  }

  async function api(path, { method = 'GET', body, quiet401 = false } = {}) {
    const headers = {};
    if (body !== undefined) headers['Content-Type'] = 'application/json';
    if (token) headers.Authorization = 'Bearer ' + token;
    let res;
    try {
      res = await fetch(path, {
        method, headers,
        body: body !== undefined ? JSON.stringify(body) : undefined,
      });
    } catch (err) {
      return { ok: false, status: 0, data: null, networkError: true };
    }
    let data = null;
    const text = await res.text();
    if (text) { try { data = JSON.parse(text); } catch { data = text; } }
    if (res.status === 401 && token && !quiet401) logout(true);
    return { ok: res.ok, status: res.status, data };
  }

  // ------------------------------------------------------------------ auth / session
  function clearSession() {
    streams.forEach((es) => es.close());
    streams.clear();
    orders = new Map();
    cart = null;
    profile = null;
    preview = null;
    threadId = null;
    streaming = false;
    localStorage.removeItem(STORAGE.token);
    localStorage.removeItem(STORAGE.thread);
  }

  function showAuth(message) {
    hide($('app'));
    show($('authScreen'));
    const err = $('authError');
    err.textContent = message || '';
    err.classList.toggle('hidden', !message);
    setTimeout(() => $('email').focus(), 30);
  }

  function setAuthMode(mode) {
    authMode = mode;
    $('tabLogin').classList.toggle('active', mode === 'login');
    $('tabSignup').classList.toggle('active', mode === 'signup');
    $('tabLogin').setAttribute('aria-selected', String(mode === 'login'));
    $('tabSignup').setAttribute('aria-selected', String(mode === 'signup'));
    $('signupFields').classList.toggle('hidden', mode !== 'signup');
    $('authSubmit').textContent = mode === 'login' ? 'Log in' : 'Create account';
    $('authTitle').textContent = mode === 'login' ? 'Log in' : 'Create your account';
    $('pw').setAttribute('autocomplete', mode === 'login' ? 'current-password' : 'new-password');
    $('authError').textContent = '';
    hide($('authError'));
  }

  function logout(expired = false) {
    clearSession();
    token = '';
    resetChatView();
    resetSide();
    renderChips();
    setAuthMode('login');
    showAuth(expired ? 'Your session expired. Please log in again.' : '');
  }

  async function submitAuth(ev) {
    if (ev) ev.preventDefault();
    const email = $('email').value.trim();
    const password = $('pw').value;
    const err = $('authError');
    const fail = (msg) => { err.textContent = msg; show(err); };
    if (!email || !password) return fail('Enter your email and password.');
    const body = { email, password };
    if (authMode === 'signup') {
      if (password.length < 6) return fail('Password must be at least 6 characters.');
      body.city = $('authCity').value;
      body.diet = $('authDiet').value;
      // No budget at signup: it varies per order, not per account.
    }
    const btn = $('authSubmit');
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Please wait…';
    const { ok, status, data, networkError } = await api('/api/auth/' + authMode, { method: 'POST', body, quiet401: true });
    btn.disabled = false;
    btn.textContent = label;
    if (!ok) {
      if (networkError) return fail('Cannot reach the server. Is it running?');
      if (status === 409) return fail('That email is already registered — log in instead, then change your diet/city under "Your profile".');
      if (status === 401) return fail('Invalid email or password.');
      return fail(apiError(data, 'Could not sign in.'));
    }
    token = data.token;
    localStorage.setItem(STORAGE.token, token);
    $('pw').value = '';
    threadId = null;
    localStorage.removeItem(STORAGE.thread);
    await startApp();
  }

  async function startApp() {
    show($('app'));
    hide($('authScreen'));
    resetChatView(false);
    resetSide();
    renderChips();
    const me = await api('/api/profile', { quiet401: true });
    if (!me.ok) {
      if (me.status === 401) return logout(true);
      toast(me.networkError ? 'Cannot reach the server — is it running?' : apiError(me.data, 'Could not load your profile'), true);
      return;
    }
    profile = me.data;
    populateProfile();
    renderChips();
    await loadHistory();
    await Promise.allSettled([loadCart(), loadOrders(), loadSuggestions()]);
  }

  // ------------------------------------------------------------------ profile
  function fillCitySelect(select, current) {
    const list = [...CITIES];
    if (current && !list.includes(current)) list.push(current);
    select.innerHTML = list.map((c) => `<option value="${esc(c)}">${esc(c)}</option>`).join('');
    if (current) select.value = current;
  }

  function populateProfile() {
    if (!profile) return;
    const p = profile;
    $('profDiet').value = p.diet;
    fillCitySelect($('profCity'), p.city);
    $('profBudget').value = p.budget ?? '';
    $('profAddress').value = p.address || '';
    const present = new Set(p.allergens || []);
    const opts = ALLERGEN_OPTIONS.map((o) => [...o]);
    present.forEach((a) => { if (!opts.some((o) => o[0] === a)) opts.push([a, String(a).replace(/_/g, ' ')]); });
    $('allergenBox').innerHTML = opts.map(([val, label]) => (
      `<label class="allergen-chip"><input type="checkbox" value="${esc(val)}" ${present.has(val) ? 'checked' : ''}><span>${esc(label)}</span></label>`
    )).join('');
    $('profileMsg').textContent = '';
    $('profileMsg').className = 'form-msg';
    renderProfileSummary();
  }

  function renderProfileSummary() {
    if (!profile) return;
    const p = profile;
    const alg = p.allergens || [];
    const algText = alg.length ? 'avoid ' + alg.map((a) => String(a).replace(/_/g, ' ')).join(', ') : 'no allergen filters';
    const budgetText = p.budget ? ` · budget up to ${money(p.budget)}` : ' · no budget preference';
    const summary = `${DIET_LABELS[p.diet] || p.diet} · ${algText} · ${p.city}${budgetText}`;
    $('profileSummary').textContent = summary;
    $('profileChip').textContent = `${DIET_LABELS[p.diet] || p.diet} · ${p.city}`;
    $('profileChip').title = summary + (p.address ? ' · ' + p.address : '');
  }

  async function saveProfile(ev) {
    if (ev) ev.preventDefault();
    const btn = $('saveProfileBtn');
    const msg = $('profileMsg');
    const body = {
      diet: $('profDiet').value,
      city: $('profCity').value,
      address: $('profAddress').value.trim(),
      allergens: [...$('allergenBox').querySelectorAll('input:checked')].map((i) => i.value),
    };
    const budgetVal = Number($('profBudget').value);
    if (budgetVal) body.budget = Math.max(50, budgetVal);
    const label = btn.textContent;
    btn.disabled = true;
    btn.textContent = 'Saving…';
    msg.textContent = '';
    msg.className = 'form-msg';
    const { ok, data, networkError } = await api('/api/profile', { method: 'PUT', body });
    btn.disabled = false;
    btn.textContent = label;
    if (!ok) {
      msg.textContent = networkError ? 'Network error — profile not saved.' : apiError(data, 'Could not save profile.');
      msg.className = 'form-msg error';
      return;
    }
    profile = data;
    populateProfile();
    msg.textContent = 'Saved ✓';
    msg.className = 'form-msg success';
    toast('Profile updated');
    await Promise.allSettled([loadCart(), loadSuggestions()]);
  }

  // ------------------------------------------------------------------ cart / preview
  function renderCart() {
    const box = $('cart');
    const totalEl = $('cartTotal');
    const previewBtn = $('previewBtn');
    if (!cart || !cart.items || !cart.items.length) {
      box.innerHTML = '<p class="muted">Your cart is empty. Add something from chat.</p>';
      totalEl.textContent = money(0);
      previewBtn.disabled = true;
      return;
    }
    previewBtn.disabled = false;
    totalEl.textContent = money(cart.total);
    box.innerHTML = cart.items.map((it) => {
      const unsafe = it.safe_for_user === false;
      return `<div class="cart-item ${unsafe ? 'unsafe' : ''}" data-dish="${esc(it.id)}">
        <div>
          <div class="cart-name">${esc(it.name)}</div>
          <div class="cart-meta">${money(it.price)} each</div>
        </div>
        <div class="cart-controls">
          <button class="qty-btn" type="button" data-act="dec" aria-label="Decrease ${esc(it.name)}">−</button>
          <span class="qty-num" aria-label="Quantity">${it.quantity}</span>
          <button class="qty-btn" type="button" data-act="inc" aria-label="Increase ${esc(it.name)}">+</button>
          <button class="remove-btn" type="button" data-act="remove" aria-label="Remove ${esc(it.name)}">Remove</button>
        </div>
        ${unsafe ? `<div class="unsafe-note">⚠ Not allowed for your current profile: ${esc(it.exclusion_reason || 'unsafe for your diet/allergens')}</div>` : ''}
        <div class="cart-meta" style="grid-column:1/-1;text-align:right">Line total ${money(it.line_total)}</div>
      </div>`;
    }).join('');
  }

  async function onCartClick(e) {
    const btn = e.target.closest('button[data-act]');
    if (!btn || !cart) return;
    const row = btn.closest('.cart-item');
    const dishId = row && row.dataset.dish;
    const item = (cart.items || []).find((i) => i.id === dishId);
    if (!item) return;
    const act = btn.dataset.act;
    let resp;
    if (act === 'remove' || (act === 'dec' && item.quantity <= 1)) {
      resp = await api('/api/cart/items/' + encodeURIComponent(dishId), { method: 'DELETE' });
    } else {
      const quantity = item.quantity + (act === 'inc' ? 1 : -1);
      resp = await api('/api/cart/items', { method: 'PATCH', body: { dish_id: dishId, quantity } });
    }
    if (!resp.ok) { toast(resp.networkError ? 'Network error' : apiError(resp.data), true); return; }
    cart = resp.data;
    renderCart();
    hidePreview();
  }

  async function loadCart() {
    if (!token) return;
    const r = await api('/api/cart');
    if (!r.ok) { if (!r.networkError && r.status !== 401) toast(apiError(r.data, 'Could not load cart'), true); return; }
    cart = r.data;
    renderCart();
  }

  async function clearCart() {
    if (!cart || !cart.items || !cart.items.length) { toast('Cart is already empty'); return; }
    const r = await api('/api/cart', { method: 'DELETE' });
    if (!r.ok) { toast(r.networkError ? 'Network error' : apiError(r.data, 'Could not clear cart'), true); return; }
    cart = r.data;
    renderCart();
    hidePreview();
  }

  function hidePreview() {
    preview = null;
    const box = $('previewBox');
    box.classList.add('hidden');
    box.innerHTML = '';
  }

  function showPreview(p) {
    preview = p;
    const box = $('previewBox');
    box.innerHTML = `<div class="preview-head">
        <strong>Confirm your order</strong>
        <span class="status-pill status-OUT_FOR_DELIVERY">Awaiting confirmation</span>
      </div>
      <div>${(p.items || []).map((i) => `${esc(i.name)} × ${i.quantity}`).join(' · ')}</div>
      <div><strong>Total ${money(p.total)}</strong></div>
      ${p.requires_reconfirm ? `<div class="unsafe-note" style="grid-column:auto">⚠ ${esc(p.message || 'Total is above ₹2,000 — extra confirmation required.')}</div>` : ''}
      <div class="preview-actions">
        <button id="placeOrderBtn" class="btn primary small" type="button">Place order</button>
        <button id="keepEditingBtn" class="btn ghost small" type="button">Keep editing</button>
      </div>
      <div id="previewMsg" class="form-msg"></div>`;
    box.classList.remove('hidden');
    $('placeOrderBtn').onclick = placePreviewedOrder;
    $('keepEditingBtn').onclick = hidePreview;
  }

  async function previewOrder() {
    if (!cart || !cart.items || !cart.items.length) { toast('Add something to your cart first', true); return; }
    const btn = $('previewBtn');
    btn.disabled = true;
    const r = await api('/api/cart/preview', { method: 'POST' });
    btn.disabled = false;
    if (!r.ok) {
      if (!r.networkError && r.status !== 401) toast(apiError(r.data, 'Could not preview order'), true);
      if (r.status === 422 || r.status === 409) loadCart();
      return;
    }
    showPreview(r.data);
  }

  async function placePreviewedOrder() {
    if (!preview) return;
    const btn = $('placeOrderBtn');
    const msg = $('previewMsg');
    btn.disabled = true;
    btn.textContent = 'Placing…';
    const r = await api('/api/orders', { method: 'POST', body: { confirmation_id: preview.confirmation_id } });
    if (!r.ok) {
      const code = r.data && r.data.detail && r.data.detail.code;
      if (code === 'RECONFIRM_REQUIRED') {
        toast('Total is above ₹2,000 — please confirm once more');
        await previewOrder(); // fresh preview card; its message explains the second confirmation
        return;
      }
      const text = r.networkError ? 'Network error — check Orders before trying again.' : apiError(r.data, 'Could not place order.');
      if (msg) { msg.textContent = text; msg.className = 'form-msg error'; }
      btn.disabled = false;
      btn.textContent = 'Place order';
      await Promise.allSettled([loadCart(), loadOrders()]);
      return;
    }
    hidePreview();
    await Promise.allSettled([loadOrders(), loadCart(), loadSuggestions()]);
    toast('Order placed ✓');
    addBotMessage(`Order placed! ${r.data.restaurant_name || 'Your order'} — total ${money(r.data.total)}, ETA ~${r.data.eta_minutes} min. Live status is in the Orders panel.`);
  }

  // ------------------------------------------------------------------ orders + live SSE
  const isActiveOrder = (o) => !!o && ACTIVE_STATUSES.has(o.status);

  function renderOrders() {
    const box = $('orders');
    if (!orders.size) { box.innerHTML = '<p class="muted">No orders yet. Place one from the cart or chat.</p>'; return; }
    const list = [...orders.values()].sort((a, b) => String(b.created_at || '').localeCompare(String(a.created_at || '')));
    box.innerHTML = list.map((o) => {
      const items = (o.items || []).map((i) => `${esc(i.name)} × ${i.quantity}`).join(', ');
      return `<div class="order-card" data-order="${esc(o.id)}">
        <div class="order-top">
          <span>${o.restaurant_name ? esc(o.restaurant_name) : 'Order'} <span class="order-meta">#${esc(String(o.id).slice(0, 8))}</span></span>
          <span class="status-pill status-${esc(o.status)}">${esc(String(o.status).replace(/_/g, ' '))}</span>
        </div>
        <div class="order-meta">${items || '—'}</div>
        <div class="order-meta">${money(o.total)} · ETA ~${o.eta_minutes ?? '—'} min</div>
        ${isActiveOrder(o) ? `<div class="order-actions"><button class="btn ghost small" type="button" data-cancel="${esc(o.id)}">Cancel order</button></div>` : ''}
      </div>`;
    }).join('');
  }

  function stopStream(id) {
    const es = streams.get(id);
    if (es) { es.close(); streams.delete(id); }
  }

  function subscribeOrder(id) {
    if (!token || streams.has(id) || typeof EventSource === 'undefined') return;
    const es = new EventSource(`/api/orders/${encodeURIComponent(id)}/events?access_token=${encodeURIComponent(token)}`);
    streams.set(id, es);
    es.addEventListener('status', (e) => {
      try {
        const d = JSON.parse(e.data);
        const o = orders.get(d.order_id);
        if (o) { o.status = d.status; renderOrders(); }
        if (d.status === 'DELIVERED' || d.status === 'CANCELLED') {
          stopStream(d.order_id);
          toast(`Order #${String(d.order_id).slice(0, 8)} ${String(d.status).toLowerCase()}`);
          if (o) loadOrders();
        }
      } catch (err) { console.warn('bad status event', err); }
    });
    es.onerror = () => {
      // connection dropped or server error event: stop reconnect loop and refresh via REST (fallback polling).
      stopStream(id);
      const o = orders.get(id);
      if (o && ACTIVE_STATUSES.has(o.status)) setTimeout(() => { if (token) loadOrders(); }, 4000);
    };
  }

  async function loadOrders() {
    if (!token) return;
    const r = await api('/api/orders');
    if (!r.ok) { if (!r.networkError && r.status !== 401) toast(apiError(r.data, 'Could not load orders'), true); return; }
    const list = Array.isArray(r.data) ? r.data : [];
    const next = new Map(list.map((o) => [o.id, o]));
    for (const id of [...streams.keys()]) {
      const o = next.get(id);
      if (!o || !ACTIVE_STATUSES.has(o.status)) stopStream(id);
    }
    orders = next;
    renderOrders();
    for (const o of list) if (ACTIVE_STATUSES.has(o.status)) subscribeOrder(o.id);
  }

  async function onOrdersClick(e) {
    const btn = e.target.closest('button[data-cancel]');
    if (!btn) return;
    const id = btn.dataset.cancel;
    btn.disabled = true;
    btn.textContent = 'Cancelling…';
    const r = await api(`/api/orders/${encodeURIComponent(id)}/cancel`, { method: 'POST' });
    if (!r.ok) {
      toast(r.networkError ? 'Network error' : apiError(r.data, 'Could not cancel order'), true);
      await loadOrders();
      return;
    }
    stopStream(id);
    orders.set(id, r.data);
    renderOrders();
    toast('Order cancelled');
  }

  // ------------------------------------------------------------------ suggestions + chips
  async function loadSuggestions() {
    if (!token) return;
    const box = $('sugg');
    const r = await api('/api/suggestions');
    if (!r.ok) { box.innerHTML = '<p class="muted">Suggestions unavailable right now.</p>'; return; }
    const s = r.data || {};
    let html = '';
    if (s.time_of_day) html += `<div class="sugg-line">${esc(s.time_of_day)}</div>`;
    if (s.weather) {
      const w = s.weather;
      html += `<div class="sugg-line">🌦 ${esc(w.city || '')}: ${esc(w.condition || '')}${w.temperature_c != null ? ', ' + esc(w.temperature_c) + '°C' : ''}</div>`;
    }
    if (s.weather_suggestion) html += `<div class="sugg-line">💡 ${esc(s.weather_suggestion)}</div>`;
    if (s.usual) html += `<div class="sugg-line">⭐ ${esc(s.usual.message || 'Your usual')}</div>`;
    box.innerHTML = html || '<p class="muted">No suggestions yet.</p>';
  }

  function renderChips() {
    $('chipRow').innerHTML = CHIPS.map((c) => `<button class="chip" type="button">${esc(c)}</button>`).join('');
    $('chipRow').querySelectorAll('button').forEach((b) => {
      b.onclick = () => { if (streaming) return; $('inp').value = b.textContent; sendMessage(); };
    });
  }

  // ------------------------------------------------------------------ chat
  function scrollMsgs() {
    const m = $('msgs');
    m.scrollTop = m.scrollHeight;
  }

  function addUserMessage(text) {
    const wrap = document.createElement('div');
    wrap.className = 'row-msg user-row';
    const b = document.createElement('div');
    b.className = 'msg user';
    b.textContent = text;
    wrap.appendChild(b);
    $('msgs').appendChild(wrap);
    scrollMsgs();
  }

  function addBotMessage(text, isError = false) {
    const wrap = document.createElement('div');
    wrap.className = 'row-msg bot-row';
    const b = document.createElement('div');
    b.className = 'msg bot' + (isError ? ' error' : '');
    b.textContent = text;
    wrap.appendChild(b);
    $('msgs').appendChild(wrap);
    scrollMsgs();
    return b;
  }

  function resetChatView(withGreeting = true) {
    $('msgs').innerHTML = '';
    hide($('confirmBar'));
    if (withGreeting) {
      addBotMessage("Namaste! Tell me what you crave — cuisine, budget, spice or allergens — and I'll check it against your profile before adding anything.");
    }
  }

  function renderBotTurn(text, trace) {
    const wrap = document.createElement('div');
    wrap.className = 'row-msg bot-row';
    const details = document.createElement('details');
    details.className = 'trace' + (trace && trace.length ? '' : ' hidden');
    details.innerHTML = '<summary></summary><div class="trace-lines"></div>';
    if (trace && trace.length) {
      details.querySelector('summary').textContent = `⚙ ${trace.length} step${trace.length === 1 ? '' : 's'}`;
      const box = details.querySelector('.trace-lines');
      trace.forEach((entry) => {
        const line = document.createElement('div');
        line.className = 'trace-line';
        line.textContent = '⚙ ' + (entry.tool || 'tool') + (entry.summary ? ' — ' + entry.summary : '');
        box.appendChild(line);
      });
    }
    const b = document.createElement('div');
    b.className = 'msg bot';
    b.textContent = text;
    wrap.appendChild(details);
    wrap.appendChild(b);
    $('msgs').appendChild(wrap);
  }

  async function loadHistory() {
    const qs = threadId ? `?thread_id=${encodeURIComponent(threadId)}` : '';
    const r = await api('/api/chat/history' + qs, { quiet401: true });
    if (!r.ok || !r.data || !r.data.messages || !r.data.messages.length) {
      if (r.ok && r.data && r.data.thread_id) threadId = r.data.thread_id;
      addBotMessage("Namaste! Tell me what you crave — cuisine, budget, spice or allergens — and I'll check it against your profile before adding anything.");
      return;
    }
    threadId = r.data.thread_id || threadId;
    localStorage.setItem(STORAGE.thread, threadId);
    let lastAssistant = null;
    for (const m of r.data.messages) {
      if (m.role === 'user') addUserMessage(m.text);
      else { renderBotTurn(m.text, m.trace); lastAssistant = m; }
    }
    if (lastAssistant && lastAssistant.needs_confirmation) show($('confirmBar'));
    scrollMsgs();
  }

  function resetSide() {
    cart = null;
    orders = new Map();
    hidePreview();
    renderCart();
    renderOrders();
    $('sugg').innerHTML = '<p class="muted">Log in to see suggestions.</p>';
    $('cartTotal').textContent = money(0);
    $('profileSummary').textContent = 'Loading…';
    $('profileChip').textContent = '…';
  }

  function speak(text) {
    if (!('speechSynthesis' in window)) return;
    try {
      window.speechSynthesis.cancel();
      window.speechSynthesis.speak(new SpeechSynthesisUtterance(text));
    } catch (err) { /* voice output is optional */ }
  }

  async function sendMessage(forcedText) {
    if (streaming) return;
    if (!token) { showAuth('Please log in or sign up first.'); return; }
    const inp = $('inp');
    const text = (forcedText !== undefined ? String(forcedText) : inp.value).trim();
    if (!text) return;
    streaming = true;
    $('sendBtn').disabled = true;
    hide($('confirmBar'));
    inp.value = '';
    addUserMessage(text);

    const wrap = document.createElement('div');
    wrap.className = 'row-msg bot-row';
    const details = document.createElement('details');
    details.className = 'trace hidden';
    details.innerHTML = '<summary></summary><div class="trace-lines"></div>';
    const bubble = document.createElement('div');
    bubble.className = 'msg bot';
    bubble.textContent = 'Thinking…';
    wrap.appendChild(details);
    wrap.appendChild(bubble);
    $('msgs').appendChild(wrap);
    scrollMsgs();

    let replyText = '';
    let hadToken = false;
    let doneData = null;
    let streamError = false;
    let traceCount = 0;

    const handleBlock = (block) => {
      let evt = 'message';
      let dataStr = '';
      for (const line of block.split('\n')) {
        if (line.startsWith('event:')) evt = line.slice(6).trim();
        else if (line.startsWith('data:')) dataStr += line.slice(5).trim();
      }
      if (!dataStr) return;
      let data;
      try { data = JSON.parse(dataStr); } catch { return; }
      if (evt === 'trace') {
        traceCount += 1;
        details.classList.remove('hidden');
        details.querySelector('summary').textContent = `⚙ ${traceCount} step${traceCount === 1 ? '' : 's'}`;
        const line = document.createElement('div');
        line.className = 'trace-line';
        line.textContent = '⚙ ' + (data.tool || 'tool') + (data.summary ? ' — ' + data.summary : '');
        details.querySelector('.trace-lines').appendChild(line);
      } else if (evt === 'token') {
        if (!hadToken) { hadToken = true; bubble.textContent = ''; }
        replyText += data.text || '';
        bubble.textContent = replyText;
      } else if (evt === 'done') {
        doneData = data;
      } else if (evt === 'thread') {
        if (data.thread_id) {
          threadId = data.thread_id;
          localStorage.setItem(STORAGE.thread, threadId);
        }
      } else if (evt === 'error') {
        streamError = true;
        bubble.textContent = 'Error: ' + (data.message || 'stream failed');
        bubble.classList.add('error');
      }
      scrollMsgs();
    };

    try {
      const resp = await fetch('/api/chat/stream', {
        method: 'POST',
        headers: { Authorization: 'Bearer ' + token, 'Content-Type': 'application/json' },
        body: JSON.stringify({ message: text, thread_id: threadId }),
      });
      if (!resp.ok) {
        let data = null;
        try { data = await resp.json(); } catch (err) { /* ignore */ }
        if (resp.status === 401) { logout(true); return; }
        streamError = true;
        bubble.textContent = apiError(data, `Request failed (${resp.status})`);
        bubble.classList.add('error');
      } else if (!resp.body) {
        streamError = true;
        bubble.textContent = 'Streaming is not supported by this browser.';
        bubble.classList.add('error');
      } else {
        const reader = resp.body.getReader();
        const dec = new TextDecoder();
        let buf = '';
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buf += dec.decode(value, { stream: true });
          let idx;
          while ((idx = buf.indexOf('\n\n')) >= 0) {
            handleBlock(buf.slice(0, idx));
            buf = buf.slice(idx + 2);
          }
        }
        if (buf.trim()) handleBlock(buf);
      }
    } catch (err) {
      streamError = true;
      bubble.textContent = 'Connection lost — check your network and try again.';
      bubble.classList.add('error');
    } finally {
      streaming = false;
      $('sendBtn').disabled = false;
      if (!streamError && !hadToken && !replyText) {
        bubble.textContent = '(no reply received)';
        bubble.classList.add('error');
      }
      if (doneData) {
        if (doneData.cart) { cart = doneData.cart; renderCart(); }
        if (doneData.order) {
          await loadOrders();
          const o = orders.get(doneData.order.id);
          if (o && isActiveOrder(o)) subscribeOrder(o.id);
        }
        if (doneData.needs_confirmation) show($('confirmBar'));
        else hide($('confirmBar'));
        loadCart();
        loadSuggestions();
      }
      scrollMsgs();
      if (replyText && speakAloud) speak(replyText);
    }
  }

  // ------------------------------------------------------------------ voice
  function toggleMic() {
    const Rec = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Rec) { toast('Voice input needs Chrome or Edge — please type instead', true); return; }
    const btn = $('micBtn');
    if (recognition) {
      try { recognition.stop(); } catch (err) { /* ignore */ }
      recognition = null;
      btn.classList.remove('active');
      return;
    }
    const rec = new Rec();
    recognition = rec;
    rec.lang = 'en-IN';
    rec.interimResults = false;
    $('inp').value = '';
    rec.onresult = (e) => { $('inp').value = e.results[0][0].transcript; };
    rec.onend = () => {
      recognition = null;
      btn.classList.remove('active');
      const val = $('inp').value.trim();
      if (val && !streaming) sendMessage();
    };
    rec.onerror = (e) => {
      recognition = null;
      btn.classList.remove('active');
      toast(e.error === 'not-allowed' ? 'Microphone permission denied' : 'Voice input failed — please type', true);
    };
    btn.classList.add('active');
    toast('Listening…');
    try { rec.start(); } catch (err) { rec.onerror && rec.onerror({ error: 'start-failed' }); }
  }

  function toggleTts() {
    if (!('speechSynthesis' in window)) { toast('Speech output is not supported in this browser', true); return; }
    speakAloud = !speakAloud;
    const btn = $('ttsBtn');
    btn.classList.toggle('active', speakAloud);
    btn.setAttribute('aria-pressed', String(speakAloud));
    toast(speakAloud ? 'Read replies aloud: on' : 'Read replies aloud: off');
    if (!speakAloud) { try { window.speechSynthesis.cancel(); } catch (err) { /* ignore */ } }
  }

  // ------------------------------------------------------------------ wiring
  function bind() {
    $('tabLogin').onclick = () => setAuthMode('login');
    $('tabSignup').onclick = () => setAuthMode('signup');
    $('authForm').addEventListener('submit', submitAuth);
    $('logoutBtn').onclick = () => logout(false);
    $('profileForm').addEventListener('submit', saveProfile);
    $('composer').addEventListener('submit', (e) => { e.preventDefault(); sendMessage(); });
    $('confirmYes').onclick = () => { hide($('confirmBar')); sendMessage('yes'); };
    $('confirmNo').onclick = () => { hide($('confirmBar')); sendMessage('no'); };
    $('clearCartBtn').onclick = clearCart;
    $('previewBtn').onclick = previewOrder;
    $('cart').addEventListener('click', onCartClick);
    $('orders').addEventListener('click', onOrdersClick);
    $('micBtn').onclick = toggleMic;
    $('ttsBtn').onclick = toggleTts;
  }

  (async function init() {
    bind();
    setAuthMode('login');
    if (token) {
      const me = await api('/api/profile', { quiet401: true });
      if (me.ok) { profile = me.data; await startApp(); return; }
      token = '';
      localStorage.removeItem(STORAGE.token);
    }
    resetChatView();
    resetSide();
    renderChips();
    setAuthMode('login');
    showAuth('');
  })();
})();
