"""Audited zip boundary enforcement for the unsigned input bundle.

The input is a bare `ditto -c -k --keepParent` zip whose root must be exactly
"AI Workforce.app". Every entry is planned first (pure validation over entry
metadata, symlink targets included) and only then extracted:

  1. directories, then regular files - never following links, exclusive create
  2. validated relative symlinks, resolved against the declared link graph
     with loop detection; final resolution must stay inside the bundle

Real Electron framework symlinks (Versions/Current -> A,
Resources -> Versions/Current/Resources, "Electron Framework" -> ...) are
explicitly supported; anything else relative-escaping is rejected.
AppleDouble junk (__MACOSX, ._*) is rejected outright (producer packs with
--norsrc). All violations are fixed StepError codes, never entry names.
"""
from __future__ import annotations

import os
import stat
import unicodedata

from .common import APP_NAME, StepError

MAX_ENTRIES = 60000
MAX_TOTAL = 6 * 1024 ** 3
MAX_FILE = 2 * 1024 ** 3
MAX_DEPTH = 32
MAX_COMPONENT = 255
MAX_NAME = 1024
MAX_LINK_TARGET = 512
MAX_LINK_DEPTH = 32

CHUNK = 1024 * 1024


class Plan(object):
    """Extraction plan: ordered dirs, files and validated symlinks."""

    def __init__(self):
        self.dirs = []    # (rel, mode)
        self.files = []   # (rel, mode, entry)
        self.links = []   # (rel, target)


def _reject(code):
    raise StepError("zip-" + code)


def _case_key(name):
    return unicodedata.normalize("NFC", name).casefold()


def _resolve_link(parent_parts, target_parts, links):
    """Resolve a symlink path against the declared link graph.

    Returns the final component list, which must stay strictly inside the
    bundle root. Expansion budget bounds chain length; a repeated expansion
    of the same link inside one chain is a loop."""
    stack = list(parent_parts) + list(target_parts)
    out = []
    seen = set()
    budget = MAX_LINK_DEPTH * 4
    while stack:
        if budget <= 0:
            _reject("symlink-loop")
        budget -= 1
        part = stack.pop(0)
        if part == "..":
            if not out:
                _reject("symlink-escape")
            out.pop()
            continue
        candidate = out + [part]
        key = "/".join(candidate)
        if key in links:
            if key in seen:
                _reject("symlink-loop")
            seen.add(key)
            stack = list(links[key]) + stack
            continue
        out.append(part)
    if len(out) < 2 or out[0] != APP_NAME:
        _reject("symlink-escape")
    return out


def plan_entries(entries, read_link):
    """Validate all entries and return a Plan. `read_link(entry)` returns the
    symlink target bytes for an S_IFLNK entry. Pure: touches no filesystem."""
    entries = list(entries)
    if len(entries) > MAX_ENTRIES:
        _reject("too-many-entries")

    plan = Plan()
    links = {}          # rel path -> target components
    seen_keys = {}      # casefolded NFC path -> first raw path
    total = 0

    for entry in entries:
        name = entry.filename
        if not isinstance(name, str):
            _reject("name")
        if len(name) > MAX_NAME:
            _reject("name-length")
        for ch in name:
            if ord(ch) < 0x20 or ord(ch) == 0x7F:
                _reject("name-control")
            if ord(ch) > 0x7E:
                _reject("name-charset")   # ditto output is ASCII here
        if "\\" in name:
            _reject("backslash")
        is_dir = name.endswith("/")
        rel = name[:-1] if is_dir else name
        parts = rel.split("/")
        if any(part in ("", ".", "..") for part in parts):
            _reject("traversal")
        if parts[0] != APP_NAME:
            _reject("root")
        if len(parts) > MAX_DEPTH:
            _reject("depth")
        if any(len(part) > MAX_COMPONENT for part in parts):
            _reject("component-length")
        for part in parts:
            if part.casefold() == "__macosx":
                _reject("macosx")
        if parts[-1].startswith("._"):
            _reject("appledouble")

        flags = entry.flag_bits
        if flags & 0x1 or flags & 0x40:
            _reject("encrypted")
        if getattr(entry, "compress_type", 8) not in (0, 8):
            _reject("compression")

        size = entry.file_size
        if size < 0 or size > MAX_FILE:
            _reject("file-size")
        total += size
        if total > MAX_TOTAL:
            _reject("total-size")

        mode = (entry.external_attr >> 16) & 0xFFFF
        fmt = stat.S_IFMT(mode)
        if is_dir:
            if fmt not in (0, stat.S_IFDIR):
                _reject("type")
        elif fmt == stat.S_IFLNK:
            if size > MAX_LINK_TARGET:
                _reject("symlink-target")
            data = read_link(entry)
            if len(data) != size:
                _reject("corrupt")
            try:
                target = data.decode("utf-8")
            except UnicodeDecodeError:
                _reject("symlink-target")
            if not target or len(target) > MAX_LINK_TARGET:
                _reject("symlink-target")
            if target.startswith("/") or "\\" in target:
                _reject("symlink-absolute")
            for ch in target:
                if ord(ch) < 0x20 or ord(ch) == 0x7F:
                    _reject("symlink-target")
            target_parts = target.split("/")
            if any(part in ("", ".", "..") for part in target_parts):
                _reject("symlink-target")
            if len(target_parts) > MAX_LINK_DEPTH:
                _reject("symlink-target")
            links[rel] = target_parts
        elif fmt in (0, stat.S_IFREG):
            pass
        else:
            _reject("type")

        key = _case_key(rel)
        prior = seen_keys.get(key)
        if prior is not None:
            if prior == rel:
                _reject("duplicate")
            _reject("case-conflict")
        seen_keys[key] = rel

        if is_dir:
            plan.dirs.append((rel, mode & 0o777))
        elif fmt == stat.S_IFLNK:
            plan.links.append((rel, target))
        else:
            plan.files.append((rel, mode & 0o777, entry))

    # Casefolded ancestor keys: the extraction filesystem may be
    # case-insensitive (macOS default), so the on-disk view can alias paths
    # that differ only by case.
    link_parts = set(tuple(part.casefold() for part in path.split("/"))
                     for path in links)

    # No regular file or directory may live *under* a symlink (ancestor
    # penetration), including parents that traverse another symlink entry;
    # symlinks are leaves only. Real Electron frameworks satisfy this:
    # links sit at framework root / Versions level.
    for rel, _mode in plan.dirs:
        parts = tuple(part.casefold() for part in rel.split("/"))
        for depth in range(1, len(parts)):
            if parts[:depth] in link_parts:
                _reject("symlink-ancestor")
    for rel, _mode, _entry in plan.files:
        parts = tuple(part.casefold() for part in rel.split("/"))
        for depth in range(1, len(parts)):
            if parts[:depth] in link_parts:
                _reject("symlink-ancestor")

    # Every symlink must resolve, through the declared link graph, to a path
    # strictly inside "AI Workforce.app". Also catches loops and escapes.
    for rel, target in plan.links:
        parent = rel.split("/")[:-1]
        _resolve_link(parent, links[rel], links)

    return plan


