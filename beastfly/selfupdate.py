"""Keeping Beastfly itself up to date.

Beastfly runs from the folder it was unpacked into, and the `beastfly`
launcher points at that folder. Updating means swapping the files in it for
the newest release's, which this does in place: the new release is unpacked
beside the old one first, and moved in only once that has worked, so a failed
download leaves the working copy alone.

A git clone is left to git.
"""

import json
import os
import shutil
import tarfile
import tempfile
import time
import urllib.request
from pathlib import Path

from . import config as cfg
from .sources import thunderstore
from .ui import VERSION

REPO = "faarisaahmed/Beastfly"
LATEST_API = "https://api.github.com/repos/%s/releases/latest" % REPO
DOWNLOAD = "https://github.com/%s/releases/download/v%s/beastfly.tar.gz"
CHECK_EVERY = 24 * 3600
USER_AGENT = "beastfly/%s (+https://github.com/%s)" % (VERSION, REPO)


class UpdateError(Exception):
    pass


def install_dir():
    """The folder holding the beastfly/ package - what the launcher runs."""
    return Path(__file__).resolve().parent.parent


def is_git_checkout(folder=None):
    return ((folder or install_dir()) / ".git").exists()


def is_homebrew(folder=None):
    return "Cellar" in (folder or install_dir()).parts


def managed_elsewhere(folder=None):
    """How to update a copy something else looks after, or None if Beastfly
    can update itself."""
    folder = folder or install_dir()
    if is_homebrew(folder):
        return "brew upgrade beastfly"
    if is_git_checkout(folder):
        return "cd %s && git pull" % folder
    return None


def _cache_file():
    return cfg.CACHE_DIR / "beastfly-release.json"


def _read_cache():
    try:
        return json.loads(_cache_file().read_text())
    except (OSError, ValueError):
        return {}


def latest(force=False, timeout=8):
    """The newest released version, like '0.2.1'. Checked at most once a day
    unless forced; None if GitHub can't be reached and nothing is cached."""
    cached = _read_cache()
    fresh = time.time() - cached.get("checked", 0) < CHECK_EVERY
    if cached.get("version") and fresh and not force:
        return cached["version"]
    request = urllib.request.Request(LATEST_API, headers={
        "User-Agent": USER_AGENT, "Accept": "application/vnd.github+json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            tag = json.loads(response.read().decode("utf-8")).get("tag_name", "")
    except Exception:                                  # noqa: BLE001 - offline is fine
        return cached.get("version")
    version = tag.lstrip("vV")
    if not version:
        return cached.get("version")
    try:
        cfg.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _cache_file().write_text(json.dumps({"version": version, "checked": time.time()}))
    except OSError:
        pass
    return version


def cached_newer():
    """A newer version from the last check, without touching the network."""
    version = _read_cache().get("version")
    return version if version and thunderstore.is_newer(version, VERSION) else None


def newer(force=False):
    version = latest(force=force)
    return version if version and thunderstore.is_newer(version, VERSION) else None


def refresh_in_background():
    """Re-check GitHub on a daemon thread if the cached answer is stale, so
    the next start knows - without ever making startup wait on the network."""
    if time.time() - _read_cache().get("checked", 0) < CHECK_EVERY:
        return
    import threading
    threading.Thread(target=latest, kwargs={"timeout": 5}, daemon=True).start()


def download(version, dest_dir):
    url = DOWNLOAD % (REPO, version)
    target = Path(dest_dir) / "beastfly.tar.gz"
    request = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response, \
                open(target, "wb") as out:
            shutil.copyfileobj(response, out)
    except Exception as error:                         # noqa: BLE001
        raise UpdateError("Couldn't download Beastfly %s: %s" % (version, error))
    return target


def _inside(path, root):
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def _safe_members(archive, root):
    """Regular files and folders that stay inside `root`; links are skipped."""
    root = root.resolve()
    for member in archive.getmembers():
        if not (member.isfile() or member.isdir()):
            continue
        if not _inside((root / member.name).resolve(), root):
            raise UpdateError("The download contains an unsafe path: %s" % member.name)
        yield member


def _extract(archive, folder):
    members = list(_safe_members(archive, folder))
    if hasattr(tarfile, "data_filter"):
        archive.extractall(str(folder), members=members, filter="data")
    else:
        archive.extractall(str(folder), members=members)


def apply(archive_path, dest=None):
    """Replace the files in `dest` with the release in `archive_path`.

    Everything the release contains is moved in; anything else in the folder
    (a user's own notes, say) is left alone. On any failure the old files are
    put back.
    """
    dest = Path(dest or install_dir())
    staging = Path(tempfile.mkdtemp(prefix=".beastfly-update-", dir=str(dest.parent)))
    previous = staging / "previous"
    moved = []
    try:
        unpacked = staging / "new"
        unpacked.mkdir()
        try:
            with tarfile.open(str(archive_path), "r:gz") as archive:
                _extract(archive, unpacked)
        except (tarfile.TarError, OSError, EOFError) as error:
            raise UpdateError("The download is damaged: %s" % error)
        tops = [p for p in unpacked.iterdir()]
        source = tops[0] if len(tops) == 1 and tops[0].is_dir() else unpacked
        if not (source / "beastfly" / "__init__.py").exists() \
                and not (source / "beastfly" / "__main__.py").exists():
            raise UpdateError("The download doesn't look like Beastfly.")
        previous.mkdir()
        for item in sorted(source.iterdir()):
            target = dest / item.name
            if target.exists():
                shutil.move(str(target), str(previous / item.name))
            moved.append(item.name)
            shutil.move(str(item), str(target))
    except Exception:
        for name in reversed(moved):
            target = dest / name
            if target.is_dir():
                shutil.rmtree(str(target), ignore_errors=True)
            elif target.exists():
                target.unlink()
            if (previous / name).exists():
                shutil.move(str(previous / name), str(target))
        raise
    finally:
        shutil.rmtree(str(staging), ignore_errors=True)
    return dest


def update(version):
    """Download and install `version` over the running copy."""
    folder = install_dir()
    other = managed_elsewhere(folder)
    if other:
        raise UpdateError("Update this copy with: " + other)
    if not os.access(str(folder), os.W_OK):
        raise UpdateError("Can't write to %s." % folder)
    with tempfile.TemporaryDirectory(prefix="beastfly-dl-") as scratch:
        archive = download(version, scratch)
        apply(archive, folder)
    try:
        cfg.CACHE_DIR.mkdir(parents=True, exist_ok=True)
        _cache_file().write_text(json.dumps({"version": version, "checked": time.time()}))
    except OSError:
        pass
