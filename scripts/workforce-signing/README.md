# workforce-sign: private macOS signing worker

Signs and notarizes the private `yungor-ai/yungor-workforce` **AI Workforce**
universal Electron app using this public repo's Apple Development ID, driven
by a source-less private queue. Nothing about the private inputs or
credentials ever appears in workflow logs, artifacts, releases or argv.

## Queue contract (schema=1)

Queue repo: `yungor-ai/workforce-macos-signing-queue` (private, no code is
ever executed from it). Access only via GitHub App short-lived tokens
(`vars.WORKFORCE_SIGNING_APP_ID`, `secrets.WORKFORCE_SIGNING_APP_KEY`, owner
`yungor-ai`, repositories `workforce-macos-signing-queue`) and the Contents /
Git Data HTTPS API. No SSH deploy keys, no git checkout of the queue.

`request.json` — exact fields, no extras, no instructions:

| field      | value                                          |
| ---------- | ---------------------------------------------- |
| schema     | required, strictly the int 1                   |
| requestId  | 32 lowercase hex                               |
| repository | `yungor-ai/yungor-workforce` (fixed)           |
| tag        | `vX.Y.Z` strict stable semver (ASCII decimal)  |
| commit     | 40 lowercase hex                               |
| expiresAt  | UTC ISO-8601, 0 < expiry − now ≤ 24 h          |
| inputUrl   | SAS GET, https + 443, `.blob.core.windows.net` or `.actions.githubusercontent.com`, ≤ 8192 chars; producer may refresh its query in place |
| outputUrl  | SAS PUT, same host rules, different target     |
| sha256     | 64 lowercase hex digest of the input zip       |
| proof      | bounded (≤ 16384 chars, matching verify-proof.mjs) signing-entitlement proof; verified by the independently-contributed `verify-proof.mjs` (fixed GitHub JWKS, actor ids from `vars.WORKFORCE_RELEASE_ACTOR_IDS`, exit codes 0/75/1) on the Mac before download/processing/signing |

Stable identity fingerprint (what makes a request *this* request):
`SHA256(UTF8(JSON.stringify([requestId, repository, tag, commit, sha256,
inputUrl.origin+pathname, outputUrl])))`. Refreshed proof text or input SAS
queries do not change it; the receipt CAS guard and the refresh re-fetch
path compare fingerprints, never raw bytes.

`receipt.json` — written only by this worker, compare-and-swap on `main`
(re-read latest ref, single-parent fast-forward commit touching only
receipt.json, no force, 422 races retry):

- complete: `{"schema":1,"requestId","status":"complete","size","sha256"}`
  (size = exact uploaded bytes, sha256 = outer zip digest), written only
  after a successful SAS PUT.
- failed: `{"schema":1,"requestId","status":"failed","message"}` where
  message is a fixed permanent stage (`contracts.PERMANENT_STAGES`), written
  only for deterministic failures **of a proof-verified queue item**
  (bundle/sign/notarize/verify defects). Everything refreshable or transient
  — download failures, expired proofs, expired input SAS, queue/network
  problems, deadlines — is never recorded as a permanent failure.

Dedupe & no-op rules: a request whose receipt is `complete`/`failed` is
skipped. The Mac only boots when triage (ubuntu) found a pending, unexpired,
undeduped request; on the Mac, `worker_prepare` re-fetches, validates, and
requires `verify-proof.mjs` to exit 0 (an expired proof triggers exactly one
re-fetch of the newest queued request/proof) before emitting `ready=true`.
Every expensive step (download, extract, npm ci, signing, token minting,
publish, failure recording) is gated on `ready`, so expired / refreshed /
settled requests are reliable no-ops.

## Input handling

Input is a bare `ditto -c -k --keepParent` zip, root exactly
`AI Workforce.app`, verified against the request sha256, streamed with a
5 GiB cap and network timeouts trimmed to the time remaining before
`expiresAt`. `zipguard.py` plans every entry before touching disk: absolute
paths, traversal, backslashes, duplicates, casefold collisions, AppleDouble
(`__MACOSX`, `._*`), encrypted or oddly compressed entries, unsafe types,
oversize/overcount, symlink ancestor penetration (casefolded, including
parents traversing another symlink), absolute/escaping/looping symlinks are
all rejected. The 14 real framework links of the Electron 45 build
(`Versions/Current -> A`, `Resources/Libraries/Helpers/`binary
`-> Versions/Current/...`) are supported. Extraction happens into a
brand-new directory; afterwards every symlink is re-resolved on disk
(`realpath` containment, dangling/self-loop rejection) to guard against
case-insensitive filesystem aliasing. `bundlecheck.py` then verifies
identifiers (`com.yungor.workforce`), names, version `0.1.0 == tag`, the
four real helpers (untyped `com.yungor.workforce.helper` plus
`.GPU/.Plugin/.Renderer`, exact ids and executable basenames,
`CFBundleShortVersionString` may be absent), the Electron Framework +
Mantle/ReactiveObjC/Squirrel layout, every nested `Info.plist` executable
declaration (framework plists at `Versions/A/Resources/Info.plist`, binaries
at `Versions/A/<name>`), absence of provisioning profiles, and `lipo -archs`
per file reporting exactly arm64 + x86_64. Nothing from the bundle is ever
executed.

