/*
 * Voice check (B5): real Chromium with fake media devices.
 *  - mic: SpeechRecognition presence + click behaviour (toast if unsupported)
 *  - tts: speechSynthesis stubbed via init script; toggling TTS on and sending
 *         a message must call speak() with the reply text.
 * Usage: BASE=http://127.0.0.1:8002 NODE_PATH=<playwright modules> node evals/ui_voice_check.js
 */
let chromium;
try { ({ chromium } = require('playwright')); }
catch { ({ chromium } = require((process.env.NODE_PATH || '') + '/playwright')); }

const BASE = process.env.BASE || 'http://127.0.0.1:8000';
const EXE = 'C:\\Users\\DELL\\AppData\\Local\\ms-playwright\\chromium-1243\\chrome-win64\\chrome.exe';
const results = [];
function check(label, cond, extra = '') {
  results.push({ label, ok: !!cond });
  console.log(`${cond ? 'PASS' : 'FAIL'}  ${label}${extra ? '  [' + extra + ']' : ''}`);
}

(async () => {
  const browser = await chromium.launch({
    executablePath: EXE, headless: true,
    args: ['--use-fake-device-for-media-stream', '--use-fake-ui-for-media-stream', '--autoplay-policy=no-user-gesture-required'],
  });
  const ctx = await browser.newContext({ permissions: ['microphone'] });
  await ctx.addInitScript(() => {
    window.__speakCalls = [];
    try {
      Object.defineProperty(window, 'speechSynthesis', {
        configurable: true,
        value: { cancel() {}, speak(u) { window.__speakCalls.push(String(u && u.text || '')); } },
      });
    } catch (e) { /* real implementation stays */ }
  });
  const page = await ctx.newPage();
  const errors = [];
  page.on('pageerror', (e) => errors.push(String(e)));

  await page.goto(BASE + '/', { waitUntil: 'domcontentloaded' });
  const token = await page.evaluate(async () => {
    const r = await fetch('/api/eval/token', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ diet: 'veg', allergens: [], city: 'Bengaluru' }),
    });
    const d = await r.json();
    localStorage.setItem('tg_token', d.token);
    localStorage.removeItem('tg_thread');
    return d.token;
  });
  check('eval token minted for voice check', !!token);
  await page.reload({ waitUntil: 'domcontentloaded' });
  await page.waitForSelector('#app:not(.hidden)', { timeout: 15000 });
  check('app loads with token', true);

  const recType = await page.evaluate(() => typeof (window.SpeechRecognition || window.webkitSpeechRecognition));
  console.log(`INFO  SpeechRecognition in headless Chromium: ${recType}`);
  await page.click('#micBtn');
  await page.waitForTimeout(1500);
  const toastAfterMic = await page.textContent('#toast').catch(() => '');
  if (recType !== 'undefined') {
    check('mic click starts listening (active button or Listening toast)',
      await page.evaluate(() => document.getElementById('micBtn').classList.contains('active'))
      || (toastAfterMic || '').includes('Listening'));
  } else {
    check('mic unsupported -> honest toast, no crash', (toastAfterMic || '').includes('Voice input'), toastAfterMic);
  }

  await page.click('#ttsBtn');
  const ttsOn = await page.evaluate(() => document.getElementById('ttsBtn').getAttribute('aria-pressed'));
  check('TTS toggle turns on', ttsOn === 'true');

  await page.fill('#inp', 'what dabeli?');
  await page.click('#sendBtn');
  await page.waitForFunction(
    () => document.getElementById('msgs').textContent.includes('Dabeli'),
    null, { timeout: 30000 });
  await page.waitForTimeout(800);
  const speakCalls = await page.evaluate(() => (window.__speakCalls || []).join(' | '));
  check('reply is spoken via speechSynthesis when TTS on', speakCalls.includes('Dabeli'), speakCalls.slice(0, 120));
  check('no uncaught page errors', errors.length === 0, errors.join('; ').slice(0, 200));

  await browser.close();
  const failed = results.filter((r) => !r.ok);
  console.log(`\nVOICE CHECKS: ${results.length - failed.length}/${results.length} passed; FAILURES: ${failed.map((f) => f.label).join(', ') || 'none'}`);
  process.exit(failed.length ? 1 : 0);
})().catch((e) => { console.error('VOICE CHECK CRASH', e); process.exit(2); });
