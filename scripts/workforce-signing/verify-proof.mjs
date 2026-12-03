#!/usr/bin/env node
// Verifies a workforce macOS release signing request against its GitHub Actions
// OIDC proof before the short-lived SAS input URL is claimed.
//
// Trust anchors are hard-coded and not configurable:
//   issuer : https://token.actions.githubusercontent.com
//   keys   : https://token.actions.githubusercontent.com/.well-known/jwks
// Only RS256 JWTs whose signature verifies against a GitHub RSA JWKS key are
// accepted. `jku`/`x5u` headers and any caller-supplied key material, issuer or
// URL are rejected; the JWKS response is fetched with redirects refused, a hard
// timeout and a small bounded read. The CLI never echoes the proof, URLs,
// claims, JWKS contents or request fields: it is silent on success and prints
// one fixed category line on stderr on failure.
//
// Usage: node scripts/workforce-signing/verify-proof.mjs <request.json>
// Exit codes: 0 valid proof; 75 proof/request expired but otherwise a trusted
// match for this request; 1 every other failure.
//
// Request (schema 1): {schema, requestId:32hex, repository, tag:'vX.Y.Z' (no leading zeros),
// commit:40hex, expiresAt:UTC ISO, inputUrl, outputUrl, sha256:64hex, proof}.
// The proof's `aud` must be 'workforce-macos-signing:' + SHA-256 over the UTF-8
// JSON array [requestId, repository, tag, commit, sha256, inputOrigin+path,
// outputUrl]. Runs only before the input SAS is claimed; no re-verification is
// done once a request has started.

import crypto from 'node:crypto';
import fs from 'node:fs/promises';
import { pathToFileURL } from 'node:url';

export const ISSUER = 'https://token.actions.githubusercontent.com';
export const JWKS_URL = `${ISSUER}/.well-known/jwks`;

export const EXIT_OK = 0;
export const EXIT_FAILED = 1;
export const EXIT_EXPIRED = 75; // expired, but otherwise a trusted match

const REPOSITORY = 'yungor-ai/yungor-workforce';
const REPOSITORY_ID = '1453804079'; // GitHub sends *id claims as strings
const REPOSITORY_OWNER_ID = '317943287';
const EVENT_NAME = 'push';
const WORKFLOW_REF_PREFIX = `${REPOSITORY}/.github/workflows/desktop-release.yml@refs/tags/`;
const AUDIENCE_PREFIX = 'workforce-macos-signing:';
const ALG = 'RS256';
const DIGEST = 'sha256';

const CAT_CONFIG = 'config';
const CAT_INVALID_REQUEST = 'invalid_request';
const CAT_UNTRUSTED = 'untrusted';
const CAT_MISMATCH = 'mismatch';
const CAT_ACTOR_NOT_ALLOWED = 'actor_not_allowed';
const CAT_NOT_YET_VALID = 'not_yet_valid';
const CAT_EXPIRED = 'expired';

// Fixed, non-configurable bounds and time windows.
const MAX_REQUEST_BYTES = 64 * 1024;
const MAX_PROOF_CHARS = 16 * 1024;
const MAX_JWKS_BYTES = 64 * 1024;
const MAX_MODULUS_B64_CHARS = 2048; // ~12 kbit RSA ceiling, bounding only
const MAX_KID_CHARS = 128;
const JWKS_TIMEOUT_MS = 5000;
const CLOCK_SKEW_MS = 60 * 1000;
const MAX_TOKEN_LIFETIME_MS = 10 * 60 * 1000; // GitHub-issued tokens live ~5 min
const MAX_UNIX_SECONDS = 4102444800; // 2100-01-01T00:00:00Z

const ISO_UTC_RE = /^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,3})?Z$/;
const B64URL_RE = /^[A-Za-z0-9_-]+$/;
const POSITIVE_INT_RE = /^[1-9][0-9]*$/;
const REQUEST_KEYS = ['schema', 'requestId', 'repository', 'tag', 'commit', 'expiresAt', 'inputUrl', 'outputUrl', 'sha256', 'proof'];