## Signing

Pinned toolchain: `@electron/osx-sign@2.7.2` (exact `package.json` +
`package-lock.json` under `signer-tools/`, installed with
`npm ci --ignore-scripts --no-audit --no-fund`; driver
`signer-tools/sign-driver.mjs`, cwd always inside the signer source tree).

Apple secrets (`APPLE_CERTIFICATE_BASE64/PASSWORD`, `APPLE_ID`,
`APPLE_APP_SPECIFIC_PASSWORD`, `APPLE_TEAM_ID` — team must be `Y29QZHZ797`)
are mounted on the single "Sign, notarize and package" step only, which runs
only for `ready` requests. Signing uses the v2 `optionsForFile` API:
`.app` `Contents/MacOS` executables (main app + helpers) receive the trusted
`entitlements.plist` (`com.apple.security.cs.allow-jit` only), frameworks and
dylibs receive `entitlements-empty.plist` (hardened runtime only), so no
third-party entitlements survive from the input; the signer's walk also
emits `.app` bundle directories themselves, which receive the allow-jit
plist as well (codesign seals the whole bundle from that invocation). After
signing, the embedded entitlements of every audited binary are read back
(`codesign --display --entitlements - --xml`): main/helper executables must
actually carry `com.apple.security.cs.allow-jit = true`, framework binaries
and dylibs must carry none, and no key outside the trusted set may appear.
`codesign --verify --deep --strict` plus identifier/team/runtime checks,
then notarytool submit --wait (Accepted required) — credentials stored in
the ephemeral keychain via explicit `--keychain`, so deleting the keychain
removes them — and stapler staple + validate, for the app and for the DMG
(Applications link included, UDZO, codesigned). The outer result zip is
written directly with Python `zipfile` (stored, no AppleDouble) and must
contain exactly `signed-app.zip` and `signed.dmg` at their original sizes;
the staple-bearing inner app zip keeps its ditto-produced resource-fork
metadata. One Azure Put Blob (`x-ms-blob-type: BlockBlob`, exact
Content-Length, streamed, 5 GiB cap) lands on the output SAS before
`expiresAt`; only then is the complete receipt written. No artifacts,
releases or public writes; no untrusted file names, notary logs, URLs or
request ids in output — every failure is a fixed `StepError` code.

## Schedule

`*/15 * * * *` plus a no-input `workflow_dispatch`; gated to
`liuzelei/cpa-usage-menu-bar@main`; `contents: read`; fixed non-preempting
concurrency. Triage runs on `ubuntu-latest`; `macos-15` boots only for a
pending, unexpired, undeduped request.

## Tests

```bash
python3 -m unittest discover -s scripts/workforce-signing/tests \
    -t scripts/workforce-signing -v
```

Offline unit tests cover the request/receipt contract (schema, proof bounds,
fullmatch regexes, fingerprint stability), URL guard (real signed Azure
URLs, fragment semantics, length bounds), zip planning/extraction, the
on-disk link audit, the trusted output-zip checker, bundle checks against a
real-layout fixture, the proof-CLI bridge, and the queue CAS flow (fingerprint
guard, real LF-wrapped Contents API base64).

`verify-proof.mjs` and its test are contributed independently and are wired,
not modified, here.

## Pinned actions

| action                        | commit                                   | version |
| ----------------------------- | ---------------------------------------- | ------- |
| actions/checkout              | `08c6903cd8c0fde910a37f88322edcfb5dd907a8` | v5.0.0  |
| actions/create-github-app-token | `f418cff399f7aef4c2f0ad47e25ca7a6abbdd6fc` | v3.4.0  |
| actions/setup-node            | `49933ea5288caeca8642d1e84afbd3f7d6820020` | v4.4.0  |
