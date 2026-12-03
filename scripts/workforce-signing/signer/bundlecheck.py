"""Structural verification of the extracted AI Workforce bundle.

Checks (all static, nothing is executed), matched against a real Electron 45
universal build of AI Workforce 0.1.0:
  - exact root bundle name, identifier com.yungor.workforce,
    name/executable "AI Workforce", CFBundleShortVersionString == request tag
  - the four real helpers (untyped + GPU/Plugin/Renderer) with their exact
    bundle ids and executable basenames (helper CFBundleShortVersionString
    may legitimately be absent, and their CFBundleName is not checked)
  - the Electron Framework framework plus any additional frameworks
    (Mantle, ReactiveObjC, Squirrel) share the standard Versions/A layout
    with framework-root symlinks
  - every nested Info.plist: CFBundleExecutable is a safe basename whose
    file exists inside the bundle (framework plists live at
    Versions/A/Resources/Info.plist and their executables are the plist
    directory's grandparent entry: Versions/A/<name>)
  - no provisioning profiles anywhere in the bundle
  - lipo -archs (one file per invocation) reports exactly arm64 + x86_64
    for the main binary, every framework binary and every helper executable
"""
from __future__ import annotations

import os
import plistlib
import re
import stat

from .common import APP_NAME, BUNDLE_ID, StepError, run_tool

MAX_PLIST = 4 * 1024 * 1024

FRAMEWORK_NAME = "Electron Framework.framework"
# Real helper bundle layout: exact directory name, exact CFBundleIdentifier
# and exact CFBundleExecutable basename.
REQUIRED_HELPERS = (
    ("AI Workforce Helper.app", "com.yungor.workforce.helper",
     "AI Workforce Helper"),
    ("AI Workforce Helper (GPU).app", "com.yungor.workforce.helper.GPU",
     "AI Workforce Helper (GPU)"),
    ("AI Workforce Helper (Plugin).app", "com.yungor.workforce.helper.Plugin",
     "AI Workforce Helper (Plugin)"),
    ("AI Workforce Helper (Renderer).app", "com.yungor.workforce.helper.Renderer",
     "AI Workforce Helper (Renderer)"),
)
# Helper / framework executable names are plain file names: no separators,
# no dot segments, sane length. Parentheses/spaces occur legitimately.
_RX_SAFE_EXEC = re.compile(r"[A-Za-z0-9][A-Za-z0-9 .()_-]{0,63}")
_RX_BUNDLE_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9.-]{0,254}")


def _reject(code):
    raise StepError("bundle-" + code)


def _is_regular(path):
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _is_symlink(path):
    try:
        return os.path.islink(path)
    except OSError:
        return False


def _load_plist(path):
    try:
        size = os.path.getsize(path)
    except OSError:
        return None
    if size > MAX_PLIST:
        _reject("plist-size")
    try:
        with open(path, "rb") as handle:
            doc = plistlib.load(handle)
    except (OSError, plistlib.InvalidFileException):
        return None
    if not isinstance(doc, dict):
        return None
    return doc


def _require_dir(path):
    if not os.path.isdir(path) or _is_symlink(path):
        _reject("missing")
    return path


def _check_executable_declaration(plist_path, plist, extract_root_real):
    """Any nested Info.plist: CFBundleExecutable must be a safe basename
    whose file exists inside the bundle (never outside the app).

    Exact placement algorithm (no guessed base levels):
      plist_dir = dirname(abspath(plist_path))
      - basename(plist_dir) == "Contents"   (plain app Info: <app>/Contents/
        Info.plist) -> executable at <Contents>/MacOS/<name>
      - basename(plist_dir) == "Resources"  (framework Info: <fw>/Versions/A/
        Resources/Info.plist) -> executable at <Resources>/../<name>, i.e.
        Versions/A/<name>
    Examples: /p/AI Workforce.app/Contents/Info.plist + "AI Workforce" ->
      /p/AI Workforce.app/Contents/MacOS/AI Workforce;
    /p/.../Electron Framework.framework/Versions/A/Resources/Info.plist +
      "Electron Framework" -> /p/.../Versions/A/Electron Framework.
    """
    name = plist.get("CFBundleExecutable")
    if not isinstance(name, str):
        return
    if not _RX_SAFE_EXEC.fullmatch(name):
        _reject("exec-unsafe")
    plist_dir = os.path.dirname(os.path.abspath(plist_path))
    kind = os.path.basename(plist_dir)
    if kind == "Contents":
        candidates = (os.path.join(plist_dir, "MacOS", name),)
    elif kind == "Resources":
        candidates = (os.path.join(os.path.dirname(plist_dir), name),)
    else:
        candidates = ()
    for candidate in candidates:
        if _is_regular(candidate) and not _is_symlink(candidate):
            real = os.path.realpath(candidate)
            if os.path.commonpath([real, extract_root_real]) == extract_root_real:
                return
    _reject("exec-missing")


