"""Focused tests for the audited zip boundary enforcement, the trusted
output-zip checker, and the on-disk symlink audit."""
import os
import tempfile
import unittest
import zipfile
from unittest import mock

from signer import zipguard
from signer.common import StepError

APP = "AI Workforce.app"


class FakeEntry(object):
    def __init__(self, filename, file_size=0, flag_bits=0, mode=0o100644,
                 compress_type=8, link=None):
        self.filename = filename
        self.file_size = len(link.encode("utf-8")) if link is not None else file_size
        self.flag_bits = flag_bits
        self.mode = mode
        self.external_attr = (mode << 16)
        self.compress_type = compress_type
        self._link = link

    def is_dir(self):
        return self.filename.endswith("/")


def reader(entry):
    return (entry._link or "").encode("utf-8")


def good_entries():
    return [
        FakeEntry(APP + "/", mode=0o040755),
        FakeEntry(APP + "/Contents/", mode=0o040755),
        FakeEntry(APP + "/Contents/Info.plist", file_size=10),
    ]


def expect_rejection(test, entries, code):
    with test.assertRaises(StepError) as ctx:
        zipguard.plan_entries(entries, reader)
    test.assertEqual(ctx.exception.code, code)


class PlanValidationTest(unittest.TestCase):
    def test_good_minimal_plan(self):
        plan = zipguard.plan_entries(good_entries(), reader)
        self.assertEqual(len(plan.dirs), 2)
        self.assertEqual(len(plan.files), 1)
        self.assertEqual(plan.files[0][0], APP + "/Contents/Info.plist")

    def test_rejects_traversal_and_absolute(self):
        entries = good_entries() + [FakeEntry(APP + "/../evil")]
        expect_rejection(self, entries, "zip-traversal")
        entries = good_entries() + [FakeEntry("/etc/passwd")]
        expect_rejection(self, entries, "zip-traversal")
        entries = good_entries() + [FakeEntry(APP + "//x")]
        expect_rejection(self, entries, "zip-traversal")

    def test_rejects_backslash(self):
        entries = good_entries() + [FakeEntry(APP + "/a\\b")]
        expect_rejection(self, entries, "zip-backslash")

    def test_rejects_foreign_root(self):
        entries = good_entries() + [FakeEntry("Other.app/x")]
        expect_rejection(self, entries, "zip-root")

    def test_rejects_appledouble_and_macosx(self):
        entries = good_entries() + [FakeEntry(APP + "/._payload")]
        expect_rejection(self, entries, "zip-appledouble")
        entries = good_entries() + [FakeEntry(APP + "/__MACOSX/x")]
        expect_rejection(self, entries, "zip-macosx")
        entries = good_entries() + [FakeEntry(APP + "/__macosx/x")]
        expect_rejection(self, entries, "zip-macosx")
        entries = good_entries() + [FakeEntry(APP + "/Contents/_._x")]
        # only basenames starting "._" are AppleDouble; "_._x" is a normal name
        zipguard.plan_entries(entries, reader)

    def test_rejects_case_conflicts_and_duplicates(self):
        entries = good_entries() + [
            FakeEntry(APP + "/Contents/info.plist", file_size=1)]
        expect_rejection(self, entries, "zip-case-conflict")
        entries = good_entries() + [
            FakeEntry(APP + "/Contents/Info.plist", file_size=1)]
        expect_rejection(self, entries, "zip-duplicate")

    def test_rejects_encrypted_and_compression(self):
        entries = good_entries() + [FakeEntry(APP + "/x", flag_bits=0x1)]
        expect_rejection(self, entries, "zip-encrypted")
        entries = good_entries() + [FakeEntry(APP + "/x", compress_type=12)]
        expect_rejection(self, entries, "zip-compression")

    def test_rejects_oversize_and_count(self):
        entries = good_entries() + [FakeEntry(APP + "/x", file_size=2 * 1024 ** 3 + 1)]
        expect_rejection(self, entries, "zip-file-size")
        many = [FakeEntry(APP + "/f%05d" % i) for i in range(6)]
        with mock.patch.object(zipguard, "MAX_ENTRIES", 5):
            expect_rejection(self, good_entries() + many, "zip-too-many-entries")
        with mock.patch.object(zipguard, "MAX_TOTAL", 100):
            entries = good_entries() + [FakeEntry(APP + "/x", file_size=200)]
            expect_rejection(self, entries, "zip-total-size")

    def test_rejects_unsafe_types(self):
        fifo = FakeEntry(APP + "/pipe", mode=0o0010000 | 0o644)
        expect_rejection(self, good_entries() + [fifo], "zip-type")
        dir_as_reg = FakeEntry(APP + "/weird/", mode=0o100644)
        expect_rejection(self, good_entries() + [dir_as_reg], "zip-type")

    def test_rejects_bad_symlink_targets(self):
        entries = good_entries() + [
            FakeEntry(APP + "/link", mode=0o120777, link="/etc/passwd")]
        expect_rejection(self, entries, "zip-symlink-absolute")
        entries = good_entries() + [
            FakeEntry(APP + "/link", mode=0o120777, link="../../out")]
        expect_rejection(self, entries, "zip-symlink-target")
        entries = good_entries() + [
            FakeEntry(APP + "/link", mode=0o120777, link="a\\..\\b")]
        expect_rejection(self, entries, "zip-symlink-absolute")

    def test_rejects_symlink_loops(self):
        entries = good_entries() + [
            FakeEntry(APP + "/a", mode=0o120777, link="b"),
            FakeEntry(APP + "/b", mode=0o120777, link="a"),
        ]
        expect_rejection(self, entries, "zip-symlink-loop")

    def test_rejects_symlink_ancestors(self):
        entries = [
            FakeEntry(APP + "/Contents/", mode=0o040755),
            FakeEntry(APP + "/Contents/Frameworks/", mode=0o040755),
            FakeEntry(APP + "/Contents/Frameworks/Fwk.framework/", mode=0o040755),
            FakeEntry(APP + "/Contents/Frameworks/Fwk.framework/L",
                      mode=0o120777, link="Versions/A"),
            FakeEntry(APP + "/Contents/Frameworks/Fwk.framework/Versions/A/",
                      mode=0o040755),
            FakeEntry(APP + "/Contents/Frameworks/Fwk.framework/L/hidden"),
        ]
        expect_rejection(self, entries, "zip-symlink-ancestor")

    def test_rejects_casefolded_symlink_ancestors(self):
        # A file whose parent chain reaches a link through different case
        # must still be rejected (case-insensitive filesystems alias it).
        entries = [
            FakeEntry(APP + "/Contents/", mode=0o040755),
            FakeEntry(APP + "/Contents/Frameworks/", mode=0o040755),
            FakeEntry(APP + "/Contents/Frameworks/Fwk.framework/", mode=0o040755),
            FakeEntry(APP + "/Contents/Frameworks/Fwk.framework/L",
                      mode=0o120777, link="Versions/A"),
            FakeEntry(APP + "/Contents/Frameworks/Fwk.framework/Versions/A/",
                      mode=0o040755),
            FakeEntry(APP + "/Contents/Frameworks/Fwk.framework/l/hidden"),
        ]
        expect_rejection(self, entries, "zip-symlink-ancestor")

    def test_allows_real_electron_framework_links(self):
        # Mirrors the 14 relative, downward links of the real bundle
        # (no "..", no absolute components).
        base = APP + "/Contents/Frameworks"
        entries = [
            FakeEntry(APP + "/", mode=0o040755),
            FakeEntry(APP + "/Contents/", mode=0o040755),
            FakeEntry(base + "/", mode=0o040755),
        ]
        for fw, binary in (("Electron Framework.framework", "Electron Framework"),
                           ("Mantle.framework", "Mantle"),
                           ("Squirrel.framework", "Squirrel"),
                           ("ReactiveObjC.framework", "ReactiveObjC")):
            entries += [
                FakeEntry(base + "/" + fw + "/", mode=0o040755),
                FakeEntry(base + "/" + fw + "/Versions/", mode=0o040755),
                FakeEntry(base + "/" + fw + "/Versions/A/", mode=0o040755),
                FakeEntry(base + "/" + fw + "/Versions/A/Resources/", mode=0o040755),
                FakeEntry(base + "/" + fw + "/Versions/A/" + binary, file_size=4),
                FakeEntry(base + "/" + fw + "/Versions/Current",
                          mode=0o120777, link="A"),
                FakeEntry(base + "/" + fw + "/Resources",
                          mode=0o120777, link="Versions/Current/Resources"),
                FakeEntry(base + "/" + fw + "/" + binary,
                          mode=0o120777, link="Versions/Current/" + binary),
            ]
        entries.append(FakeEntry(
            base + "/Electron Framework.framework/Libraries",
            mode=0o120777, link="Versions/Current/Libraries"))
        entries.append(FakeEntry(
            base + "/Electron Framework.framework/Helpers",
            mode=0o120777, link="Versions/Current/Helpers"))
        plan = zipguard.plan_entries(entries, reader)
        self.assertEqual(len(plan.links), 14)


