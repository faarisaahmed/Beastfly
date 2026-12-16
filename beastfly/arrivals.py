"""Noticing mods as they land in the Downloads folder.

Nexus won't let other programs download for free accounts, but nothing stops
Beastfly from picking the file up the moment the browser is done with it.
This module finds new files, waits until they're complete, and answers two
questions about each: where did it come from, and is it a mod for this game?

Where it came from matters because a mod is code that will run. Browsers
record the address a file was downloaded from in the file's metadata, and a
website can't forge that, so it is what decides whether Beastfly may install
without asking. The file's name never is: anyone can name a file anything.

Which game it's for matters because Downloads is shared with everything else,
Vengefly and its Hollow Knight mods included. That is read from the DLLs.
"""

import json
import os
import plistlib
import re
import tempfile
import time
import zipfile
from pathlib import Path
from urllib.parse import urlsplit

from . import archives
from . import config as cfg
from . import netmeta
from . import platforms as plat
from .sources import nexus

STATE_FILE = cfg.STATE_DIR / "arrivals.json"

# What browsers call a file they haven't finished.
PARTIAL = (".crdownload", ".part", ".partial", ".download", ".opdownload", ".tmp")
# Seconds a file must have been left alone before its first sighting counts.
QUIET = 4
# How long an archive that won't open yet is given before it's written off.
PATIENCE = 120
# Assemblies bigger than this are never a mod's own code.
MAX_DLL = 64 * 1024 * 1024

YES, MAYBE, NO = "yes", "maybe", "no"


# ------------------------------------------------------- where it came from

def origins(path):
    """[download address, page it was on] as the browser recorded them."""
    try:
        if plat.HOST == plat.MACOS:
            raw = _mac_attribute(path, "com.apple.metadata:kMDItemWhereFroms")
            found = plistlib.loads(raw) if raw else []
        elif plat.HOST == plat.WINDOWS:
            with open(str(path) + ":Zone.Identifier", encoding="utf-8",
                      errors="replace") as handle:
                found = _zone_urls(handle.read())
        else:
            found = [_linux_attribute(path, "user.xdg.origin.url"),
                     _linux_attribute(path, "user.xdg.referrer.url")]
    except Exception:                                # noqa: BLE001 - see below
        # Absent, unreadable or malformed all mean the same thing: unknown.
        return ["", ""]
    found = [u if isinstance(u, str) else "" for u in found] if isinstance(found, list) else []
    return (found + ["", ""])[:2]


def _zone_urls(text):
    values = dict(line.strip().split("=", 1) for line in text.splitlines() if "=" in line)
    return [values.get("HostUrl", ""), values.get("ReferrerUrl", "")]


def _linux_attribute(path, name):
    try:
        return os.getxattr(str(path), name).decode("utf-8", "replace")
    except OSError:
        return ""


def _mac_attribute(path, name):
    import ctypes
    libc = ctypes.CDLL(None, use_errno=True)
    libc.getxattr.restype = ctypes.c_ssize_t
    libc.getxattr.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_void_p,
                              ctypes.c_size_t, ctypes.c_uint32, ctypes.c_int]
    where, key = os.fsencode(str(path)), name.encode()
    size = libc.getxattr(where, key, None, 0, 0, 0)
    if size <= 0 or size > 1 << 20:
        return b""
    buffer = ctypes.create_string_buffer(size)
    got = libc.getxattr(where, key, buffer, size, 0, 0)
    return buffer.raw[:got] if got > 0 else b""


def _host_in(url, domains):
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return False
    return parts.scheme == "https" and any(
        host == d or host.endswith("." + d) for d in domains)


NEXUS_HOSTS = ("nexusmods.com", "nexus-cdn.com")
_PAGE = re.compile(r"^/(?:games/)?([a-z0-9]+)/mods/(\d+)", re.I)


