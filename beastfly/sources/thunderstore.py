"""Thunderstore: the Silksong community package index.

The whole community listing is one gzipped request (~2 MB, a few hundred
packages), so we grab it wholesale and cache it rather than querying per mod.
"""

import gzip
import json
import os
import re
import time
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from .. import config as cfg
from ..ui import VERSION

BASE = "https://thunderstore.io/c/%s/api/v1/package/"
PACKAGE_PAGE = "https://thunderstore.io/c/%s/p/%s/%s/"
CACHE_TTL = 6 * 3600
USER_AGENT = "beastfly/%s (+https://github.com/faarisaahmed/Beastfly)" % VERSION

_memory = None


class SourceError(Exception):
    pass


def _cache_file(community):
    return cfg.CACHE_DIR / ("thunderstore-%s.json" % community)


def _get(url, timeout=45):
    request = urllib.request.Request(url, headers={
        "User-Agent": USER_AGENT,
        "Accept-Encoding": "gzip",
    })
    with urllib.request.urlopen(request, timeout=timeout) as response:
        raw = response.read()
        if response.headers.get("Content-Encoding") == "gzip":
            raw = gzip.decompress(raw)
        return raw


def fetch(conf, force=False, quiet=True):
    """All packages for the configured community. Falls back to cache offline."""
    global _memory
    community = conf["thunderstore_community"]
    cache = _cache_file(community)

    if _memory is not None and not force:
        return _memory

    fresh = cache.exists() and (time.time() - cache.stat().st_mtime) < CACHE_TTL
    if fresh and not force:
        try:
            _memory = json.loads(cache.read_text())
            return _memory
        except (ValueError, OSError):
            pass

    try:
        raw = _get(BASE % community)
        packages = json.loads(raw.decode("utf-8"))
        cfg.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        temporary = cache.with_suffix(".tmp")
        temporary.write_text(json.dumps(packages))
        os.replace(str(temporary), str(cache))
        _memory = packages
        return _memory
    except (urllib.error.URLError, OSError, ValueError) as error:
        if cache.exists():
            try:
                _memory = json.loads(cache.read_text())
                return _memory
            except (ValueError, OSError):
                pass
        raise SourceError("Could not reach Thunderstore (%s)." % error)


def cached(conf):
    """Whatever listing we already have, without ever hitting the network.

    Used for keystroke-time completion, where blocking on a request is worse
    than offering nothing.
    """
    global _memory
    if _memory is not None:
        return _memory
    cache = _cache_file(conf["thunderstore_community"])
    if cache.exists():
        try:
            _memory = json.loads(cache.read_text())
            return _memory
        except (ValueError, OSError):
            pass
    return []


def latest(package):
    versions = package.get("versions") or []
    return versions[0] if versions else None


def version_of(package):
    version = latest(package)
    return version.get("version_number", "") if version else ""


def full_name(package):
    return package.get("full_name") or "%s-%s" % (package.get("owner", ""), package.get("name", ""))


def download_url(package, version=None):
    version = version or latest(package)
    return version.get("download_url") if version else None


def dependencies(package, version=None):
    version = version or latest(package)
    if not version:
        return []
    return [d for d in version.get("dependencies") or [] if d and d.strip()]


def split_dependency(dependency):
    """'Owner-Name-1.2.3' -> ('Owner-Name', '1.2.3'). Names may contain dashes."""
    parts = dependency.rsplit("-", 1)
    if len(parts) == 2 and any(c.isdigit() for c in parts[1]):
        return parts[0], parts[1]
    return dependency, ""


def downloads(package):
    """Lifetime downloads across every version - a steadier signal than the latest."""
    return sum((v.get("downloads") or 0) for v in package.get("versions") or [])


def version_key(version):
    """'1.10.2' -> (1, 10, 2), so versions compare as numbers, not strings.

    Anything non-numeric (a '-beta' tail, say) sorts below the same release.
    """
    text = str(version or "").strip().lstrip("vV")
    numbers = [int(n) for n in re.findall(r"\d+", text.split("-")[0].split("+")[0])]
    while numbers and numbers[-1] == 0:
        numbers.pop()                       # 1.2 == 1.2.0
    pre = 0 if re.search(r"[-+][A-Za-z]", text) else 1
    return tuple(numbers), pre


def is_newer(candidate, current):
    """True only if `candidate` is a strictly later version than `current`."""
    if not candidate or not current:
        return False
    return version_key(candidate) > version_key(current)


