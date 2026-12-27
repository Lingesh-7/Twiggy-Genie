/*
 * Browser walkthrough (25 checks) against a running server.
 *   npm i playwright  (or reuse an npx cache via NODE_PATH)
 *   BASE=http://127.0.0.1:8000 node evals/ui_walkthrough.js
 * Screenshots land in $OUT (default: system temp opencode dir).
 */
let chromium;
try { ({ chromium } = require('playwright')); }
catch { ({ chromium } = require((process.env.NODE_PATH || '') + '/playwright')); }
const path = require('path');

const BASE = process.env.BASE || 'http://127.0.0.1:8000';
const OUT = process.env.OUT || 'C:\\Users\\DELL\\AppData\\Local\\Temp\\opencode';
const EXE = 'C:\\Users\\DELL\\AppData\\Local\\ms-playwright\\chromium-1243\\chrome-win64\\chrome.exe';

const results = [];
function check(label, cond, extra = '') {
  results.push({ label, ok: !!cond });
  console.log(`${cond ? 'PASS' : 'FAIL'}  ${label}${extra ? '  [' + extra + ']' : ''}`);
}

(async () => {
  const browser = await chromium.launch({ executablePath: EXE, headless: true });
  const ctx = await browser.newContext({ viewport: { width: 1360, height: 900 } });
  const page = await ctx.newPage();
  const pageErrors = [];
  page.on('pageerror', (e) => pageErrors.push(String(e)));
  page.on('console', (m) => {
    if (m.type() === 'error' && !m.text().includes('Failed to load resource')) pageErrors.push('console: ' + m.text());
  });

  const email = `ui-${Date.now()}@twiggy.in`;
  const pw = 'demo1234';

  // ---- signup as nonveg
  await page.goto(BASE, { waitUntil: 'networkidle' });
  check('auth screen visible', await page.isVisible('#authScreen'));
  check('static stylesheet loaded', await page.evaluate(() => getComputedStyle(document.querySelector('.auth-card')).borderRadius === '22px'));
  await page.click('#tabSignup');
  await page.fill('#email', email);
  await page.fill('#pw', pw);
  await page.selectOption('#authCity', 'Bengaluru');
  await page.selectOption('#authDiet', 'nonveg');
  // no budget field at signup anymore (varies per order)
  await page.click('#authSubmit');
  await page.waitForSelector('#app:not(.hidden)', { timeout: 15000 });
  await page.waitForFunction(() => document.getElementById('profileChip').textContent.includes('Non-veg'));
  check('signup nonveg -> chip', (await page.textContent('#profileChip')).includes('Non-veg'), await page.textContent('#profileChip'));

  // ---- add non-veg dish to cart as nonveg (via API, then reload)
  await page.evaluate(async () => {
    const t = localStorage.getItem('tg_token');
    const res = await fetch('/api/cart/items', {
      method: 'POST', headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + t },
      body: JSON.stringify({ dish_id: 'D0002', quantity: 1 }),
    });
    if (!res.ok) throw new Error('add failed ' + res.status);
  });
  await page.reload({ waitUntil: 'networkidle' });
  await page.waitForSelector('#app:not(.hidden)');
  await page.waitForFunction(() => document.querySelectorAll('#cart .cart-item').length === 1);
  check('nonveg cart item not flagged for nonveg user', await page.locator('#cart .cart-item.unsafe').count() === 0);

  // ---- bug repro path: switch nonveg -> veg via profile Save
  await page.selectOption('#profDiet', 'veg');
  await page.click('#saveProfileBtn');
  await page.waitForFunction(() => document.getElementById('profileMsg').textContent.includes('Saved'));
  check('save veg -> chip immediately', (await page.textContent('#profileChip')).includes('Vegetarian'), await page.textContent('#profileChip'));
  check('save veg -> summary', (await page.textContent('#profileSummary')).includes('Vegetarian'));

  // reload: does veg persist?
  await page.reload({ waitUntil: 'networkidle' });
  await page.waitForSelector('#app:not(.hidden)');
  await page.waitForFunction(() => document.getElementById('profileChip').textContent.includes('Vegetarian'));
  check('after reload chip still Vegetarian', (await page.textContent('#profileChip')).includes('Vegetarian'));
  check('after reload diet select = veg', await page.inputValue('#profDiet') === 'veg');
  const serverDiet = await page.evaluate(async () => {
    const res = await fetch('/api/profile', { headers: { Authorization: 'Bearer ' + localStorage.getItem('tg_token') } });
    return (await res.json()).diet;
  });
  check('server profile diet = veg', serverDiet === 'veg', serverDiet);

  // old non-veg cart item flagged after switch
  await page.waitForSelector('#cart .cart-item.unsafe');
  const unsafeNote = await page.textContent('#cart .cart-item.unsafe .unsafe-note');
  check('old nonveg cart item flagged unsafe', unsafeNote.includes('Not allowed for your current profile'), unsafeNote.trim());

  // preview should refuse because of unsafe item
  await page.click('#previewBtn');
  await page.waitForFunction(() => document.querySelector('#toast') && !document.querySelector('#toast').classList.contains('hidden'));
  const previewToast = await page.textContent('#toast');
  check('preview refused with unsafe cart item', /not|unsafe|diet|veg/i.test(previewToast), previewToast);

  // clear cart
  await page.click('#clearCartBtn');
  await page.waitForFunction(() => document.querySelectorAll('#cart .cart-item').length === 0);
  check('clear cart empties cart', (await page.textContent('#cart')).includes('empty'));

  // ---- chat as veg user
  await page.fill('#inp', 'order something spicy under 300 in 30 minutes, no peanuts');
  await page.click('#sendBtn');
  await page.waitForFunction(() => !document.getElementById('sendBtn').disabled, null, { timeout: 30000 });
  await page.waitForTimeout(600);
  const botReplies = await page.locator('.row-msg.bot-row .msg.bot:not(:has-text("Thinking"))').allTextContents();
  const lastReply = botReplies[botReplies.length - 1] || '';
  console.log('BOT REPLY:', JSON.stringify(lastReply.slice(0, 400)));
  check('chat replied (not Thinking)', lastReply && !lastReply.includes('Thinking'), lastReply.slice(0, 90));
  const cartAfterChat = await page.locator('#cart .cart-item').allTextContents();
  console.log('CART AFTER CHAT:', JSON.stringify(cartAfterChat));
  const nonvegNames = ['Chettinad Chicken'];
  check('no non-veg dish in veg cart after chat', !cartAfterChat.some((t) => nonvegNames.some((n) => t.includes(n))));

  await page.screenshot({ path: path.join(OUT, 'ui_desktop_chat.png'), fullPage: false });

  // ---- veg dish add -> preview -> place -> track -> cancel
  await page.evaluate(async () => {
    const t = localStorage.getItem('tg_token');
    await fetch('/api/cart', { method: 'DELETE', headers: { Authorization: 'Bearer ' + t } });
    const res = await fetch('/api/cart/items', {
      method: 'POST', headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + t },
      body: JSON.stringify({ dish_id: 'D0001', quantity: 1 }),
    });
    if (!res.ok) throw new Error('add veg failed ' + res.status);
  });
  await page.reload({ waitUntil: 'networkidle' });
  await page.waitForSelector('#app:not(.hidden)');
  await page.waitForFunction(() => document.querySelectorAll('#cart .cart-item').length === 1);
  check('veg dish present, not flagged', await page.locator('#cart .cart-item.unsafe').count() === 0);

  await page.click('#previewBtn');
  await page.waitForSelector('#previewBox:not(.hidden)');
  check('preview box shows total', (await page.textContent('#previewBox')).includes('₹343'), (await page.textContent('#previewBox')).replace(/\s+/g, ' ').slice(0, 160));
  await page.click('#placeOrderBtn');
  await page.waitForSelector('#orders .order-card', { timeout: 15000 });
  const placedText = await page.textContent('#orders');
  check('order placed appears in Orders', placedText.includes('PLACED') || placedText.includes('ACCEPTED') || placedText.includes('PREPARING'), placedText.replace(/\s+/g, ' ').slice(0, 140));
  const hadPlaceMsg = await page.evaluate(() => document.getElementById('msgs').textContent.includes('Order placed!'));
  check('bot message confirms placed order', hadPlaceMsg);
  await page.waitForTimeout(1200);
  const hasCancel = await page.locator('#orders button[data-cancel]').count();
  check('active order has cancel button', hasCancel >= 1);
  await page.screenshot({ path: path.join(OUT, 'ui_desktop_order.png'), fullPage: false });
  if (hasCancel) {
    await page.click('#orders button[data-cancel]');
    await page.waitForFunction(() => document.getElementById('orders').textContent.includes('CANCELLED'), null, { timeout: 15000 });
    check('cancel order updates status to CANCELLED', true);
  }

  // ---- suggestions panel populated
  const sugg = await page.textContent('#sugg');
  check('suggestions panel populated', sugg.length > 10 && !sugg.includes('Log in to see suggestions'), sugg.replace(/\s+/g, ' ').slice(0, 100));

  // ---- logout + login preserves veg
  await page.click('#logoutBtn');
  await page.waitForSelector('#authScreen:not(.hidden)');
  await page.fill('#email', email);
  await page.fill('#pw', pw);
  await page.click('#authSubmit');
  await page.waitForSelector('#app:not(.hidden)', { timeout: 15000 });
  await page.waitForFunction(() => document.getElementById('profileChip').textContent.includes('Vegetarian'));
  check('logout -> login keeps Vegetarian', (await page.textContent('#profileChip')).includes('Vegetarian'), await page.textContent('#profileChip'));

  // ---- existing-email signup gives helpful message
  await page.click('#logoutBtn');
  await page.waitForSelector('#authScreen:not(.hidden)');
  await page.click('#tabSignup');
  await page.fill('#email', email);
  await page.fill('#pw', pw);
  await page.click('#authSubmit');
  await page.waitForFunction(() => !document.getElementById('authError').classList.contains('hidden'));
  const authErr = await page.textContent('#authError');
  check('409 signup message is helpful', authErr.includes('already registered') && authErr.includes('Your profile'), authErr);

  // ---- mobile layout screenshot (log back in)
  await page.click('#tabLogin');
  await page.fill('#email', email);
  await page.fill('#pw', pw);
  await page.click('#authSubmit');
  await page.waitForSelector('#app:not(.hidden)');
  await page.setViewportSize({ width: 390, height: 844 });
  await page.waitForTimeout(500);
  const overflow = await page.evaluate(() => document.documentElement.scrollWidth - document.documentElement.clientWidth);
  check('mobile: no horizontal overflow', overflow <= 1, 'overflow=' + overflow);
  await page.screenshot({ path: path.join(OUT, 'ui_mobile.png'), fullPage: false });

  check('no uncaught page errors', pageErrors.length === 0, pageErrors.join(' | ').slice(0, 300));

  const failed = results.filter((r) => !r.ok);
  console.log(`\nUI CHECKS: ${results.length - failed.length}/${results.length} passed; FAILURES: ${failed.length ? failed.map((f) => f.label).join('; ') : 'none'}`);
  await browser.close();
  process.exit(failed.length ? 1 : 0);
})().catch((err) => { console.error('SCRIPT ERROR:', err); process.exit(2); });
