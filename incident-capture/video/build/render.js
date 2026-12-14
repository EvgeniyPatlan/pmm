// Renders every scenes/*.html card to scenes/png/<name>.png at 1920x1080.
const { chromium } = require('playwright');
const fs = require('fs');
const path = require('path');
(async () => {
  const dir = path.resolve(__dirname, '../scenes');
  fs.mkdirSync(path.join(dir, 'png'), { recursive: true });
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1920, height: 1080 } });
  for (const f of fs.readdirSync(dir).filter(n => n.endsWith('.html'))) {
    await page.goto('file://' + path.join(dir, f));
    await page.waitForLoadState('networkidle');
    await page.screenshot({ path: path.join(dir, 'png', f.replace('.html', '.png')) });
    console.log('rendered', f);
  }
  await browser.close();
})().catch(e => { console.error(e.message); process.exit(1); });
