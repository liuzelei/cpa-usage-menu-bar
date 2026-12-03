"""Focused tests for the extracted-bundle structural verification, built on
the real Electron 45 layout of AI Workforce 0.1.0 (four helpers incl. the
untyped one, Mantle/ReactiveObjC/Squirrel frameworks, framework plists at
Versions/A/Resources/Info.plist)."""
import os
import plistlib
import tempfile
import unittest

from signer import bundlecheck
from signer.common import StepError

APP = "AI Workforce.app"
UNIVERSAL = frozenset(("arm64", "x86_64"))

HELPERS = (
    ("AI Workforce Helper.app", "com.yungor.workforce.helper",
     "AI Workforce Helper"),
    ("AI Workforce Helper (GPU).app", "com.yungor.workforce.helper.GPU",
     "AI Workforce Helper (GPU)"),
    ("AI Workforce Helper (Plugin).app", "com.yungor.workforce.helper.Plugin",
     "AI Workforce Helper (Plugin)"),
    ("AI Workforce Helper (Renderer).app", "com.yungor.workforce.helper.Renderer",
     "AI Workforce Helper (Renderer)"),
)
EXTRA_FRAMEWORKS = (("Mantle.framework", "Mantle"),
                    ("Squirrel.framework", "Squirrel"),
                    ("ReactiveObjC.framework", "ReactiveObjC"))


def dump_plist(path, doc):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        plistlib.dump(doc, handle)


def write_file(path, data=b"\x00bin\x00", mode=0o755):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "wb") as handle:
        handle.write(data)
    os.chmod(path, mode)


def helper_plist_doc(kind_dir, helper_id, exec_name):
    # Mirrors the real helper plists: CFBundleShortVersionString may be
    # absent and CFBundleName is "Electron Helper" - neither is checked.
    return {
        "CFBundleDisplayName": exec_name,
        "CFBundleExecutable": exec_name,
        "CFBundleIdentifier": helper_id,
        "CFBundleName": "Electron Helper",
        "CFBundlePackageType": "APPL",
        "CFBundleVersion": "999",
    }


def build_bundle(root, tag="0.1.0"):
    app = os.path.join(root, APP)
    contents = os.path.join(app, "Contents")
    write_file(os.path.join(contents, "MacOS", "AI Workforce"))
    write_file(os.path.join(contents, "PkgInfo"), data=b"APPL????", mode=0o644)
    dump_plist(os.path.join(contents, "Info.plist"), {
        "CFBundleIdentifier": "com.yungor.workforce",
        "CFBundleName": "AI Workforce",
        "CFBundleExecutable": "AI Workforce",
        "CFBundleShortVersionString": tag,
    })

    frameworks = os.path.join(contents, "Frameworks")

    framework = os.path.join(frameworks, "Electron Framework.framework")
    version_a = os.path.join(framework, "Versions", "A")
    write_file(os.path.join(version_a, "Electron Framework"))
    os.makedirs(os.path.join(version_a, "Helpers"), exist_ok=True)
    os.makedirs(os.path.join(version_a, "Libraries"), exist_ok=True)
    os.makedirs(os.path.join(version_a, "Resources"), exist_ok=True)
    dump_plist(os.path.join(version_a, "Resources", "Info.plist"), {
        "CFBundleIdentifier": "com.github.Electron.framework",
        "CFBundleExecutable": "Electron Framework",
    })
    os.symlink("A", os.path.join(framework, "Versions", "Current"))
    for link_name, link_target in (
            ("Electron Framework", "Versions/Current/Electron Framework"),
            ("Resources", "Versions/Current/Resources"),
            ("Libraries", "Versions/Current/Libraries"),
            ("Helpers", "Versions/Current/Helpers")):
        os.symlink(link_target, os.path.join(framework, link_name))

    for fw, binary in EXTRA_FRAMEWORKS:
        fw_dir = os.path.join(frameworks, fw)
        fw_a = os.path.join(fw_dir, "Versions", "A")
        write_file(os.path.join(fw_a, binary))
        os.makedirs(os.path.join(fw_a, "Resources"), exist_ok=True)
        dump_plist(os.path.join(fw_a, "Resources", "Info.plist"), {
            "CFBundleIdentifier": "com.electron." + fw.split(".")[0].lower(),
            "CFBundleExecutable": binary,
        })
        os.symlink("A", os.path.join(fw_dir, "Versions", "Current"))
        os.symlink("Versions/Current/Resources", os.path.join(fw_dir, "Resources"))
        os.symlink("Versions/Current/" + binary, os.path.join(fw_dir, binary))

    for kind_dir, helper_id, exec_name in HELPERS:
        helper_contents = os.path.join(frameworks, kind_dir, "Contents")
        write_file(os.path.join(helper_contents, "MacOS", exec_name))
        dump_plist(os.path.join(helper_contents, "Info.plist"),
                   helper_plist_doc(kind_dir, helper_id, exec_name))
    return app


