// Thin, audited wrapper around the pinned @electron/osx-sign for the
// workforce signing worker. Runs from the signer source tree only.
//
// argv: --app <path> --keychain <path> --identity <sha1>
//       --entitlements <trusted plist> --entitlements-empty <empty plist>
//
// v2 API note: entitlements/hardenedRuntime are PerFileSignOptions, so they
// are assigned via optionsForFile. The signer's walk also emits the .app
// bundle directories themselves (main app + 4 helpers), and codesign on a
// bundle directory seals the whole bundle - so those paths MUST receive the
// trusted allow-jit plist too, otherwise the final bundle signing would
// overwrite the per-binary entitlements with empty ones and V8 cannot start:
//   - the verified main .app path and any .app directory -> allow-jit plist
//   - .app Contents/MacOS executables                    -> allow-jit plist
//   - frameworks / dylibs                                -> empty entitlements
//     (hardened runtime only; no third-party entitlements survive)
// Output discipline: prints only 'sign-ok' or 'sign-failed'; the sign
// library's error object is never echoed.
import { sign } from "@electron/osx-sign";

function argValue(name) {
  const index = process.argv.indexOf(name);
  if (index === -1 || index + 1 >= process.argv.length) return null;
  return process.argv[index + 1];
}

const app = argValue("--app");
const keychain = argValue("--keychain");
const identity = argValue("--identity");
const entitlements = argValue("--entitlements");
const entitlementsEmpty = argValue("--entitlements-empty");

if (!app || !keychain || !identity || !entitlements || !entitlementsEmpty) {
  console.error("sign-driver-usage");
  process.exit(3);
}

const APP_EXECUTABLE = /\/Contents\/MacOS\/[^/]+$/;
const APP_BUNDLE_DIR = /\.app$/;

try {
  await sign({
    app,
    keychain,
    identity,
    platform: "darwin",
    identityValidation: false, // the worker validated the identity hash + team itself
    preEmbedProvisioningProfile: false,
    preAutoEntitlements: false,
    strictVerify: true,
    optionsForFile: (filePath) => ({
      hardenedRuntime: true,
      entitlements:
        filePath === app || APP_BUNDLE_DIR.test(filePath) || APP_EXECUTABLE.test(filePath)
          ? entitlements
          : entitlementsEmpty,
    }),
  });
  console.log("sign-ok");
} catch (err) {
  console.error("sign-failed");
  process.exit(1);
}
