// Records the three Incident Capture dashboards as 1920x1080 videos in footage/.
// Usage: node record.js <from ms> <to ms> <incident id>
// Each video starts with the page loading; footage/offsets.json says at which second the panels were ready.
const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');

const base = 'https://127.0.0.1:18443/graph';
const outDir = path.resolve(__dirname, '../footage');
const [from, to, incident] = process.argv.slice(2);
if (!from || !to || !incident) {
  console.error('usage: node record.js <from ms> <to ms> <incident id>');
  process.exit(2);
}

// Each entry: dashboard uid, seconds to hold before scrolling, total scroll in px, seconds to scroll, seconds to hold after.
const shots = [
  ['service-decision', 'atc-service-decision', 6, 300, 8, 10],
  ['incident-detail', 'atc-incident-detail', 6, 1100, 26, 6],
  ['cost-and-health', 'atc-cost-and-health', 6, 200, 6, 8],
];

async function panelsReady(page) {
  for (let i = 0; i < 90; i++) {
    for (const f of page.frames()) {
      if (await f.$('.react-grid-layout').catch(() => null)) {
        await page.waitForLoadState('networkidle', { timeout: 60000 }).catch(() => {});
        await page.waitForTimeout(4000);
        return;
      }
    }
    await page.waitForTimeout(1000);
  }
  throw new Error('no grafana panels in ' + page.url());
}

async function smoothScroll(page, px, seconds) {
  const steps = Math.max(1, Math.round(seconds * 20));
  await page.mouse.move(960, 600);
  for (let i = 0; i < steps; i++) {
    await page.mouse.wheel(0, px / steps);
    await page.waitForTimeout(50);
  }
}

(async () => {
  fs.mkdirSync(outDir, { recursive: true });
  const browser = await chromium.launch();
  const offsets = {};
  for (const [name, uid, holdBefore, px, scrollS, holdAfter] of shots) {
    const ctx = await browser.newContext({
      ignoreHTTPSErrors: true, locale: 'en-US', timezoneId: 'UTC',
      viewport: { width: 1920, height: 1080 },
      recordVideo: { dir: outDir, size: { width: 1920, height: 1080 } },
    });
    const page = await ctx.newPage();
    const t0 = Date.now();
    const r = await page.request.post(`${base}/login`, { data: { user: 'admin', password: process.env.PMM_PASS } });
    if (!r.ok()) throw new Error(`login ${r.status()}`);
    await page.goto(`${base}/d/${uid}/x?from=${from}&to=${to}&var-incident=${incident}&orgId=1&kiosk`);
    await panelsReady(page);
    offsets[name] = (Date.now() - t0) / 1000;
    await page.waitForTimeout(holdBefore * 1000);
    await smoothScroll(page, px, scrollS);
    await page.waitForTimeout(holdAfter * 1000);
    const video = page.video();
    await ctx.close();
    await video.saveAs(path.join(outDir, `${name}.webm`));
    await video.delete();
    console.log(JSON.stringify({ name, ready_s: offsets[name] }));
  }
  fs.writeFileSync(path.join(outDir, 'offsets.json'), JSON.stringify(offsets, null, 1));
  await browser.close();
})().catch(e => { console.error(e.message); process.exit(1); });