def from_nexus(path):
    """(True, game slug or "") when the browser fetched `path` from Nexus.

    Only the download address counts. The page alone would also be Nexus for
    a link in a mod's description that leads somewhere else.
    """
    address, page = origins(path)
    if not _host_in(address, NEXUS_HOSTS):
        return False, ""
    match = _PAGE.match(urlsplit(page).path) if _host_in(page, NEXUS_HOSTS) else None
    return True, match.group(1).lower() if match else ""


# ------------------------------------------------------------ what it's for

def assemblies_in(path):
    """Parsed metadata of every .NET assembly in a zip, dll, folder, 7z or rar."""
    path = Path(path)
    if path.is_dir():
        files = [p for p in sorted(path.rglob("*.dll"))[:60] if p.is_file()]
        blobs = (p.read_bytes() for p in files if p.stat().st_size <= MAX_DLL)
        return [a for a in map(netmeta.parse, blobs) if a]
    if path.suffix.lower() == ".dll":
        found = netmeta.load(path) if path.stat().st_size <= MAX_DLL else None
        return [found] if found else []
    if archives.handles(path):
        with tempfile.TemporaryDirectory(prefix="beastfly-") as scratch:
            inside = Path(scratch) / "in"
            return assemblies_in(inside) if archives.extract(path, inside) else []
    out = []
    with zipfile.ZipFile(str(path)) as zf:
        for info in zf.infolist()[:5000]:
            if info.filename.lower().endswith(".dll") and info.file_size <= MAX_DLL:
                parsed = netmeta.parse(zf.read(info))
                if parsed:
                    out.append(parsed)
    return out


def for_this_game(path, conf):
    """YES, MAYBE or NO: does `path` hold a BepInEx mod for Silksong?

    Plenty of Unity games use BepInEx and keep their code in a file of the
    same name, so the test is whether the game types a mod uses are ones
    Silksong has. A few may have gone in an update; another game's nearly all
    will. A plugin that touches no game types could be for anything.
    """
    found = assemblies_in(path)
    game_types, loader = set(), False
    for assembly in found:
        loader = loader or any(name.lower().startswith("bepinex")
                               for name, _ in assembly.references())
        game_types |= {(space, name) for scope, space, name in assembly.type_references()
                       if scope == "Assembly-CSharp"}
    if not loader:
        return NO                                    # Hollow Knight's mods end here
    known = _game_types(conf)
    if not game_types or not known:
        return MAYBE
    return YES if len(game_types & known) >= 0.8 * len(game_types) else NO


_types_cache = {}


def _game_types(conf):
    path = plat.game_assembly(conf.game)
    try:
        key = (str(path), path.stat().st_mtime)
    except (OSError, AttributeError):
        return set()
    if key not in _types_cache:
        assembly = netmeta.load(path)
        _types_cache.clear()
        _types_cache[key] = set(assembly.types()) if assembly else set()
    return _types_cache[key]


# ------------------------------------------------------------- what's new

class Arrival:
    """A finished download that looks like it's meant for this game."""

    def __init__(self, path, description, nexus_file, verdict):
        self.path = path
        self.description = description      # None when there's no DLL inside
        self.nexus = nexus_file             # the browser fetched it from Nexus
        self.verdict = verdict
        self.parsed = nexus.parse_folder_name(path.name)

    @property
    def trusted(self):
        """Safe to install without asking: from Nexus, and for this game."""
        return self.nexus and self.verdict == YES


