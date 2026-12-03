// Tests for verify-proof.mjs. All signing uses locally generated RSA keys and
// a mock JWKS/now via the pure verifyProof core; no network request happens.
// The CLI is exercised through child processes on failure paths that exit
// before any fetch.

import { test } from 'node:test';
import assert from 'node:assert/strict';
import crypto from 'node:crypto';
import { spawnSync } from 'node:child_process';
import fs from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

import {
  computeAudience,
  fetchJwks,
  ISSUER,
  JWKS_URL,
  parseActorAllowlist,
  selectJwk,
  verifyProof,
} from './verify-proof.mjs';

const SCRIPT = fileURLToPath(new URL('./verify-proof.mjs', import.meta.url));
const NOW = Date.parse('2026-12-03T00:00:00.000Z');
const REPOSITORY = 'yungor-ai/yungor-workforce';
const WORKFLOW_REF_PREFIX = `${REPOSITORY}/.github/workflows/desktop-release.yml@refs/tags/`;
const ACTORS = new Set(['1001', '2002']);

// SHA-256 itself is anchored against the well-known "abc" vector, and the
// audience formula against an explicitly spelled-out composition (which fields,
// in which order, JSON.stringify'd as an array) built independently of
// computeAudience's own URL parsing and array construction.
assert.equal(
  crypto.createHash('sha256').update('abc', 'utf8').digest('hex'),
  'ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad',
);
const AUD_INPUT = JSON.stringify([
  '0f'.repeat(16),
  'yungor-ai/yungor-workforce',
  'v0.1.2',
  '01'.repeat(20),
  'ef'.repeat(32),
  'https://acct.blob.core.windows.net/container/dir/file.dmg',
  'https://acct.blob.core.windows.net/container/out.dmg?sig=B',
]);
const AUD_DIGEST = crypto.createHash('sha256').update(AUD_INPUT, 'utf8').digest('hex');

function makeKey(kid) {
  const { publicKey, privateKey } = crypto.generateKeyPairSync('rsa', { modulusLength: 2048 });
  const exported = publicKey.export({ format: 'jwk' });
  return { privateKey, jwk: { kty: 'RSA', kid, n: exported.n, e: exported.e, use: 'sig', alg: 'RS256' } };
}

const GOOD = makeKey('kid-good');
const OTHER = makeKey('kid-other');

function baseRequest() {
  return {
    schema: 1,
    requestId: '0f'.repeat(16),
    repository: REPOSITORY,
    tag: 'v1.2.3',
    commit: '01'.repeat(20),
    expiresAt: new Date(NOW + 10 * 60_000).toISOString(),
    inputUrl: 'https://acct.blob.core.windows.net/container/dir/file.dmg?sig=A&se=2026-12-03T00:10Z',
    outputUrl: 'https://acct.blob.core.windows.net/container/out.dmg?sig=B',
    sha256: 'ef'.repeat(32),
    proof: '',
  };
}

// Claim shapes mirror a real GitHub Actions OIDC token: string *id claims,
// numeric iat/nbf/exp, plus unrelated extras (jti, run_id) that must be ignored.
function baseClaims(request, now = NOW) {
  const iat = Math.floor(now / 1000);
  return {
    iss: ISSUER,
    aud: computeAudience(request),
    repository: REPOSITORY,
    repository_id: '1453804079',
    repository_owner_id: '317943287',
    event_name: 'push',
    ref_type: 'tag',
    ref: `refs/tags/${request.tag}`,
    sha: request.commit,
    workflow_ref: `${WORKFLOW_REF_PREFIX}${request.tag}`,
    actor_id: '1001',
    iat: iat - 60,
    nbf: iat - 60,
    exp: iat + 240,
    jti: 'proof-jti',
    run_id: '910',
  };
}

function makeToken(header, payload, privateKey) {
  const signingInput = `${Buffer.from(JSON.stringify(header), 'utf8').toString('base64url')}.${Buffer.from(JSON.stringify(payload), 'utf8').toString('base64url')}`;
  const signature = crypto.sign('sha256', Buffer.from(signingInput, 'utf8'), privateKey).toString('base64url');
  return `${signingInput}.${signature}`;
}

