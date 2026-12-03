"""Worker step 3 (macOS): extract the verified zip under the audited zip
boundary rules into a brand-new directory, re-verify every symlink on disk
(strict resolution stays inside the extraction root), and verify the
Electron bundle structure, identities and universal architectures. Nothing
from the bundle is ever executed here."""
from __future__ import annotations

import os
import zipfile

from signer import bundlecheck, common, contracts, zipguard
from signer.common import StepError


def main():
    request_path = common.ws_path("request.json")
    input_path = common.ws_path("input.zip")
    if not os.path.exists(request_path) or not os.path.exists(input_path):
        print("skipped")
        return
    with open(request_path, "rb") as handle:
        raw = handle.read()
    try:
        request = contracts.validate_request(raw, contracts.now_utc())
    except contracts.StepError as err:
        if err.code == "request-expired":
            print(err.code)
            return
        raise

    # Extract into a fixed, guaranteed-fresh location so worker_sign reads
    # exactly this verified tree (os.mkdir fails if the path exists).
    dest = common.ws_path("app")
    try:
        os.mkdir(dest, 0o700)
    except FileExistsError:
        raise StepError("app-dir-exists")
    with zipfile.ZipFile(input_path) as zf:
        plan = zipguard.plan_entries(zf.infolist(),
                                     read_link=lambda entry: zf.open(entry).read())
        zipguard.apply_plan(zf, plan, dest)
        zipguard.audit_links_on_disk(dest, plan)
    bundlecheck.check_layout(dest, request["tag"])
    print("bundle-verified")


if __name__ == "__main__":
    common.entry(main)