const fail = (category, exitCode = EXIT_FAILED) => ({ ok: false, category, exitCode });

function isPlainObject(value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value);
}

// Parses the WORKFORCE_RELEASE_ACTOR_IDS environment value: a comma/whitespace
// separated list of positive integers. Anything empty or malformed fails closed
// (returns null) and the caller must reject.
export function parseActorAllowlist(raw) {
  if (typeof raw !== 'string') return null;
  const fields = raw.split(/[\s,]+/).filter((field) => field.length > 0);
  if (fields.length === 0) return null;
  const allow = new Set();
  for (const field of fields) {
    if (!POSITIVE_INT_RE.test(field)) return null;
    allow.add(field);
  }
  return allow;
}

// aud = 'workforce-macos-signing:' + SHA-256(UTF-8 JSON.stringify([...])).
// The input URL contributes only origin + pathname, so SAS query rotation does
// not change the audience; everything else is bound verbatim.
export function computeAudience(request) {
  const input = new URL(request.inputUrl);
  const audInput = JSON.stringify([
    request.requestId,
    request.repository,
    request.tag,
    request.commit,
    request.sha256,
    input.origin + input.pathname,
    request.outputUrl,
  ]);
  return AUDIENCE_PREFIX + crypto.createHash(DIGEST).update(audInput, 'utf8').digest('hex');
}

function parseIsoUtcMs(value) {
  if (typeof value !== 'string' || !ISO_UTC_RE.test(value)) return null;
  const ms = Date.parse(value);
  return Number.isFinite(ms) ? ms : null;
}

function validateRequest(raw) {
  if (!isPlainObject(raw)) return null;
  const keys = Object.keys(raw);
  if (keys.length !== REQUEST_KEYS.length) return null;
  const seen = new Set(keys);
  if (seen.size !== keys.length) return null;
  for (const key of REQUEST_KEYS) {
    if (!seen.has(key)) return null;
  }
  if (raw.schema !== 1) return null;
  if (typeof raw.requestId !== 'string' || !/^[0-9a-f]{32}$/.test(raw.requestId)) return null;
  if (raw.repository !== REPOSITORY) return null;
  // Stable tag vX.Y.Z over ASCII digits; leading zeros are only allowed for "0".
  if (typeof raw.tag !== 'string' || !/^v(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)\.(0|[1-9][0-9]*)$/.test(raw.tag)) return null;
  if (typeof raw.commit !== 'string' || !/^[0-9a-f]{40}$/.test(raw.commit)) return null;
  if (typeof raw.sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(raw.sha256)) return null;
  const expiresAtMs = parseIsoUtcMs(raw.expiresAt);
  if (expiresAtMs === null) return null;
  let inputOriginPath;
  try {
    const input = new URL(raw.inputUrl);
    const output = new URL(raw.outputUrl);
    if (input.protocol !== 'https:' || output.protocol !== 'https:') return null;
    inputOriginPath = input.origin + input.pathname;
  } catch {
    return null;
  }
  if (typeof raw.proof !== 'string' || raw.proof.length === 0 || raw.proof.length > MAX_PROOF_CHARS) return null;
  return {
    requestId: raw.requestId,
    tag: raw.tag,
    commit: raw.commit,
    sha256: raw.sha256,
    expiresAtMs,
    inputOriginPath,
    proof: raw.proof,
  };
}

// Strict compact-JWS parsing: exactly three unpadded base64url segments, JSON
// objects in header/payload. `Buffer.from(..., 'base64url')` silently ignores
// invalid characters, so the charset is validated first.
function parseJwt(proof) {
  const parts = typeof proof === 'string' ? proof.split('.') : [];
  if (parts.length !== 3) return null;
  for (const part of parts) {
    if (part.length === 0 || part.length > MAX_PROOF_CHARS || !B64URL_RE.test(part)) return null;
  }
  let header;
  let payload;
  try {
    header = JSON.parse(Buffer.from(parts[0], 'base64url').toString('utf8'));
    payload = JSON.parse(Buffer.from(parts[1], 'base64url').toString('utf8'));
  } catch {
    return null;
  }
  if (!isPlainObject(header) || !isPlainObject(payload)) return null;
  return {
    header,
    payload,
    signingInput: `${parts[0]}.${parts[1]}`,
    signature: Buffer.from(parts[2], 'base64url'),
  };
}