class Watcher:
    """Remembers what was in Downloads, and reports what has been added.

    The record is kept on disk, so a mod downloaded while Beastfly was closed
    is picked up the next time it opens. The very first run records what's
    there and reports nothing: old files were never an instruction.
    """

    def __init__(self, folder, slug, describe, judge):
        self.folder = Path(folder)
        self.slug = slug
        self.describe = describe
        self.judge = judge
        self.pending = {}
        self.stamp = None
        self.seen = self._load()
        self.fresh = self.seen is None
        if self.fresh:
            current = self._listing()
            if current is not None:
                self.seen = current
                self._save()

    # ---------- the record ----------

    def _load(self):
        try:
            stored = json.loads(STATE_FILE.read_text(encoding="utf-8"))
            if stored.get("folder") == str(self.folder):
                return dict(stored["seen"])
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
        return None

    def _save(self):
        try:
            cfg.STATE_DIR.mkdir(parents=True, exist_ok=True)
            tmp = STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({"folder": str(self.folder), "seen": self.seen}),
                           encoding="utf-8")
            tmp.replace(STATE_FILE)
        except OSError:
            pass

    def _listing(self):
        """{name: mark} of what's there now, or None if it can't be read."""
        out = {}
        try:
            with os.scandir(str(self.folder)) as entries:
                for entry in entries:
                    if entry.name.startswith(".") or entry.name.lower().endswith(PARTIAL):
                        continue
                    try:
                        # A folder's dates change whenever it's looked at, so
                        # only its being there is recorded.
                        out[entry.name] = "folder" if entry.is_dir() else "%d %d" % (
                            entry.stat().st_size, entry.stat().st_mtime)
                    except OSError:
                        continue
        except OSError:
            return None
        return out

    def note(self, path):
        """Record a file as dealt with, so it's never brought up again."""
        path = Path(path)
        if self.seen is None or path.parent != self.folder:
            return
        mark = (self._listing() or {}).get(path.name)
        if mark:
            self.seen[path.name] = mark
            self.pending.pop(path.name, None)
            self._save()

    # ---------- looking ----------

    def poll(self):
        """[Arrival] for downloads that finished since the last look."""
        try:
            stamp = os.stat(str(self.folder)).st_mtime_ns
        except OSError:
            return []
        if stamp == self.stamp and not self.pending:
            return []
        current = self._listing()
        if current is None:
            return []
        self.stamp = stamp
        if self.seen is None:                        # only just allowed to look
            self.seen = current
            self._save()
            return []

        gone = [name for name in self.seen if name not in current]
        for name in gone:
            del self.seen[name]
        changed, ready = bool(gone), []
        waiting = {}
        for name, mark in current.items():
            if self.seen.get(name) == mark:
                continue
            path = self.folder / name
            size = self._measure(path, mark)
            if not self._settled(path, size, self.pending.get(name)):
                waiting[name] = size
                continue
            arrival, finished = self._examine(path)
            if not finished:
                waiting[name] = size
                continue
            self.seen[name] = mark
            changed = True
            if arrival:
                ready.append(arrival)
        self.pending = waiting
        if changed:
            self._save()
        return ready

    @staticmethod
    def _measure(path, mark):
        if mark != "folder":
            return mark
        total = count = 0
        for root, _, files in os.walk(str(path)):
            for name in files:
                count += 1
                try:
                    total += os.stat(os.path.join(root, name)).st_size
                except OSError:
                    pass
            if count > 2000:
                break
        return "folder %d %d" % (count, total)

    @staticmethod
    def _settled(path, size, before):
        try:
            age = time.time() - path.stat().st_mtime
        except OSError:
            return False
        if size.startswith(("0 ", "folder 0 ")):
            return age > PATIENCE                    # a placeholder, most likely
        return before == size or age > QUIET

    def _examine(self, path):
        """(Arrival or None, whether there's a final answer yet)."""
        came_from_nexus, slug = from_nexus(path)
        if slug and slug != self.slug:
            return None, True                        # another game's mod
        description = self.describe(path)
        if description is None:
            if path.suffix.lower() == ".zip" and not zipfile.is_zipfile(str(path)):
                try:
                    return None, time.time() - path.stat().st_mtime > PATIENCE
                except OSError:
                    return None, True
            if slug:
                # Definitely for this game, but not something to load: say so
                # rather than leave someone wondering why nothing happened.
                return Arrival(path, None, True, NO), True
            return None, True
        try:
            verdict = self.judge(path)
        except Exception:                            # noqa: BLE001
            verdict = NO                             # a file this odd isn't a mod
        if slug:
            # It's on this game's own Nexus page, which counts for a lot.
            verdict = YES if verdict != NO else MAYBE
        elif verdict == NO:
            return None, True
        return Arrival(path, description, came_from_nexus, verdict), True
