// Browser smoke test: drives ui/index.html against `python ui/server.py --sim`. Run: node tests/ui_smoke.js [port]
const { chromium } = require('playwright');
const port = process.argv[2] || 8765, base = `http://127.0.0.1:${port}/`;
let bad = 0; const ok = (n, c, x) => { console.log((c ? 'PASS ' : 'FAIL ') + n + (c ? '' : ' :: ' + x)); if (!c) bad++; };
(async () => {
  const b = await chromium.launch(); const p = await b.newPage({ viewport: { width: 1100, height: 900 } });
  const errs = []; p.on('pageerror', e => errs.push(e.message));
  await p.goto(base); await p.waitForTimeout(1200);
  ok('profile list loaded into the datalist', (await p.$$eval('#profiles option', o => o.length)) === 3);
  await p.fill('#profile', 'dev-profile'); ok('region auto-filled from profile', (await p.inputValue('#region')) === 'ap-south-1');
  await p.fill('#cluster', 'stage-eks-01'); await p.click('#validate');
  await p.waitForSelector('#verPanel:not([hidden])', { timeout: 15000 });
  const opts = await p.$$eval('#target option', o => o.map(x => x.value)); ok('dropdown lists current + every newer version', opts.join() === '1.30,1.31,1.32,1.33,1.34,1.35', opts);
  await p.selectOption('#target', '1.34'); await p.waitForTimeout(300);
  ok('later version shows the hold message with the plan and disables Run', (await p.textContent('#hold')).includes('1.30 → 1.31 → 1.32 → 1.33 → 1.34') && await p.$eval('#run', e => e.disabled));
  await p.click('#startNext'); ok('"Start with 1.31" selects 1.31 and enables Run', (await p.$eval('#target', e => e.value)) === '1.31' && !(await p.$eval('#run', e => e.disabled)));
  await p.click('#run');
  const gates = [];
  for (;;) {
    try { await p.waitForSelector('#ap', { timeout: 20000 }); } catch (e) { break; }
    const id = (await p.textContent('.gate h2')).trim().slice(-2);
    if (gates[gates.length - 1] === id) { await p.waitForTimeout(300); continue; }
    gates.push(id);
    if (id === 'G1') {
      const r = await p.evaluate(async () => { const x = await fetch('/api/report.pdf'); return [x.status, x.headers.get('content-type'), (await x.arrayBuffer()).byteLength]; });
      ok('PDF export works at the pre-check gate', r[0] === 200 && r[1] === 'application/pdf' && r[2] > 2000, r);
      ok('summary shows components and Insights', (await p.$$eval('#comps tr', t => t.length)) >= 8 && (await p.$$eval('#ins tr', t => t.length)) >= 4);
    }
    if (id === 'G2') {
      ok('G2 Start is disabled until the cluster name is typed', await p.$eval('#ap', e => e.disabled));
      await p.fill('#confirm', 'stage-eks-01'); ok('typing the name enables Start', !(await p.$eval('#ap', e => e.disabled)));
      ok('no write calls yet at G2', (await p.textContent('#writes')) === '0');
    }
    await p.click('#ap'); await p.waitForTimeout(400);
    if (id === 'G5') break;
  }
  ok('gates appeared in order G1..G5', gates.join() === 'G1,G2,G3,G4,G5', gates);
  await p.waitForSelector('#cont', { timeout: 20000 });
  ok('finished with sign-off and a continue button', (await p.textContent('#outcome')).includes('signed off') && (await p.textContent('#cont')).includes('1.32'));
  ok('progress table lists all steps done', (await p.$$eval('#steps .pill.done', e => e.length)) >= 7);
  ok('post-check shown', (await p.$$eval('#post tr', t => t.length)) === 5);
  ok('stop button hidden when nothing is running', await p.$eval('#stop', e => e.hidden));
  await p.click('#audit'); await p.waitForTimeout(500); ok('audit chain verifies from the UI', (await p.textContent('#audres')).includes('intact'));
  await p.click('#cont'); await p.waitForFunction(() => document.querySelector('#cfacts') && document.querySelector('#cfacts').textContent.includes('1.31'), { timeout: 15000 });
  ok('continue re-validates and preselects the next version', (await p.$eval('#target', e => e.value)) === '1.32');
  await p.fill('#profile', 'expired-sso'); await p.click('#validate'); await p.waitForTimeout(2500);
  ok('expired SSO shows the login hint', (await p.textContent('#vlist')).includes('aws sso login --profile expired-sso'));
  await p.setViewportSize({ width: 390, height: 800 }); await p.waitForTimeout(300);
  ok('no horizontal scroll at phone width', !(await p.evaluate(() => document.documentElement.scrollWidth > innerWidth)));
  ok('no page errors', errs.length === 0, errs);
  await b.close(); console.log(bad ? `\n${bad} FAILED` : '\nALL PASSED'); process.exit(bad ? 1 : 0);
})();
