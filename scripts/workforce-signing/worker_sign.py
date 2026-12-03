"""Worker step 4 (macOS, the only step holding Apple secrets): import the
Developer ID identity into an ephemeral keychain, sign with the pinned
@electron/osx-sign v2 toolchain (optionsForFile: trusted allow-jit plist for
.app Contents/MacOS executables, empty entitlements for frameworks and
dylibs - hardened runtime only), verify the signature AND the embedded
entitlements, notarize (app zip and DMG), staple, and package the outer zip
(signed-app.zip + signed.dmg) under RUNNER_TEMP.

Security posture:
  - the identity hash is resolved and team-checked (Y29QZHZ797) locally
  - every subprocess is a fixed, known-trusted system tool or the pinned
    node driver run from the signer source tree (never from the bundle)
  - notarytool credentials live in the ephemeral keychain (explicit
    --keychain); deleting the keychain removes them - no reliance on a
    delete-credentials subcommand
  - decrypted p12, keychain and scratch files live in one temp dir removed
    in a finally block; secrets, URLs and request ids are never echoed
  - permanent defects raise fixed codes; the caller records a failure
    receipt only for those (transient stages retry instead)
"""
from __future__ import annotations

import base64
import binascii
import json
import os
import plistlib
import re
import secrets
import shutil
import tempfile
import zipfile

from signer import bundlecheck, common, contracts, transfer, zipguard
from signer.common import StepError

TOOL_TIMEOUT = 300
SIGN_TIMEOUT = 3600
NOTARY_TIMEOUT = 3300
PACK_TIMEOUT = 1800
NOTARY_PROFILE = "workforce-sign-notary"

_APPLE_ENV = (
    "APPLE_CERTIFICATE_BASE64",
    "APPLE_CERTIFICATE_PASSWORD",
    "APPLE_ID",
    "APPLE_APP_SPECIFIC_PASSWORD",
    "APPLE_TEAM_ID",
)

_ALLOWED_ENTITLEMENTS = frozenset(("com.apple.security.cs.allow-jit",))

_RX_IDENTITY_LINE = re.compile(
    r'^[0-9]+\)\s+([0-9A-Fa-f]{40})\s+"Developer ID Application: .*\((%s)\)"$'
    % common.TEAM_ID)

SECURITY = "/usr/bin/security"
CODESIGN = "/usr/bin/codesign"
DITTO = "/usr/bin/ditto"
HDIUTIL = "/usr/bin/hdiutil"
XCRUN = "/usr/bin/xcrun"


def _tool(args, timeout, stage, cwd=None):
    return common.run_tool(args, timeout, stage, cwd=cwd)


def _load_request():
    request_path = common.ws_path("request.json")
    if not os.path.exists(request_path):
        return None, None  # never ready; defensive no-op
    app_path = os.path.join(common.ws_path("app"), common.APP_NAME)
    if not os.path.isdir(app_path):
        # ready was true but the verify step produced no app: loud fixed
        # error, never a silent success.
        raise StepError("app-missing")
    with open(request_path, "rb") as handle:
        raw = handle.read()
    try:
        request = contracts.validate_request(raw, contracts.now_utc())
    except StepError as err:
        if err.code == "request-expired":
            return None, None
        raise
    return request, app_path