class ExtractionAndAuditTest(unittest.TestCase):
    def _write_zip(self, path, items):
        with zipfile.ZipFile(path, "w") as zf:
            for item in items:
                info = zipfile.ZipInfo(item["name"], date_time=(2026, 1, 1, 0, 0, 0))
                info.create_system = 3
                if item.get("link") is not None:
                    info.external_attr = (0o120777 << 16)
                elif item["name"].endswith("/"):
                    info.external_attr = (0o040755 << 16) | 0x10
                else:
                    info.external_attr = (item.get("mode", 0o100644) << 16)
                zf.writestr(info, item.get("data", item.get("link", "")))

    def _plan_zip(self, zf):
        return zipguard.plan_entries(zf.infolist(),
                                     lambda entry: zf.open(entry).read())

    def test_extracts_files_dirs_and_links_without_following(self):
        base = APP + "/Contents/Frameworks/Fwk.framework"
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = os.path.join(tmp, "in.zip")
            self._write_zip(zip_path, [
                {"name": APP + "/", "data": ""},
                {"name": APP + "/Contents/", "data": ""},
                {"name": APP + "/Contents/Info.plist", "data": "hello"},
                {"name": APP + "/Contents/Frameworks/", "data": ""},
                {"name": base + "/", "data": ""},
                {"name": base + "/Versions/", "data": ""},
                {"name": base + "/Versions/A/", "data": ""},
                {"name": base + "/Versions/A/Resources/", "data": ""},
                {"name": base + "/Versions/A/Resources/blob.bin",
                 "data": "0123456789", "mode": 0o100755},
                {"name": base + "/Versions/Current", "link": "A"},
                {"name": base + "/Resources", "link": "Versions/Current/Resources"},
            ])
            with zipfile.ZipFile(zip_path) as zf:
                plan = self._plan_zip(zf)
                dest = os.path.join(tmp, "out")
                zipguard.apply_plan(zf, plan, dest)
                zipguard.audit_links_on_disk(dest, plan)

            info_path = os.path.join(dest, APP, "Contents", "Info.plist")
            with open(info_path, "rb") as handle:
                self.assertEqual(handle.read(), b"hello")
            blob = os.path.join(dest, APP, "Contents/Frameworks/Fwk.framework",
                                "Versions/A/Resources/blob.bin")
            self.assertTrue(os.lstat(blob).st_mode & 0o111)  # exec bit kept
            link = os.path.join(dest, APP, "Contents/Frameworks/Fwk.framework",
                                "Versions/Current")
            self.assertTrue(os.path.islink(link))
            self.assertEqual(os.readlink(link), "A")
            resources = os.path.join(dest, APP, "Contents/Frameworks/Fwk.framework",
                                     "Resources")
            self.assertEqual(os.readlink(resources), "Versions/Current/Resources")
            self.assertTrue(os.path.isfile(os.path.join(resources, "blob.bin")))

    def test_audit_rejects_dangling_links_on_disk(self):
        with tempfile.TemporaryDirectory() as tmp:
            zip_path = os.path.join(tmp, "in.zip")
            self._write_zip(zip_path, [
                {"name": APP + "/", "data": ""},
                {"name": APP + "/Contents/", "data": ""},
                {"name": APP + "/Contents/missing", "link": "nowhere"},
            ])
            with zipfile.ZipFile(zip_path) as zf:
                plan = self._plan_zip(zf)
                dest = os.path.join(tmp, "out")
                zipguard.apply_plan(zf, plan, dest)
                with self.assertRaises(StepError) as ctx:
                    zipguard.audit_links_on_disk(dest, plan)
            self.assertEqual(ctx.exception.code, "zip-symlink-loop")

    def test_audit_rejects_links_resolving_outside(self):
        # A link planted on disk whose strict resolution leaves the
        # extraction root is caught by the realpath containment check. The
        # target must really exist outside the root (three levels up from
        # <root>/AI Workforce.app/Contents lands at the tmp dir), otherwise
        # the audit would (rightly) classify the entry as a dangling link.
        with tempfile.TemporaryDirectory() as tmp:
            outside = os.path.join(tmp, "outside")
            os.makedirs(outside)
            with open(os.path.join(outside, "secret.txt"), "wb") as handle:
                handle.write(b"leak")
            dest = os.path.join(tmp, "out")
            os.makedirs(os.path.join(dest, APP, "Contents"))
            os.symlink("../../../outside/secret.txt",
                       os.path.join(dest, APP, "Contents", "escape"))
            plan = zipguard.Plan()
            plan.links = [(APP + "/Contents/escape", "../../../outside/secret.txt")]
            with self.assertRaises(StepError) as ctx:
                zipguard.audit_links_on_disk(dest, plan)
            self.assertEqual(ctx.exception.code, "zip-symlink-escape")