// Picks the single trusted RSA signing JWK for a kid. Non-RSA, non-sig, wrong
// alg, wrong key_ops or oversized entries are skipped; zero or several matches
// are rejected (no dynamic key material is ever taken from the JWT itself).
export function selectJwk(jwks, kid) {
  if (!isPlainObject(jwks) || !Array.isArray(jwks.keys)) return null;
  if (typeof kid !== 'string' || kid.length === 0) return null;
  const matches = jwks.keys.filter((key) => {
    if (!isPlainObject(key)) return false;
    if (key.kty !== 'RSA' || typeof key.n !== 'string' || typeof key.e !== 'string') return false;
    if (key.kid !== kid) return false;
    if (key.use !== undefined && key.use !== 'sig') return false;
    if (key.alg !== undefined && key.alg !== ALG) return false;
    if (key.key_ops !== undefined && !(Array.isArray(key.key_ops) && key.key_ops.includes('verify'))) return false;
    return key.n.length > 0 && key.n.length <= MAX_MODULUS_B64_CHARS && key.e.length > 0 && key.e.length <= 8;
  });
  if (matches.length !== 1) return null;
  return { kty: 'RSA', n: matches[0].n, e: matches[0].e }; // drop x5c/x5t and any extra members
}

function timeoutSignal(ms) {
  if (typeof AbortSignal === 'function' && typeof AbortSignal.timeout === 'function') {
    return AbortSignal.timeout(ms);
  }
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(new Error('timeout')), ms);
  if (typeof timer.unref === 'function') timer.unref();
  return controller.signal;
}

// Reads the response body with a hard byte ceiling; never returns partial data
// on overflow. Works with web ReadableStream bodies and async iterables.
async function readBoundedUtf8(body, maxBytes) {
  const canReader = body && typeof body.getReader === 'function';
  const canIterate = body && typeof body[Symbol.asyncIterator] === 'function';
  if (!canReader && !canIterate) throw new Error('jwks_unavailable');
  const chunks = [];
  let total = 0;
  const push = (value) => {
    total += value.length;
    if (total > maxBytes) throw new Error('jwks_unavailable');
    chunks.push(Buffer.from(value));
  };
  try {
    if (canReader) {
      const reader = body.getReader();
      try {
        for (;;) {
          const { done, value } = await reader.read();
          if (done) break;
          push(value);
        }
      } finally {
        reader.releaseLock();
      }
    } else {
      for await (const chunk of body) push(chunk);
    }
  } catch (error) {
    try {
      if (typeof body.cancel === 'function') await body.cancel();
    } catch {}
    throw error;
  }
  return Buffer.concat(chunks).toString('utf8');
}

// Fetches the fixed JWKS endpoint. Redirects are refused, the request has a
// hard timeout and the response is size-bounded. Errors are generic; the URL
// and payload are never logged or included in error messages.
export async function fetchJwks(fetchImpl = globalThis.fetch, timeoutMs = JWKS_TIMEOUT_MS) {
  if (typeof fetchImpl !== 'function' || !(timeoutMs > 0)) throw new Error('jwks_unavailable');
  let response;
  try {
    response = await fetchImpl(JWKS_URL, {
      method: 'GET',
      redirect: 'error',
      headers: { accept: 'application/json' },
      signal: timeoutSignal(timeoutMs),
    });
  } catch {
    throw new Error('jwks_unavailable');
  }
  if (!response || typeof response !== 'object' || response.status !== 200 || response.ok === false) {
    throw new Error('jwks_unavailable');
  }
  const headers = response.headers;
  if (headers && typeof headers.get === 'function') {
    const contentLength = headers.get('content-length');
    if (typeof contentLength === 'string') {
      const declared = Number(contentLength);
      if (!Number.isInteger(declared) || declared < 0 || declared > MAX_JWKS_BYTES) {
        throw new Error('jwks_unavailable');
      }
    }
  }
  const text = await readBoundedUtf8(response.body, MAX_JWKS_BYTES);
  let jwks;
  try {
    jwks = JSON.parse(text);
  } catch {
    throw new Error('jwks_unavailable');
  }
  if (!isPlainObject(jwks)) throw new Error('jwks_unavailable');
  return jwks;
}