def apply_plan(zf, plan, dest_root):
    """Extract a validated plan into a fresh directory."""
    os.makedirs(dest_root, mode=0o700, exist_ok=True)
    for rel, mode in plan.dirs:
        path = os.path.join(dest_root, *rel.split("/"))
        os.makedirs(path, exist_ok=True)
        os.chmod(path, 0o755)
    for rel, mode, entry in plan.files:
        path = os.path.join(dest_root, *rel.split("/"))
        os.makedirs(os.path.dirname(path), exist_ok=True)
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        written = 0
        with zf.open(entry, "r") as src, os.fdopen(fd, "wb") as out:
            while True:
                chunk = src.read(CHUNK)
                if not chunk:
                    break
                written += len(chunk)
                if written > entry.file_size:
                    raise StepError("zip-corrupt")
                out.write(chunk)
        if written != entry.file_size:
            raise StepError("zip-corrupt")
        perms = mode | 0o400
        if mode & 0o111:
            perms |= 0o500
        os.chmod(path, perms)
    for rel, target in plan.links:
        path = os.path.join(dest_root, *rel.split("/"))
        if os.path.lexists(path):
            raise StepError("zip-duplicate")
        os.symlink(target, path)


def root_is_only(entries, name):
    """True when every central-directory entry lives directly under `name`."""
    for entry in entries:
        rel = entry.filename[:-1] if entry.filename.endswith("/") else entry.filename
        parts = rel.split("/")
        if not parts or parts[0] != name:
            return False
        if any(part in ("", ".", "..") for part in parts):
            return False
    return True


def check_output_zip(entries, roots):
    """Validate one of our own trusted output zips (ditto --sequesterRsrc).

    Entries must stay under the given root names; ditto legally adds
    AppleDouble metadata, which must remain strictly scoped. Real ditto
    central directories look like:
      AI Workforce.app/, AI Workforce.app/Contents/, ...,
      __MACOSX/, __MACOSX/AI Workforce.app/,
      __MACOSX/AI Workforce.app/Contents/, __MACOSX/AI Workforce.app/._Contents
    so the accepted shapes are exactly:
      - "<root>/..."                    (incl. "._"-prefixed basenames inside)
      - "__MACOSX/"                     (the bare mirror root dir entry)
      - "__MACOSX/<root>/..."           (resource-fork mirror, any depth)
      - "__MACOSX/._<root>"             (root AppleDouble, when present)
      - "._<root>"                      (AppleDouble for a root item itself)
    Anything else is rejected."""
    root_set = tuple(roots)
    for entry in entries:
        name = entry.filename
        rel = name[:-1] if name.endswith("/") else name
        parts = rel.split("/")
        if not parts or any(part in ("", ".", "..") for part in parts):
            return False
        base = parts[0]
        if base in root_set:
            continue
        if base == "__MACOSX":
            if len(parts) == 1:
                if entry.is_dir():
                    continue
                return False
            second = parts[1]
            if second in root_set:
                continue
            if second.startswith("._") and second[2:] in root_set and len(parts) == 2:
                continue
            return False
        if base.startswith("._") and base[2:] in root_set:
            continue
        return False
    return True


def audit_links_on_disk(dest_root, plan):
    """On-disk re-verification of every extracted symlink. The in-memory
    graph was validated at plan time, but a case-insensitive filesystem may
    resolve differently and dangling links or disk-level loops only appear
    after extraction. strict resolution is emulated portably: os.path.exists
    follows the link (False for dangling or ELOOP), then realpath must stay
    inside the extraction root."""
    root_real = os.path.realpath(dest_root)
    for rel, _target in plan.links:
        path = os.path.join(dest_root, *rel.split("/"))
        if not os.path.islink(path):
            raise StepError("zip-symlink-loop")
        if not os.path.exists(path):
            raise StepError("zip-symlink-loop")
        real = os.path.realpath(path)
        if os.path.commonpath([real, root_real]) != root_real:
            raise StepError("zip-symlink-escape")


__all__ = ["Plan", "plan_entries", "apply_plan", "root_is_only",
           "check_output_zip", "audit_links_on_disk"]