function validOpts(overrides = {}) {
  return {
    now: NOW,
    getJwks: async () => ({ keys: [GOOD.jwk] }),
    actorIds: ACTORS,
    ...overrides,
  };
}

async function verifyCase({ requestPatch, claimPatch, headerPatch, key, opts, deleteClaims = [] } = {}) {
  const request = { ...baseRequest(), ...(requestPatch ?? {}) };
  const claims = { ...baseClaims(request), ...(claimPatch ?? {}) };
  for (const name of deleteClaims) delete claims[name];
  const header = { alg: 'RS256', kid: GOOD.jwk.kid, ...(headerPatch ?? {}) };
  request.proof = makeToken(header, claims, (key ?? GOOD).privateKey);
  return verifyProof(request, opts ?? validOpts());
}

test('accepts a correctly signed proof with real GitHub claim shapes', async () => {
  assert.deepEqual(await verifyCase(), { ok: true });
});

test('accepts absent ref_type, single-element aud array, typ/x5t headers', async () => {
  assert.deepEqual(await verifyCase({ deleteClaims: ['ref_type'], headerPatch: { typ: 'JWT', x5t: 'abc' } }), { ok: true });
  const aud = computeAudience(baseRequest());
  assert.deepEqual(await verifyCase({ claimPatch: { aud: [aud] } }), { ok: true });
});

test('accepts GitHub-style nbf minutes before iat', async () => {
  const iat = Math.floor(NOW / 1000) - 60;
  assert.deepEqual(await verifyCase({ claimPatch: { nbf: iat - 300 } }), { ok: true });
});

test('accepts version segments with zeros and multiple digits', async () => {
  assert.deepEqual(await verifyCase({ requestPatch: { tag: 'v0.0.0' } }), { ok: true });
  assert.deepEqual(await verifyCase({ requestPatch: { tag: 'v10.20.30' } }), { ok: true });
});

test('requires an integer nbf not after exp', async () => {
  assert.deepEqual(await verifyCase({ deleteClaims: ['nbf'] }), { ok: false, category: 'untrusted', exitCode: 1 }, 'nbf missing');
  assert.deepEqual(await verifyCase({ claimPatch: { nbf: '1764719940' } }), { ok: false, category: 'untrusted', exitCode: 1 }, 'nbf string');
  assert.deepEqual(await verifyCase({ claimPatch: { nbf: Math.floor(NOW / 1000) - 60.5 } }), { ok: false, category: 'untrusted', exitCode: 1 }, 'nbf fractional');
  assert.deepEqual(await verifyCase({ claimPatch: { nbf: Math.floor(NOW / 1000) + 300 } }), { ok: false, category: 'untrusted', exitCode: 1 }, 'nbf after exp');
});

test('audience binding pins the documented formula', () => {
  const request = {
    schema: 1,
    requestId: '0f'.repeat(16),
    repository: REPOSITORY,
    tag: 'v0.1.2',
    commit: '01'.repeat(20),
    expiresAt: '2026-12-03T01:00:00Z',
    inputUrl: 'https://acct.blob.core.windows.net/container/dir/file.dmg?sig=A',
    outputUrl: 'https://acct.blob.core.windows.net/container/out.dmg?sig=B',
    sha256: 'ef'.repeat(32),
    proof: 'x',
  };
  assert.equal(computeAudience(request), `workforce-macos-signing:${AUD_DIGEST}`);
  // SAS query rotation does not change the audience; path/output changes do.
  const sameQuery = computeAudience({ ...request, inputUrl: 'https://acct.blob.core.windows.net/container/dir/file.dmg?sig=ZZZ' });
  assert.equal(sameQuery, computeAudience(request));
  const otherPath = computeAudience({ ...request, inputUrl: 'https://acct.blob.core.windows.net/container/other/file.dmg?sig=A' });
  assert.notEqual(otherPath, computeAudience(request));
  const otherOutput = computeAudience({ ...request, outputUrl: 'https://acct.blob.core.windows.net/container/out.dmg?sig=C' });
  assert.notEqual(otherOutput, computeAudience(request));
});