def check_layout(extract_root, tag, arch_runner=None):
    """Verify the extracted bundle; raises bundle-* StepError on any defect.
    arch_runner maps a list of binary paths to {path: set_of_archs}."""
    app = os.path.join(extract_root, APP_NAME)
    if not os.path.isdir(app) or _is_symlink(app):
        _reject("missing")
    contents = _require_dir(os.path.join(app, "Contents"))
    root_real = os.path.realpath(extract_root)

    info = _load_plist(os.path.join(contents, "Info.plist"))
    if info is None:
        _reject("plist")
    if info.get("CFBundleIdentifier") != BUNDLE_ID:
        _reject("identity")
    if info.get("CFBundleName") != "AI Workforce" or \
            info.get("CFBundleExecutable") != "AI Workforce":
        _reject("identity")
    expected_short = tag[1:] if isinstance(tag, str) and tag.startswith("v") else tag
    if info.get("CFBundleShortVersionString") != expected_short:
        _reject("version")

    main_exec = os.path.join(contents, "MacOS", "AI Workforce")
    if not _is_regular(main_exec) or _is_symlink(main_exec):
        _reject("missing")

    frameworks = _require_dir(os.path.join(contents, "Frameworks"))
    framework = os.path.join(frameworks, FRAMEWORK_NAME)
    _require_dir(framework)
    versions = _require_dir(os.path.join(framework, "Versions"))
    version_a = _require_dir(os.path.join(versions, "A"))
    fw_binary = os.path.join(version_a, "Electron Framework")
    if not _is_regular(fw_binary) or _is_symlink(fw_binary):
        _reject("missing")
    _require_dir(os.path.join(version_a, "Resources"))
    if not _is_symlink(os.path.join(versions, "Current")):
        _reject("missing")
    for link_name in ("Electron Framework", "Resources"):
        if not _is_symlink(os.path.join(framework, link_name)):
            _reject("missing")

    helper_execs = []
    for helper_dir, helper_id, helper_exec_name in REQUIRED_HELPERS:
        helper_app = os.path.join(frameworks, helper_dir)
        _require_dir(helper_app)
        helper_contents = _require_dir(os.path.join(helper_app, "Contents"))
        helper_plist = _load_plist(os.path.join(helper_contents, "Info.plist"))
        if helper_plist is None:
            _reject("plist")
        if helper_plist.get("CFBundleIdentifier") != helper_id:
            _reject("identity")
        if helper_plist.get("CFBundleExecutable") != helper_exec_name:
            _reject("exec-unsafe")
        helper_exec = os.path.join(helper_contents, "MacOS", helper_exec_name)
        if not _is_regular(helper_exec) or _is_symlink(helper_exec):
            _reject("exec-missing")
        helper_execs.append(helper_exec)

    # Sweep every nested Info.plist for unsafe executable declarations.
    # os.walk never follows symlinks by default, so only real files are read.
    for dirpath, _dirnames, filenames in os.walk(extract_root):
        for filename in filenames:
            if filename.endswith(".provisionprofile") or filename.endswith(".mobileprovision"):
                _reject("provisionprofile")
            if filename == "Info.plist":
                plist_path = os.path.join(dirpath, filename)
                plist = _load_plist(plist_path)
                if plist is None:
                    _reject("plist")
                identifier = plist.get("CFBundleIdentifier")
                if identifier is not None and (
                        not isinstance(identifier, str)
                        or not _RX_BUNDLE_ID.fullmatch(identifier)):
                    _reject("identity")
                _check_executable_declaration(plist_path, plist, root_real)

    if arch_runner is None:
        arch_runner = _lipo_arch_runner
    paths = [main_exec, fw_binary] + helper_execs
    archs = arch_runner(paths)
    for path in paths:
        if archs.get(path) != {"arm64", "x86_64"}:
            _reject("arch")


def _lipo_arch_runner(paths):
    """Run lipo once per file (lipo -archs accepts a single input) and
    return {path: set(archs)}."""
    result = {}
    for path in paths:
        out, _err = run_tool(["/usr/bin/lipo", "-archs", path], 120, "bundle-arch")
        try:
            result[path] = set(out.decode("ascii").split())
        except (UnicodeDecodeError, ValueError):
            raise StepError("bundle-arch-failed")
    return result


def collect_executables(extract_root):
    """Binaries whose embedded entitlements must be audited after signing:
    every .app Contents/MacOS executable, every regular file directly inside
    a .framework/Versions/A directory, and any .dylib under Versions/A."""
    binaries = []
    for dirpath, _dirnames, filenames in os.walk(extract_root):
        if os.path.basename(dirpath) == "MacOS":
            for filename in filenames:
                candidate = os.path.join(dirpath, filename)
                if _is_regular(candidate) and not _is_symlink(candidate):
                    binaries.append(candidate)
    frameworks_root = os.path.join(extract_root, APP_NAME, "Contents", "Frameworks")
    if os.path.isdir(frameworks_root):
        for entry in os.listdir(frameworks_root):
            if not entry.endswith(".framework"):
                continue
            version_a = os.path.join(frameworks_root, entry, "Versions", "A")
            if not os.path.isdir(version_a):
                continue
            for child in os.listdir(version_a):
                candidate = os.path.join(version_a, child)
                if _is_regular(candidate) and not _is_symlink(candidate):
                    binaries.append(candidate)
            for dirpath, _dirnames, filenames in os.walk(version_a):
                for filename in filenames:
                    if filename.endswith(".dylib"):
                        candidate = os.path.join(dirpath, filename)
                        if _is_regular(candidate) and not _is_symlink(candidate):
                            binaries.append(candidate)
    return binaries


__all__ = ["check_layout", "collect_executables"]