class BundleCheckTest(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name
        self.addCleanup(self._tmp.cleanup)

    @staticmethod
    def universal_runner(paths):
        return {path: set(UNIVERSAL) for path in paths}

    def check(self, tag="v0.1.0", arch_runner=None):
        if arch_runner is None:
            arch_runner = self.universal_runner
        return bundlecheck.check_layout(self.root, tag, arch_runner=arch_runner)

    def test_valid_bundle_passes(self):
        build_bundle(self.root)
        self.check()

    def test_rejects_version_mismatch(self):
        build_bundle(self.root, tag="0.1.1")
        with self.assertRaises(StepError) as ctx:
            self.check()
        self.assertEqual(ctx.exception.code, "bundle-version")

    def test_rejects_wrong_identifier(self):
        build_bundle(self.root)
        plist_path = os.path.join(self.root, APP, "Contents", "Info.plist")
        with open(plist_path, "rb") as handle:
            doc = plistlib.load(handle)
        doc["CFBundleIdentifier"] = "com.evil.workforce"
        dump_plist(plist_path, doc)
        with self.assertRaises(StepError) as ctx:
            self.check()
        self.assertEqual(ctx.exception.code, "bundle-identity")

    def test_rejects_missing_helper(self):
        build_bundle(self.root)
        os.rename(
            os.path.join(self.root, APP, "Contents", "Frameworks",
                         "AI Workforce Helper (GPU).app"),
            os.path.join(self.root, APP, "Contents", "Frameworks",
                         "AI Workforce Other Helper.app"))
        with self.assertRaises(StepError) as ctx:
            self.check()
        self.assertEqual(ctx.exception.code, "bundle-missing")

    def test_rejects_wrong_helper_identifier(self):
        build_bundle(self.root)
        plist_path = os.path.join(self.root, APP, "Contents", "Frameworks",
                                  "AI Workforce Helper (GPU).app",
                                  "Contents", "Info.plist")
        doc = helper_plist_doc("x", "com.yungor.workforce.helper.gpu.lower",
                               "AI Workforce Helper (GPU)")
        dump_plist(plist_path, doc)
        with self.assertRaises(StepError) as ctx:
            self.check()
        self.assertEqual(ctx.exception.code, "bundle-identity")

    def test_rejects_wrong_helper_executable_name(self):
        build_bundle(self.root)
        plist_path = os.path.join(self.root, APP, "Contents", "Frameworks",
                                  "AI Workforce Helper (GPU).app",
                                  "Contents", "Info.plist")
        doc = helper_plist_doc("x", "com.yungor.workforce.helper.GPU",
                               "../../escape")
        dump_plist(plist_path, doc)
        with self.assertRaises(StepError) as ctx:
            self.check()
        self.assertEqual(ctx.exception.code, "bundle-exec-unsafe")

    def test_rejects_missing_helper_executable(self):
        build_bundle(self.root)
        os.unlink(os.path.join(self.root, APP, "Contents", "Frameworks",
                               "AI Workforce Helper (GPU).app", "Contents",
                               "MacOS", "AI Workforce Helper (GPU)"))
        with self.assertRaises(StepError) as ctx:
            self.check()
        self.assertEqual(ctx.exception.code, "bundle-exec-missing")

    def test_rejects_provisioning_profile(self):
        build_bundle(self.root)
        write_file(os.path.join(self.root, APP, "Contents",
                                "embedded.provisionprofile"), data=b"profile")
        with self.assertRaises(StepError) as ctx:
            self.check()
        self.assertEqual(ctx.exception.code, "bundle-provisionprofile")

    def test_rejects_unsafe_executable_declaration_in_extra_plist(self):
        build_bundle(self.root)
        helper = os.path.join(self.root, APP, "Contents", "Frameworks",
                              "AI Workforce Helper (Renderer).app", "Contents")
        dump_plist(os.path.join(helper, "Info.plist"), {
            "CFBundleIdentifier": "com.yungor.workforce.helper.Renderer",
            "CFBundleExecutable": "AI Workforce Helper (Renderer)",
        })
        os.unlink(os.path.join(helper, "MacOS", "AI Workforce Helper (Renderer)"))
        with self.assertRaises(StepError) as ctx:
            self.check()
        self.assertEqual(ctx.exception.code, "bundle-exec-missing")

    def test_architectures_checked_per_file(self):
        build_bundle(self.root)
        with self.assertRaises(StepError) as ctx:
            # every binary universal except one -> bundle-arch
            def runner(paths):
                result = {path: set(UNIVERSAL) for path in paths}
                result[paths[1]] = {"arm64"}
                return result
            self.check(arch_runner=runner)
        self.assertEqual(ctx.exception.code, "bundle-arch")

    def test_rejects_merged_arch_set_semantics(self):
        # A runner that reports the union across files must NOT pass when an
        # individual binary lacks x86_64.
        build_bundle(self.root)
        with self.assertRaises(StepError) as ctx:
            def runner(paths):
                union = set(UNIVERSAL)
                return {path: {"arm64"} if path is paths[0] else union
                        for path in paths}
            self.check(arch_runner=runner)
        self.assertEqual(ctx.exception.code, "bundle-arch")

    def test_rejects_corrupted_plist(self):
        build_bundle(self.root)
        path = os.path.join(self.root, APP, "Contents", "Info.plist")
        with open(path, "wb") as handle:
            handle.write(b"<not a plist>")
        with self.assertRaises(StepError) as ctx:
            self.check()
        self.assertEqual(ctx.exception.code, "bundle-plist")

    def test_rejects_missing_bundle(self):
        os.makedirs(self.root, exist_ok=True)
        with self.assertRaises(StepError) as ctx:
            self.check()
        self.assertEqual(ctx.exception.code, "bundle-missing")

    def test_collect_executables_covers_app_and_frameworks(self):
        build_bundle(self.root)
        binaries = bundlecheck.collect_executables(self.root)
        names = {os.path.basename(path) for path in binaries}
        self.assertIn("AI Workforce", names)
        self.assertIn("Electron Framework", names)
        self.assertIn("Mantle", names)
        for _dir, _id, exec_name in HELPERS:
            self.assertIn(exec_name, names)


if __name__ == "__main__":
    unittest.main()