test('rejects a tampered payload', async () => {
  const request = baseRequest();
  const header = { alg: 'RS256', kid: GOOD.jwk.kid };
  const token = makeToken(header, baseClaims(request), GOOD.privateKey);
  const [h, , s] = token.split('.');
  const forged = Buffer.from(JSON.stringify({ ...baseClaims(request), ref: 'refs/tags/v9.9.9' }), 'utf8').toString('base64url');
  request.proof = `${h}.${forged}.${s}`;
  assert.deepEqual(await verifyProof(request, validOpts()), { ok: false, category: 'untrusted', exitCode: 1 });
});

test('rejects signatures from an untrusted key', async () => {
  assert.deepEqual(await verifyCase({ key: OTHER }), { ok: false, category: 'untrusted', exitCode: 1 });
});

test('rejects non-RS256 algorithms', async () => {
  for (const alg of ['none', 'HS256', 'RS384', 'RS512', 'PS256']) {
    assert.deepEqual(await verifyCase({ headerPatch: { alg } }), { ok: false, category: 'untrusted', exitCode: 1 }, alg);
  }
});

test('rejects jku/x5u/crit header members', async () => {
  assert.deepEqual(await verifyCase({ headerPatch: { jku: 'https://attacker.example/jwks' } }), { ok: false, category: 'untrusted', exitCode: 1 });
  assert.deepEqual(await verifyCase({ headerPatch: { x5u: 'https://attacker.example/cert.pem' } }), { ok: false, category: 'untrusted', exitCode: 1 });
  assert.deepEqual(await verifyCase({ headerPatch: { crit: ['kid'] } }), { ok: false, category: 'untrusted', exitCode: 1 });
  assert.deepEqual(await verifyCase({ headerPatch: { typ: 'JOSE' } }), { ok: false, category: 'untrusted', exitCode: 1 });
});

test('rejects missing, empty or oversized kid', async () => {
  const build = async (header) => {
    const request = baseRequest();
    request.proof = makeToken(header, baseClaims(request), GOOD.privateKey);
    return verifyProof(request, validOpts());
  };
  assert.deepEqual(await build({ alg: 'RS256' }), { ok: false, category: 'untrusted', exitCode: 1 });
  assert.deepEqual(await build({ alg: 'RS256', kid: '' }), { ok: false, category: 'untrusted', exitCode: 1 });
  assert.deepEqual(await build({ alg: 'RS256', kid: 'a'.repeat(129) }), { ok: false, category: 'untrusted', exitCode: 1 });
});

test('rejects unknown kid', async () => {
  assert.deepEqual(await verifyCase({ headerPatch: { kid: 'kid-unknown' } }), { ok: false, category: 'untrusted', exitCode: 1 });
});

test('rejects ambiguous duplicate-kid JWKS entries', async () => {
  const twin = makeKey('kid-good');
  const opts = validOpts({ getJwks: async () => ({ keys: [GOOD.jwk, twin.jwk] }) });
  assert.deepEqual(await verifyCase({ opts }), { ok: false, category: 'untrusted', exitCode: 1 });
});

test('rejects JWKS without a usable RSA sig key', async () => {
  const ec = crypto.generateKeyPairSync('ec', { namedCurve: 'P-256' }).publicKey.export({ format: 'jwk' });
  const cases = {
    empty: { keys: [] },
    notKeys: {},
    keysNotArray: { keys: 'x' },
    ecOnly: { keys: [{ ...ec, kid: 'kid-good' }] },
    encUse: { keys: [{ ...GOOD.jwk, use: 'enc' }] },
    wrongAlg: { keys: [{ ...GOOD.jwk, alg: 'RS512' }] },
    signOnlyOps: { keys: [{ ...GOOD.jwk, key_ops: ['sign'] }] },
    brokenModulus: { keys: [{ ...GOOD.jwk, n: '!!' }] },
    numericModulus: { keys: [{ ...GOOD.jwk, n: 5 }] },
  };
  for (const [name, jwks] of Object.entries(cases)) {
    const opts = validOpts({ getJwks: async () => jwks });
    assert.deepEqual(await verifyCase({ opts }), { ok: false, category: 'untrusted', exitCode: 1 }, name);
  }
  const opts = validOpts({ getJwks: async () => { throw new Error('boom'); } });
  assert.deepEqual(await verifyCase({ opts }), { ok: false, category: 'untrusted', exitCode: 1 }, 'getJwks rejects');
});