def _prepare_keychain(env, work):
    """Create an ephemeral keychain, import the p12 and return the identity
    hash of the single valid Developer ID Application cert for the team."""
    keychain = os.path.join(work, "signer.keychain-db")
    password = secrets.token_urlsafe(24)
    _tool([SECURITY, "create-keychain", "-p", password, keychain],
          TOOL_TIMEOUT, "keychain-failed")
    _tool([SECURITY, "unlock-keychain", "-p", password, keychain],
          TOOL_TIMEOUT, "keychain-failed")
    _tool([SECURITY, "set-keychain-settings", "-lut", "21600", keychain],
          TOOL_TIMEOUT, "keychain-failed")

    p12_path = os.path.join(work, "identity.p12")
    try:
        # GitHub secrets may carry legitimate CR/LF line wrapping; strip
        # whitespace before the strict decode instead of assuming one line.
        compact = "".join(env["APPLE_CERTIFICATE_BASE64"].split())
        der = base64.b64decode(compact, validate=True)
    except (ValueError, TypeError, binascii.Error):
        raise StepError("certificate-invalid")
    if not der:
        raise StepError("certificate-invalid")
    fd = os.open(p12_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(der)

    _tool([SECURITY, "import", p12_path, "-k", keychain,
           "-P", env["APPLE_CERTIFICATE_PASSWORD"],
           "-T", CODESIGN, "-T", "/usr/bin/security"],
          TOOL_TIMEOUT, "keychain-failed")
    # Original CPA-verified form (adds the codesign service and -s).
    _tool([SECURITY, "set-key-partition-list",
           "-S", "apple-tool:,apple:,codesign:", "-s", "-k", password, keychain],
          TOOL_TIMEOUT, "keychain-failed")

    # Policy name is "codesigning" (not "codesign": security exits 2 with
    # "no policy found" for that one), matching the CPA release workflow.
    out, _err = _tool([SECURITY, "find-identity", "-v", "-p", "codesigning", keychain],
                      TOOL_TIMEOUT, "keychain-failed")
    matches = []
    for line in out.decode("utf-8", "replace").splitlines():
        match = _RX_IDENTITY_LINE.match(line.strip())
        if match:
            matches.append(match.group(1))
    if not matches:
        raise StepError("identity-missing")
    if len(matches) > 1:
        raise StepError("identity-ambiguous")
    return keychain, matches[0]


def _hook_keychain_search(keychain):
    out, _err = _tool([SECURITY, "list-keychains"], TOOL_TIMEOUT, "keychain-failed")
    original = [line.strip().strip('"') for line in
                out.decode("utf-8", "replace").splitlines() if line.strip()]
    _tool([SECURITY, "list-keychains", "-s", keychain] + original,
          TOOL_TIMEOUT, "keychain-failed")
    return original


def _restore_keychain_search(original):
    if original:
        common.quiet_tool([SECURITY, "list-keychains", "-s"] + original, TOOL_TIMEOUT)


def _run_sign_driver(keychain, identity, app_path):
    """Run the pinned electron-osx-sign wrapper with cwd in the signer source
    tree so import resolution can never pick up anything from the app."""
    here = os.path.dirname(os.path.abspath(__file__))
    tools_dir = os.path.join(here, "signer-tools")
    driver = os.path.join(tools_dir, "sign-driver.mjs")
    entitlements = os.path.join(here, "entitlements.plist")
    entitlements_empty = os.path.join(here, "entitlements-empty.plist")
    trusted = (os.path.isfile(driver) and os.path.isfile(entitlements)
               and os.path.isfile(entitlements_empty))
    if not trusted:
        raise StepError("sign-failed")
    args = ["/usr/bin/env", "node", driver,
            "--app", app_path,
            "--keychain", keychain,
            "--identity", identity,
            "--entitlements", entitlements,
            "--entitlements-empty", entitlements_empty]
    _tool(args, SIGN_TIMEOUT, "sign-failed", cwd=tools_dir)


def _read_codesign_info(path, stage="app-verify-failed"):
    out, err = _tool([CODESIGN, "-dvv", path], TOOL_TIMEOUT, stage)
    text = (out + err).decode("utf-8", "replace")
    identifier = None
    team = None
    runtime = False
    for line in text.splitlines():
        if line.startswith("Identifier="):
            identifier = line.split("=", 1)[1]
        elif line.startswith("TeamIdentifier="):
            team = line.split("=", 1)[1]
        elif line.startswith("CodeDirectory v=") and "(runtime)" in line:
            runtime = True
    return identifier, team, runtime


def _verify_app(app_path):
    _tool([CODESIGN, "--verify", "--deep", "--strict", app_path],
          TOOL_TIMEOUT, "app-verify-failed")
    identifier, team, runtime = _read_codesign_info(app_path)
    if identifier != common.BUNDLE_ID or team != common.TEAM_ID or not runtime:
        raise StepError("app-verify-failed")


def _audit_entitlements(extract_root):
    """After signing, read the real embedded entitlements of every audited
    binary via `codesign --display --entitlements - --xml`.

    Rules (an all-empty pass is impossible):
      - main app + helper executables (anything under .app/Contents/MacOS)
        MUST actually carry com.apple.security.cs.allow-jit = true;
      - framework binaries and dylibs MUST carry no entitlements at all;
      - no key outside the trusted set may appear anywhere."""
    allowed = _ALLOWED_ENTITLEMENTS
    required = "com.apple.security.cs.allow-jit"
    for binary in bundlecheck.collect_executables(extract_root):
        requires_jit = "/Contents/MacOS/" in binary
        out, _err = _tool([CODESIGN, "--display", "--entitlements", "-",
                           "--xml", binary],
                          TOOL_TIMEOUT, "entitlement-audit-failed")
        text = out.decode("utf-8", "replace").strip()
        doc = None
        if text:
            try:
                parsed = plistlib.loads(text.encode("utf-8"))
            except (plistlib.InvalidFileException, ValueError):
                raise StepError("entitlement-audit-failed")
            if not isinstance(parsed, dict):
                raise StepError("entitlement-audit-failed")
            if not set(parsed.keys()) <= allowed:
                raise StepError("entitlement-audit-failed")
            doc = parsed
        if requires_jit and (doc is None or doc.get(required) is not True):
            raise StepError("entitlement-audit-failed")
        if not requires_jit and doc:
            raise StepError("entitlement-audit-failed")


def _ensure_notary_profile(env, keychain):
    _tool([XCRUN, "notarytool", "store-credentials", NOTARY_PROFILE,
           "--keychain", keychain,
           "--apple-id", env["APPLE_ID"],
           "--password", env["APPLE_APP_SPECIFIC_PASSWORD"],
           "--team-id", env["APPLE_TEAM_ID"]],
          TOOL_TIMEOUT, "notary-credentials-failed")


def _notary_submit(blob_path, keychain):
    # Tool-level failures (timeouts, Apple 5xx) are transient and retry;
    # only a definitive non-Accepted verdict is a permanent rejection.
    out, _err = _tool([XCRUN, "notarytool", "submit", blob_path, "--wait",
                       "--keychain", keychain,
                       "--keychain-profile", NOTARY_PROFILE,
                       "--output-format", "json"],
                      NOTARY_TIMEOUT, "notary-submit-failed")
    try:
        doc = json.loads(out.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        raise StepError("notary-submit-failed")
    status = doc.get("status") if isinstance(doc, dict) else None
    if not isinstance(status, str):
        raise StepError("notary-submit-failed")
    return status


def _notarize_and_staple_app(keychain, app_path, work):
    app_zip = os.path.join(work, "notarize-app.zip")
    _tool([DITTO, "-c", "-k", "--sequesterRsrc", "--keepParent",
           app_path, app_zip], PACK_TIMEOUT, "notary-zip-failed")
    if _notary_submit(app_zip, keychain) != "Accepted":
        raise StepError("notary-rejected")
    _tool([XCRUN, "stapler", "staple", app_path], NOTARY_TIMEOUT, "staple-failed")
    _tool([XCRUN, "stapler", "validate", app_path], NOTARY_TIMEOUT, "staple-validate-failed")


def _package_signed_zip(app_path, work):
    signed_zip = os.path.join(work, "signed-app.zip")
    _tool([DITTO, "-c", "-k", "--sequesterRsrc", "--keepParent",
           app_path, signed_zip], PACK_TIMEOUT, "signed-zip-failed")
    # Our own trusted output: AppleDouble metadata added by ditto
    # --sequesterRsrc is legal, anything outside the app is not.
    with zipfile.ZipFile(signed_zip) as zf:
        if not zipguard.check_output_zip(zf.infolist(), (common.APP_NAME,)):
            raise StepError("signed-zip-invalid")
    return signed_zip


def _build_and_notarize_dmg(identity, keychain, app_path, work):
    staging = os.path.join(work, "dmg-src")
    os.makedirs(staging)
    _tool([DITTO, app_path, os.path.join(staging, common.APP_NAME)],
          PACK_TIMEOUT, "dmg-failed")
    os.symlink("/Applications", os.path.join(staging, "Applications"))
    dmg = os.path.join(work, "signed.dmg")
    _tool([HDIUTIL, "create", "-volname", "AI Workforce", "-srcfolder", staging,
           "-format", "UDZO", "-ov", dmg], PACK_TIMEOUT, "dmg-failed")
    _tool([CODESIGN, "--force", "--sign", identity,
           "--keychain", keychain, "--timestamp",
           "--identifier", common.BUNDLE_ID + ".dmg", dmg],
          TOOL_TIMEOUT, "dmg-failed")
    _tool([CODESIGN, "--verify", dmg], TOOL_TIMEOUT, "dmg-verify-failed")
    identifier, team, _runtime = _read_codesign_info(dmg, stage="dmg-verify-failed")
    if team != common.TEAM_ID or identifier != common.BUNDLE_ID + ".dmg":
        raise StepError("dmg-verify-failed")
    if _notary_submit(dmg, keychain) != "Accepted":
        raise StepError("notary-rejected")
    _tool([XCRUN, "stapler", "staple", dmg], NOTARY_TIMEOUT, "staple-failed")
    _tool([XCRUN, "stapler", "validate", dmg], NOTARY_TIMEOUT, "staple-validate-failed")
    return dmg


def _package_outer(signed_zip, dmg):
    """Outer result protocol: exactly two plain files, stored byte-for-byte
    (never re-zipped via ditto --sequesterRsrc, which would add AppleDouble
    entries). The staple-bearing inner app zip and the DMG are untouched."""
    outer = common.ws_path("result.zip")
    fd = os.open(outer, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.close(fd)
    with zipfile.ZipFile(outer, "w", compression=zipfile.ZIP_STORED,
                         allowZip64=True) as zf:
        zf.write(signed_zip, "signed-app.zip")
        zf.write(dmg, "signed.dmg")
    expected = {"signed-app.zip": os.path.getsize(signed_zip),
                "signed.dmg": os.path.getsize(dmg)}
    with zipfile.ZipFile(outer) as zf:
        infos = zf.infolist()
        if len(infos) != 2:
            raise StepError("outer-zip-invalid")
        sizes = {}
        for info in infos:
            if info.is_dir() or info.filename not in expected:
                raise StepError("outer-zip-invalid")
            sizes[info.filename] = info.file_size
        if sizes != expected:
            raise StepError("outer-zip-invalid")
    size = os.path.getsize(outer)
    digest = transfer.sha256_file(outer)
    result_path = common.ws_path("result.json")
    fd = os.open(result_path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as handle:
        json.dump({"size": size, "sha256": digest}, handle)
        handle.write("\n")


def _cleanup(work, original_search):
    # Restoring the search list first, then deleting the keychain also
    # removes any notarytool credentials stored in it (--keychain scoped).
    _restore_keychain_search(original_search)
    common.quiet_tool([SECURITY, "delete-keychain",
                       os.path.join(work, "signer.keychain-db")], TOOL_TIMEOUT)
    shutil.rmtree(work, ignore_errors=True)


def run():
    request, app_path = _load_request()
    if request is None:
        print("skipped")
        return
    if request["expires_at"] <= contracts.now_utc():
        print("deadline-too-close")
        return

    env = {}
    for name in _APPLE_ENV:
        env[name] = common.require_env(name)
    if env["APPLE_TEAM_ID"] != common.TEAM_ID:
        raise StepError("team-mismatch")

    work = tempfile.mkdtemp(prefix="signwork-", dir=common.workspace_dir())
    original_search = None
    try:
        keychain, identity = _prepare_keychain(env, work)
        original_search = _hook_keychain_search(keychain)
        _run_sign_driver(keychain, identity, app_path)
        _verify_app(app_path)
        _audit_entitlements(os.path.dirname(app_path))
        # Store the notarytool profile exactly once on the ephemeral
        # keychain; both submissions share it (--keychain scoped).
        _ensure_notary_profile(env, keychain)
        _notarize_and_staple_app(keychain, app_path, work)
        signed_zip = _package_signed_zip(app_path, work)
        dmg = _build_and_notarize_dmg(identity, keychain, app_path, work)
        _package_outer(signed_zip, dmg)
        print("sign-notarize-complete")
    except StepError as err:
        if contracts.stage_is_permanent(err.code):
            try:
                fd = os.open(common.ws_path("failure"), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "w") as handle:
                    handle.write(err.code + "\n")
            except OSError:
                pass
        raise
    finally:
        _cleanup(work, original_search)


if __name__ == "__main__":
    common.entry(run)
