// Runs inside the Playwright container started by cleanroom.py --screenshots.
// Opens the three imported dashboards in the real Grafana UI, reports every panel that shows an error or no data, and writes PNG files.
// BASE: the Grafana URL (anonymous admin, throwaway), OUT: the directory for the PNG files.
import { chromium } from 'playwright';

const base = process.env.BASE;
const out = process.env.OUT;
const WIDTH = 1600;
const dashboards = [
  { uid: 'localworker', slug: 'localworker', top: 935 },
  { uid: 'localworker-engine', slug: 'localworker-engine', top: 935, section: 'Model (inference engine)' },
  { uid: 'localworker-requests', slug: 'localworker-requests', top: 1085 },
];
const NO_DATA = ['no data yet', 'no requests in this range', 'No data'];

const browser = await chromium.launch({ args: ['--no-sandbox', '--font-render-hinting=none'] });
let failed = 0;
for (const d of dashboards) {
  const page = await browser.newPage({ viewport: { width: WIDTH, height: 1000 } });
  const consoleErrors = [];
  page.on('pageerror', (e) => consoleErrors.push(String(e).slice(0, 200)));
  const meta = await (await page.request.get(`${base}/api/dashboards/uid/${d.uid}`)).json();
  const panels = meta.dashboard.panels.filter((p) => p.type !== 'row');
  const bottom = Math.max(...meta.dashboard.panels.map((p) => p.gridPos.y + p.gridPos.h));
  const height = Math.round(bottom * 38 + 260);
  await page.setViewportSize({ width: WIDTH, height });
  await page.goto(`${base}/d/${d.uid}?orgId=1&from=now-6h&to=now&theme=dark&refresh=&kiosk&_dash.hideTimePicker=false&_dash.hideVariables=false&_dash.hideLinks=true`, { waitUntil: 'domcontentloaded' });
  // wait until every panel has finished loading
  const deadline = Date.now() + 90000;
  while (Date.now() < deadline) {
    const loading = await page.locator('[aria-label="Panel loading bar"]').count();
    const headers = await page.locator('[data-testid^="data-testid Panel header"]').count();
    if (loading === 0 && headers >= panels.length) break;
    await page.waitForTimeout(1000);
  }
  await page.waitForTimeout(4000);
  const report = await page.evaluate((noData) => {
    const res = [];
    for (const h of document.querySelectorAll('[data-testid^="data-testid Panel header"]')) {
      const title = h.getAttribute('data-testid').replace('data-testid Panel header ', '');
      const box = h.closest('[data-viz-panel-key]') || h.parentElement.parentElement;
      const text = box.innerText || '';
      res.push({
        title,
        error: !!box.querySelector('[data-testid="data-testid Panel status error"]'),
        noData: noData.some((s) => text.includes(s)),
      });
    }
    return res;
  }, NO_DATA);
  const bad = report.filter((r) => r.error || r.noData);
  console.log(`${d.uid}: ${report.length} panels in the page (${panels.length} expected), ${bad.length} with an error or no data`);
  for (const b of bad) console.log(`  PANEL ${b.title}: ${b.error ? 'error' : 'no data'}`);
  if (report.length !== panels.length) { console.log(`  expected ${panels.length} panels, found ${report.length}`); failed++; }
  if (bad.length) failed++;
  if (consoleErrors.length) console.log('  page errors:', consoleErrors.join(' | '));
  await page.screenshot({ path: `${out}/${d.slug}-full.png` });
  await page.screenshot({ path: `${out}/${d.slug}-top.png`, clip: { x: 0, y: 0, width: WIDTH, height: d.top } });
  if (d.section) {
    // a second picture of the row that is specific to this dashboard (the engine panels), 1000 px high from the row title
    const row = meta.dashboard.panels.find((p) => p.type === 'row' && p.title === d.section);
    if (row) await page.screenshot({ path: `${out}/${d.slug}-section.png`, clip: { x: 0, y: Math.max(0, row.gridPos.y * 38 - 30), width: WIDTH, height: 1000 } });
  }
  await page.close();
}
await browser.close();
process.exit(failed ? 1 : 0);