test('rejects a wrong issuer', async () => {
  assert.deepEqual(await verifyCase({ claimPatch: { iss: 'https://token.actions.githubusercontent.com.evil.test' } }), { ok: false, category: 'untrusted', exitCode: 1 });
  assert.deepEqual(await verifyCase({ deleteClaims: ['iss'] }), { ok: false, category: 'untrusted', exitCode: 1 });
});

test('rejects any request binding mismatch', async () => {
  const mutations = {
    repository: 'other/repo',
    repository_id: 1453804079, // real tokens carry string ids; a number must fail
    repository_owner_id: '317943288',
    event_name: 'pull_request',
    ref: 'refs/heads/main',
    sha: 'ab'.repeat(20),
    workflow_ref: `${WORKFLOW_REF_PREFIX}v9.9.9`,
    ref_type: 'branch',
    aud: `workforce-macos-signing:${'0'.repeat(64)}`,
  };
  for (const [claim, value] of Object.entries(mutations)) {
    assert.deepEqual(await verifyCase({ claimPatch: { [claim]: value } }), { ok: false, category: 'mismatch', exitCode: 1 }, claim);
  }
  assert.deepEqual(await verifyCase({ deleteClaims: ['aud'] }), { ok: false, category: 'mismatch', exitCode: 1 }, 'aud missing');
});

test('rejects multi-element aud arrays', async () => {
  const aud = computeAudience(baseRequest());
  assert.deepEqual(await verifyCase({ claimPatch: { aud: [aud, 'other'] } }), { ok: false, category: 'mismatch', exitCode: 1 });
});

test('enforces the actor allowlist', async () => {
  assert.deepEqual(await verifyCase({ claimPatch: { actor_id: '9999' } }), { ok: false, category: 'actor_not_allowed', exitCode: 1 });
  assert.deepEqual(await verifyCase({ claimPatch: { actor_id: 1001 } }), { ok: false, category: 'actor_not_allowed', exitCode: 1 });
  assert.deepEqual(await verifyCase({ deleteClaims: ['actor_id'] }), { ok: false, category: 'actor_not_allowed', exitCode: 1 });
  assert.deepEqual(await verifyCase({ opts: validOpts({ actorIds: new Set() }) }), { ok: false, category: 'config', exitCode: 1 });
  assert.deepEqual(await verifyCase({ opts: validOpts({ actorIds: null }) }), { ok: false, category: 'config', exitCode: 1 });
});

test('expired token exits 75 when everything else matches', async () => {
  assert.deepEqual(await verifyCase({ opts: validOpts({ now: NOW + 300_000 }) }), { ok: false, category: 'expired', exitCode: 75 });
});

test('exp exactly at now counts as expired', async () => {
  assert.deepEqual(await verifyCase({ opts: validOpts({ now: NOW + 240_000 }) }), { ok: false, category: 'expired', exitCode: 75 });
});

test('expired request expiresAt exits 75 with a valid token', async () => {
  const requestPatch = { expiresAt: new Date(NOW - 1000).toISOString() };
  assert.deepEqual(await verifyCase({ requestPatch }), { ok: false, category: 'expired', exitCode: 75 });
});

test('nbf in the future is rejected as not yet valid', async () => {
  assert.deepEqual(
    await verifyCase({ claimPatch: { nbf: Math.floor(NOW / 1000) + 100 } }),
    { ok: false, category: 'not_yet_valid', exitCode: 1 },
  );
});