class OutputZipTest(unittest.TestCase):
    def test_signed_app_zip_accepts_real_ditto_shape(self):
        # Exact central-directory shape /usr/bin/ditto -c -k --sequesterRsrc
        # --keepParent produces for a bundle carrying resource forks:
        # a separate "__MACOSX/" root dir entry plus the mirrored tree.
        entries = [
            FakeEntry(APP + "/"),
            FakeEntry(APP + "/Contents/"),
            FakeEntry(APP + "/Contents/Info.plist"),
            FakeEntry("__MACOSX/"),
            FakeEntry("__MACOSX/" + APP + "/"),
            FakeEntry("__MACOSX/" + APP + "/Contents/"),
            FakeEntry("__MACOSX/" + APP + "/Contents/._test"),
            FakeEntry("__MACOSX/" + APP + "/._Contents"),
        ]
        self.assertTrue(zipguard.check_output_zip(entries, (APP,)))
        # Root AppleDouble for the app bundle itself, when present.
        entries.append(FakeEntry("__MACOSX/._" + APP))
        self.assertTrue(zipguard.check_output_zip(entries, (APP,)))

    def test_signed_app_zip_rejects_foreign_roots(self):
        entries = [FakeEntry(APP + "/x"), FakeEntry("extra-file")]
        self.assertFalse(zipguard.check_output_zip(entries, (APP,)))
        entries = [FakeEntry(APP + "/x"), FakeEntry("__MACOSX/")]
        self.assertFalse(zipguard.check_output_zip(entries, ("signed-app.zip",)))
        entries = [FakeEntry(APP + "/x"), FakeEntry("__MACOSX/other/._x")]
        self.assertFalse(zipguard.check_output_zip(entries, (APP,)))

    def test_outer_zip_exactly_two_plain_files(self):
        # Exercise the real worker packaging step in a scratch RUNNER_TEMP:
        # the outer result zip must hold exactly the two artifacts (no
        # AppleDouble, no duplicates), with both files stored byte-for-byte.
        # A benign xattr on the sources must never leak into the archive
        # (plain zipfile writes carry no extended attributes).
        import hashlib
        import importlib.util
        import json

        signing_dir = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
        spec = importlib.util.spec_from_file_location(
            "worker_sign_under_test",
            os.path.join(signing_dir, "worker_sign.py"))
        worker_sign = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(worker_sign)

        zip_bytes = b"PK-PROBE-signed-app-payload\x01\x02\x03"
        dmg_bytes = b"DMG-PROBE-signed-dmg-payload\x04\x05\x06"

        with tempfile.TemporaryDirectory() as tmp:
            old_temp = os.environ.get("RUNNER_TEMP")
            os.environ["RUNNER_TEMP"] = tmp
            try:
                src_dir = os.path.join(tmp, "src")
                os.makedirs(src_dir)
                signed_zip = os.path.join(src_dir, "signed-app.zip")
                dmg = os.path.join(src_dir, "signed.dmg")
                with open(signed_zip, "wb") as handle:
                    handle.write(zip_bytes)
                with open(dmg, "wb") as handle:
                    handle.write(dmg_bytes)
                try:
                    os.setxattr(signed_zip, b"com.example.benign", b"1")
                    os.setxattr(dmg, b"com.example.benign", b"1")
                except (AttributeError, OSError):
                    pass  # platform without xattr support: metadata is moot

                worker_sign._package_outer(signed_zip, dmg)

                result_zip = os.path.join(tmp, "wfsign", "result.zip")
                with zipfile.ZipFile(result_zip) as zf:
                    infos = zf.infolist()
                    self.assertEqual(len(infos), 2)
                    names = [info.filename for info in infos]
                    self.assertEqual(sorted(names),
                                     ["signed-app.zip", "signed.dmg"])
                    self.assertEqual(len(set(names)), len(names))  # no dups
                    for name in names:
                        self.assertFalse(name.startswith("__MACOSX"))
                        self.assertFalse(os.path.basename(name).startswith("._"))
                    self.assertEqual(zf.read("signed-app.zip"), zip_bytes)
                    self.assertEqual(zf.read("signed.dmg"), dmg_bytes)

                result_path = os.path.join(tmp, "wfsign", "result.json")
                with open(result_path, "r", encoding="utf-8") as handle:
                    result = json.load(handle)
                self.assertEqual(result["size"], os.path.getsize(result_zip))
                with open(result_zip, "rb") as handle:
                    self.assertEqual(result["sha256"],
                                     hashlib.sha256(handle.read()).hexdigest())
            finally:
                if old_temp is None:
                    os.environ.pop("RUNNER_TEMP", None)
                else:
                    os.environ["RUNNER_TEMP"] = old_temp


class RootIsOnlyTest(unittest.TestCase):
    def test_root_is_only(self):
        self.assertTrue(zipguard.root_is_only(
            [FakeEntry(APP + "/a"), FakeEntry(APP + "/")], APP))
        self.assertFalse(zipguard.root_is_only(
            [FakeEntry("signed-app.zip"), FakeEntry("signed.dmg")], APP))


if __name__ == "__main__":
    unittest.main()
