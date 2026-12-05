// Read-only eligibility check for the first-check-in trial. All times are UTC+8.
const base = 'https://glados.cloud';
const siteDate = time => new Date(time + 8 * 3600000).toISOString().slice(0, 10);

function dailyEntries(payload, day) {
  if (payload?.code !== 0 || !Array.isArray(payload.history)) throw new Error('ledger-format');
  const found = [];
  const seen = new Set();
  for (const row of payload.history) {
    if (!row || typeof row.business !== 'string') throw new Error('ledger-row');
    if (!/(^|[:/_-])checkin($|[:/_-])/i.test(row.business)) continue;
    const time = typeof row.time === 'number' ? row.time :
      typeof row.time === 'string' && /(?:Z|[+-]\d\d:\d\d)$/i.test(row.time) ? Date.parse(row.time) : NaN;
    if (!Number.isFinite(time) || time < 946684800000 || time > 4102444800000) throw new Error('ledger-time');
    if (siteDate(time) !== day || (row.id != null && seen.has(String(row.id)))) continue;
    if (row.id != null) seen.add(String(row.id));
    const valid = typeof row.change === 'number' || (typeof row.change === 'string' && /^\+?\d+(?:\.\d+)?$/.test(row.change.trim()));
    found.push(valid && Number.isFinite(Number(row.change)) ? Number(row.change) : null);
  }
  return found;
}

function readCookies(raw) {
  const value = raw.trim();
  const separator = value.includes('|||') ? '|||' : /[\r\n]/.test(value) ? /[\r\n]+/ : '&';
  return value.split(separator).map(c => c.trim().replace(/^(['"])(.*)\1$/, '$2').replace(/^cookie:\s*/i, '').trim()).filter(Boolean);
}

async function read(path, cookie) {
  // A manual redirect would send this Cookie outside the intended origin.
  const response = await fetch(base + path, {
    headers: { Cookie: cookie, Accept: 'application/json' },
    redirect: 'error', signal: AbortSignal.timeout(15000),
  });
  if (!response.ok) throw new Error('http-' + response.status);
  return response.json();
}

async function run() {
  const accounts = readCookies(process.env.COOKIES || '');
  if (accounts.length !== 2 || accounts[0] === accounts[1]) throw new Error('expected-two-sessions');
  const day = siteDate(Date.now());
  console.log('Site date ' + day + ' (UTC+8), read-only preflight for 2 sessions');
  for (const [index, cookie] of accounts.entries()) {
    const label = 'Account ' + (index + 1) + ': ';
    try {
      const rows = dailyEntries(await read('/api/user/points', cookie), day);
      if (siteDate(Date.now()) !== day) throw new Error('day-changed');
      if (rows.length) {
        const points = rows.every(n => n !== null) ? rows.reduce((sum, n) => sum + n, 0) : 'unknown';
        console.log(label + 'SKIPPED_ALREADY_CHECKED, recorded points=' + points + ', submissions=0');
        continue;
      }
      const challenge = await read('/api/user/checkin/challenge', cookie);
      if (challenge?.code !== 0 || !challenge.nonce || !Object.hasOwn(challenge, 'turnstile')) throw new Error('unknown-verification-state');
      const state = challenge.turnstile === false ? 'NO_TURNSTILE_DECLARED' :
        challenge.turnstile ? 'SITE_REQUIRES_TURNSTILE' : 'UNKNOWN_VERIFICATION_STATE';
      console.log(label + 'no check-in in visible ledger, ' + state + ', submissions=0');
      process.exitCode = 1; // An unread or unsigned account must not look like a successful sign-in.
    } catch (error) {
      const reason = /^(ledger-(format|row|time)|http-\d{3}|day-changed|unknown-verification-state)$/.test(error.message) ? error.message : 'read-error';
      console.log(label + 'INCONCLUSIVE, ' + reason + ', submissions=0');
      process.exitCode = 1;
    }
  }
}
await run().catch(() => { console.error('Two distinct configured sessions are required.'); process.exitCode = 1; });