test('iat in the future beyond skew is rejected', async () => {
  assert.deepEqual(
    await verifyCase({ claimPatch: { iat: Math.floor(NOW / 1000) + 120 } }),
    { ok: false, category: 'untrusted', exitCode: 1 },
  );
});

test('lifetime beyond the fixed cap is rejected', async () => {
  const iat = Math.floor(NOW / 1000) - 60;
  assert.deepEqual(
    await verifyCase({ claimPatch: { iat, exp: iat + 601 } }),
    { ok: false, category: 'untrusted', exitCode: 1 },
  );
});

test('exp before iat is rejected', async () => {
  const iat = Math.floor(NOW / 1000) - 60;
  assert.deepEqual(
    await verifyCase({ claimPatch: { iat, exp: iat } }),
    { ok: false, category: 'untrusted', exitCode: 1 },
  );
});

test('rejects malformed requests before any trust work', async () => {
  const cases = [
    ['missing field', () => { const r = baseRequest(); delete r.sha256; return r; }],
    ['extra field', () => ({ ...baseRequest(), extra: 1 })],
    ['schema wrong', () => ({ ...baseRequest(), schema: 2 })],
    ['schema type', () => ({ ...baseRequest(), schema: '1' })],
    ['requestId short', () => ({ ...baseRequest(), requestId: '0f'.repeat(15) + '0' })],
    ['requestId uppercase', () => ({ ...baseRequest(), requestId: 'AB'.repeat(16) })],
    ['requestId non-hex', () => ({ ...baseRequest(), requestId: 'g'.repeat(32) })],
    ['repository mismatch', () => ({ ...baseRequest(), repository: 'other/repo' })],
    ['tag partial', () => ({ ...baseRequest(), tag: 'v1.2' })],
    ['tag no v', () => ({ ...baseRequest(), tag: '1.2.3' })],
    ['tag prerelease', () => ({ ...baseRequest(), tag: 'v1.2.3-rc1' })],
    ['tag leading zero major', () => ({ ...baseRequest(), tag: 'v01.2.3' })],
    ['tag leading zero minor', () => ({ ...baseRequest(), tag: 'v1.02.3' })],
    ['tag leading zero patch', () => ({ ...baseRequest(), tag: 'v1.2.03' })],
    ['commit short', () => ({ ...baseRequest(), commit: '01'.repeat(19) + '0' })],
    ['commit non-hex', () => ({ ...baseRequest(), commit: 'zz'.repeat(20) })],
    ['sha256 short', () => ({ ...baseRequest(), sha256: 'ef'.repeat(31) + '0' })],
    ['expiresAt no Z', () => ({ ...baseRequest(), expiresAt: '2026-12-03T00:10:00' })],
    ['expiresAt offset', () => ({ ...baseRequest(), expiresAt: '2026-12-03T00:10:00+00:00' })],
    ['expiresAt garbage', () => ({ ...baseRequest(), expiresAt: 'not-a-time' })],
    ['expiresAt numeric', () => ({ ...baseRequest(), expiresAt: NOW + 1000 })],
    ['inputUrl http', () => ({ ...baseRequest(), inputUrl: 'http://acct.blob.core.windows.net/container/dir/file.dmg' })],
    ['inputUrl garbage', () => ({ ...baseRequest(), inputUrl: 'not-a-url' })],
    ['outputUrl garbage', () => ({ ...baseRequest(), outputUrl: 'also not a url' })],
    ['proof empty', () => ({ ...baseRequest(), proof: '' })],
    ['proof two segments', () => ({ ...baseRequest(), proof: 'aaaa.bbbb' })],
    ['proof padded', () => ({ ...baseRequest(), proof: 'aaaa.bb==.cccc' })],
    ['proof too long', () => ({ ...baseRequest(), proof: `a.b.${'A'.repeat(20000)}` })],
    ['request null', () => null],
    ['request array', () => [baseRequest()]],
  ];
  for (const [name, make] of cases) {
    assert.deepEqual(await verifyProof(make(), validOpts()), { ok: false, category: 'invalid_request', exitCode: 1 }, name);
  }
});