const defaultGetJwks = () => fetchJwks();

// Strict numeric unix-seconds claims (iat/nbf/exp are numbers in real tokens).
function numericClaimMs(value) {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < 0 || value > MAX_UNIX_SECONDS) return null;
  return value * 1000;
}

// Time windows are checked independently and expiry comes last, so exit 75 is
// only reachable when everything else already proved a trusted match. `exp` is
// enforced with no grace period. GitHub tokens always carry `nbf` (commonly a
// few minutes before iat), so nbf is required: missing or non-integer is
// rejected, it must not lie after exp, and a future nbf is "not yet valid".
function verifyTimes(payload, request, now) {
  const iatMs = numericClaimMs(payload.iat);
  const expMs = numericClaimMs(payload.exp);
  const nbfMs = numericClaimMs(payload.nbf);
  if (iatMs === null || expMs === null || nbfMs === null) return fail(CAT_UNTRUSTED);
  if (nbfMs > expMs) return fail(CAT_UNTRUSTED);
  if (nbfMs > now + CLOCK_SKEW_MS) return fail(CAT_NOT_YET_VALID);
  if (iatMs > now + CLOCK_SKEW_MS) return fail(CAT_UNTRUSTED);
  if (expMs <= iatMs) return fail(CAT_UNTRUSTED);
  if (expMs - iatMs > MAX_TOKEN_LIFETIME_MS) return fail(CAT_UNTRUSTED);
  if (now >= expMs || now >= request.expiresAtMs) return fail(CAT_EXPIRED, EXIT_EXPIRED);
  return null;
}