def satisfies(installed, wanted):
    """Thunderstore pins exact versions; anything at least that new will do."""
    if not wanted or not installed:
        return True
    return version_key(installed) >= version_key(wanted)


def closure(conf, package, skip=None):
    """Every package `package` needs, dependencies first, itself last.

    `skip(dependency_string)` returns True for ones already satisfied, which
    stops the walk there. BepInEx packs are left out - the loader isn't a mod.
    Returns (ordered packages, [dependency strings not on Thunderstore]).
    """
    ordered, missing, seen = [], [], set()

    def visit(current, depth):
        name = full_name(current).lower()
        if name in seen or depth > 12:
            return
        seen.add(name)
        for dependency in dependencies(current):
            key, _ = split_dependency(dependency)
            if "bepinexpack" in key.lower().replace("_", ""):
                continue
            if skip and skip(dependency):
                continue
            found = by_full_name(conf, key)
            if found is None:
                if dependency not in missing:
                    missing.append(dependency)
                continue
            visit(found, depth + 1)
        ordered.append(current)

    visit(package, 0)
    return ordered, missing


def index(conf):
    """Map of lowercase 'Owner-Name' -> package."""
    return {full_name(p).lower(): p for p in fetch(conf)}


def by_full_name(conf, name):
    return index(conf).get(name.lower())


def by_dependency(conf, dependency):
    key, _ = split_dependency(dependency)
    return by_full_name(conf, key)


def search(conf, query, limit=25):
    """Rank packages by how well they match a free-text query.

    Word-aware: "damage numbers" finds ShowDamageNumbers. Deprecated packages
    and the loader itself are left out.
    """
    query = query.strip().lower()
    if not query:
        return []
    words = [w for w in re.split(r"[\s_\-]+", query) if w]
    folded = "".join(words)
    scored = []
    for package in fetch(conf):
        if package.get("is_deprecated"):
            continue
        name = (package.get("name") or "").lower()
        if "bepinexpack" in name.replace("_", ""):
            continue
        compact = name.replace("_", "").replace("-", "")
        owner = (package.get("owner") or "").lower()
        version = latest(package) or {}
        description = (version.get("description") or "").lower()
        categories = " ".join(package.get("categories") or []).lower()

        if folded == compact:
            score = 0
        elif compact.startswith(folded):
            score = 1
        elif folded in compact:
            score = 2
        elif all(w in compact for w in words):
            score = 3
        elif folded in owner.replace("_", ""):
            score = 4
        elif all(w in description or w in categories or w in compact for w in words):
            score = 5
        else:
            continue
        # Break ties by popularity so the obvious pick floats up.
        scored.append((score, -downloads(package), -package.get("rating_score", 0), package))
    scored.sort(key=lambda row: row[:3])
    return [row[3] for row in scored[:limit]]


def browse(conf, limit=60):
    """The most downloaded live mods - what /search with no query shows."""
    live = [p for p in fetch(conf) if not p.get("is_deprecated")
            and "bepinexpack" not in (p.get("name") or "").lower().replace("_", "")
            and "Modpacks" not in (p.get("categories") or [])]
    live.sort(key=lambda p: -downloads(p))
    return live[:limit]


def download(package, destination, version=None, on_progress=None):
    """Stream a package zip to `destination`, only keeping it if it's whole.

    Written to a .part file first and checked as a zip before it replaces the
    destination, so a dropped connection can never be mistaken for a mod.
    """
    url = download_url(package, version)
    if not url:
        raise SourceError("No download available for %s." % full_name(package))
    destination = Path(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    partial = destination.with_name(destination.name + ".part")
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=120) as response:
            total = int(response.headers.get("Content-Length") or 0)
            done = 0
            with open(partial, "wb") as handle:
                while True:
                    chunk = response.read(65536)
                    if not chunk:
                        break
                    handle.write(chunk)
                    done += len(chunk)
                    if on_progress:
                        on_progress(done, total)
        if total and done < total:
            raise SourceError("Download of %s stopped early (%d of %d bytes)."
                              % (full_name(package), done, total))
        if not zipfile.is_zipfile(str(partial)):
            raise SourceError("%s didn't download as a valid zip." % full_name(package))
        os.replace(str(partial), str(destination))
    except (urllib.error.URLError, OSError) as error:
        raise SourceError("Download failed: %s" % error)
    finally:
        if partial.exists():
            try:
                partial.unlink()
            except OSError:
                pass
    return destination