test('actor allowlist parsing fails closed', () => {
  assert.deepEqual(parseActorAllowlist('1001'), new Set(['1001']));
  assert.deepEqual(parseActorAllowlist('1001,2002\n  3003,\t1001'), new Set(['1001', '2002', '3003']));
  assert.deepEqual(parseActorAllowlist(' 1001 , 2002 '), new Set(['1001', '2002']));
  for (const bad of ['', '  ', ',', '0', '-1', '12.5', '007', '1001,x', '1e3', '+7', null, undefined, 42, {}]) {
    assert.equal(parseActorAllowlist(bad), null, String(bad));
  }
});

test('selectJwk enforces uniqueness and the RSA sig profile', () => {
  assert.deepEqual(selectJwk({ keys: [GOOD.jwk] }, 'kid-good'), { kty: 'RSA', n: GOOD.jwk.n, e: GOOD.jwk.e });
  assert.ok(selectJwk({ keys: [{ ...GOOD.jwk, key_ops: ['verify', 'sign'] }] }, 'kid-good'));
  assert.deepEqual(selectJwk({ keys: [GOOD.jwk, OTHER.jwk] }, 'kid-good'), { kty: 'RSA', n: GOOD.jwk.n, e: GOOD.jwk.e }, 'other kid ignored, unique match selected');
  assert.equal(selectJwk({ keys: [GOOD.jwk, { ...GOOD.jwk, n: OTHER.jwk.n }] }, 'kid-good'), null, 'duplicate kid is ambiguous');
  assert.equal(selectJwk({ keys: [] }, 'kid-good'), null);
  assert.equal(selectJwk({}, 'kid-good'), null);
  assert.equal(selectJwk({ keys: 'x' }, 'kid-good'), null);
  assert.equal(selectJwk({ keys: [GOOD.jwk] }, undefined), null);
});

function fakeFetch(response) {
  const calls = [];
  const impl = async (url, init) => {
    calls.push({ url, init });
    return response;
  };
  return { impl, calls };
}

function fakeResponse(text, overrides = {}) {
  return {
    status: 200,
    ok: true,
    headers: { get: () => null },
    body: (async function* generate() {
      yield Buffer.from(text, 'utf8');
    })(),
    ...overrides,
  };
}

test('fetchJwks hits the fixed endpoint and refuses redirects', async () => {
  const { impl, calls } = fakeFetch(fakeResponse('{"keys":[]}'));
  assert.deepEqual(await fetchJwks(impl), { keys: [] });
  assert.equal(calls.length, 1);
  assert.equal(calls[0].url, JWKS_URL);
  assert.equal(calls[0].init.redirect, 'error');
  assert.ok(calls[0].init.signal);
  assert.equal(calls[0].init.headers.accept, 'application/json');
});

test('fetchJwks works against a real streaming Response', async () => {
  const { impl } = fakeFetch(new Response('{"keys":[{"kty":"RSA"}]}', { status: 200, headers: { 'content-type': 'application/json' } }));
  assert.deepEqual(await fetchJwks(impl), { keys: [{ kty: 'RSA' }] });
});

test('fetchJwks rejects non-200 and redirect responses', async () => {
  await assert.rejects(fetchJwks(fakeFetch(fakeResponse('{}', { status: 302, ok: false })).impl), { message: 'jwks_unavailable' });
  await assert.rejects(fetchJwks(fakeFetch(fakeResponse('{}', { status: 500, ok: false })).impl), { message: 'jwks_unavailable' });
});

test('fetchJwks enforces a bounded read', async () => {
  const big = JSON.stringify({ keys: [{ n: 'x'.repeat(70_000) }] });
  await assert.rejects(fetchJwks(fakeFetch(fakeResponse(big)).impl), { message: 'jwks_unavailable' });
  await assert.rejects(
    fetchJwks(fakeFetch({
      status: 200,
      ok: true,
      headers: { get: (name) => (name === 'content-length' ? '70000' : null) },
      body: (async function* generate() { yield Buffer.from('{}'); })(),
    }).impl),
    { message: 'jwks_unavailable' },
    'declared content-length over the cap',
  );
});