// Pure, network-free core (the JWKS source is injectable for tests). Never
// logs; returns a structured result. Production callers pass no options and get
// the fixed issuer/JWKS behavior.
export async function verifyProof(request, opts = {}) {
  try {
    const now = typeof opts.now === 'number' && Number.isFinite(opts.now) ? opts.now : Date.now();

    const normalized = validateRequest(request);
    if (!normalized) return fail(CAT_INVALID_REQUEST);

    const allow = opts.actorIds !== undefined
      ? opts.actorIds
      : parseActorAllowlist(process.env.WORKFORCE_RELEASE_ACTOR_IDS);
    if (!(allow instanceof Set) || allow.size === 0) return fail(CAT_CONFIG);

    const jwt = parseJwt(normalized.proof);
    if (!jwt) return fail(CAT_INVALID_REQUEST);

    const { header, payload } = jwt;
    if (header.alg !== ALG) return fail(CAT_UNTRUSTED);
    if (typeof header.kid !== 'string' || header.kid.length === 0 || header.kid.length > MAX_KID_CHARS) {
      return fail(CAT_UNTRUSTED);
    }
    // No dynamic key sources, no algorithm agility via `crit`; typ/x5t/kid are
    // the ordinary header members that may accompany a GitHub token.
    if ('jku' in header || 'x5u' in header || 'crit' in header) return fail(CAT_UNTRUSTED);
    if (header.typ !== undefined && header.typ !== 'JWT') return fail(CAT_UNTRUSTED);

    const getJwks = typeof opts.getJwks === 'function' ? opts.getJwks : defaultGetJwks;
    let jwks;
    try {
      jwks = await getJwks();
    } catch {
      return fail(CAT_UNTRUSTED);
    }

    const jwk = selectJwk(jwks, header.kid);
    if (!jwk) return fail(CAT_UNTRUSTED);

    let publicKey;
    try {
      publicKey = crypto.createPublicKey({ key: jwk, format: 'jwk' });
    } catch {
      return fail(CAT_UNTRUSTED);
    }
    if (publicKey.asymmetricKeyType !== 'rsa') return fail(CAT_UNTRUSTED);
    const modulusLength = publicKey.asymmetricKeyDetails?.modulusLength;
    if (typeof modulusLength === 'number' && modulusLength < 2048) return fail(CAT_UNTRUSTED);

    let signatureValid = false;
    try {
      signatureValid = crypto.verify(DIGEST, Buffer.from(jwt.signingInput, 'utf8'), publicKey, jwt.signature);
    } catch {
      return fail(CAT_UNTRUSTED);
    }
    if (!signatureValid) return fail(CAT_UNTRUSTED);

    if (payload.iss !== ISSUER) return fail(CAT_UNTRUSTED);

    // Request bindings; the *id claims are strings in real GitHub tokens.
    if (payload.repository !== REPOSITORY) return fail(CAT_MISMATCH);
    if (payload.repository_id !== REPOSITORY_ID) return fail(CAT_MISMATCH);
    if (payload.repository_owner_id !== REPOSITORY_OWNER_ID) return fail(CAT_MISMATCH);
    if (payload.event_name !== EVENT_NAME) return fail(CAT_MISMATCH);
    if (payload.ref_type !== undefined && payload.ref_type !== 'tag') return fail(CAT_MISMATCH);
    if (payload.ref !== `refs/tags/${normalized.tag}`) return fail(CAT_MISMATCH);
    if (payload.sha !== normalized.commit) return fail(CAT_MISMATCH);
    if (payload.workflow_ref !== WORKFLOW_REF_PREFIX + normalized.tag) return fail(CAT_MISMATCH);

    const expectedAudience = computeAudience(request);
    const audienceMatches = payload.aud === expectedAudience
      || (Array.isArray(payload.aud) && payload.aud.length === 1 && payload.aud[0] === expectedAudience);
    if (!audienceMatches) return fail(CAT_MISMATCH);

    if (typeof payload.actor_id !== 'string' || !POSITIVE_INT_RE.test(payload.actor_id) || !allow.has(payload.actor_id)) {
      return fail(CAT_ACTOR_NOT_ALLOWED);
    }

    const timesFailure = verifyTimes(payload, normalized, now);
    if (timesFailure) return timesFailure;

    return { ok: true };
  } catch {
    return fail(CAT_UNTRUSTED);
  }
}

const USAGE = 'verify-proof: usage: node scripts/workforce-signing/verify-proof.mjs <request.json>';

const failInvalidRequest = () => {
  process.stderr.write('verify-proof: invalid_request\n');
  return EXIT_FAILED;
};

async function main(argv) {
  if (argv.length !== 1) {
    process.stderr.write(`${USAGE}\n`);
    return EXIT_FAILED;
  }
  let text;
  try {
    text = await fs.readFile(argv[0], 'utf8');
  } catch {
    return failInvalidRequest();
  }
  if (Buffer.byteLength(text, 'utf8') > MAX_REQUEST_BYTES) return failInvalidRequest();
  let request;
  try {
    request = JSON.parse(text);
  } catch {
    return failInvalidRequest();
  }
  const result = await verifyProof(request);
  if (result.ok) return EXIT_OK;
  process.stderr.write(`verify-proof: ${result.category}\n`);
  return result.exitCode;
}

const isMain = process.argv[1] !== undefined && import.meta.url === pathToFileURL(process.argv[1]).href;
if (isMain) {
  main(process.argv.slice(2)).then(
    (code) => {
      process.exitCode = code;
    },
    () => {
      process.stderr.write('verify-proof: untrusted\n');
      process.exitCode = EXIT_FAILED;
    },
  );
}