test('fetchJwks accepts chunked bodies within the cap', async () => {
  const response = fakeResponse('');
  response.body = (async function* generate() {
    yield Buffer.from('{"ke');
    yield Buffer.from('ys":[]}');
  })();
  assert.deepEqual(await fetchJwks(fakeFetch(response).impl), { keys: [] });
});

test('fetchJwks rejects invalid JSON', async () => {
  await assert.rejects(fetchJwks(fakeFetch(fakeResponse('{oops')).impl), { message: 'jwks_unavailable' });
});

test('fetchJwks applies its timeout', async () => {
  const impl = (url, init) => new Promise((resolve, reject) => {
    init.signal.addEventListener('abort', () => reject(new Error('timed out')), { once: true });
  });
  await assert.rejects(fetchJwks(impl, 80), { message: 'jwks_unavailable' });
});

function writeTempRequest(contents) {
  return fs.mkdtemp(path.join(os.tmpdir(), 'verify-proof-test-')).then(async (dir) => {
    const file = path.join(dir, 'request.json');
    await fs.writeFile(file, contents, 'utf8');
    return { dir, file };
  });
}

test('CLI prints fixed usage and exits 1 without arguments', () => {
  const run = spawnSync(process.execPath, [SCRIPT], { encoding: 'utf8' });
  assert.equal(run.status, 1);
  assert.match(run.stderr, /^verify-proof: usage:/);
  assert.equal(run.stdout, '');
});

test('CLI reports invalid_request for unreadable and malformed files', async () => {
  const run = spawnSync(process.execPath, [SCRIPT, path.join(os.tmpdir(), 'verify-proof-does-not-exist.json')], { encoding: 'utf8' });
  assert.equal(run.status, 1);
  assert.equal(run.stderr, 'verify-proof: invalid_request\n');

  const { dir, file } = await writeTempRequest('{oops');
  try {
    const run2 = spawnSync(process.execPath, [SCRIPT, file], { encoding: 'utf8' });
    assert.equal(run2.status, 1);
    assert.equal(run2.stderr, 'verify-proof: invalid_request\n');
    assert.equal(run2.stdout, '');
  } finally {
    await fs.rm(dir, { recursive: true, force: true });
  }
});

test('CLI fails closed on an empty actor allowlist before any network', async () => {
  const request = baseRequest();
  request.proof = makeToken({ alg: 'RS256', kid: GOOD.jwk.kid }, baseClaims(request), GOOD.privateKey);
  const { dir, file } = await writeTempRequest(JSON.stringify(request));
  try {
    const env = { ...process.env, WORKFORCE_RELEASE_ACTOR_IDS: '' };
    const run = spawnSync(process.execPath, [SCRIPT, file], { encoding: 'utf8', env });
    assert.equal(run.status, 1);
    assert.equal(run.stderr, 'verify-proof: config\n');
    assert.equal(run.stdout, '');
    // No request fields may leak into the output.
    assert.ok(!run.stderr.includes(request.requestId));
    assert.ok(!run.stderr.includes('blob.core.windows.net'));
  } finally {
    await fs.rm(dir, { recursive: true, force: true });
  }
});

test('CLI rejects structurally invalid requests before any network', async () => {
  const request = { ...baseRequest(), requestId: 'nothex' };
  const { dir, file } = await writeTempRequest(JSON.stringify(request));
  try {
    const env = { ...process.env, WORKFORCE_RELEASE_ACTOR_IDS: '1001' };
    const run = spawnSync(process.execPath, [SCRIPT, file], { encoding: 'utf8', env });
    assert.equal(run.status, 1);
    assert.equal(run.stderr, 'verify-proof: invalid_request\n');
    assert.equal(run.stdout, '');
    assert.ok(!run.stderr.includes('blob.core.windows.net'));
  } finally {
    await fs.rm(dir, { recursive: true, force: true });
  }
});
