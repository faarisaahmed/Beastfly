"""Opening .7z and .rar files with whatever the computer already has.

Python reads zips by itself, but plenty of Nexus mods are packed as .7z or
.rar. macOS ships bsdtar as `tar` and so does Windows 10 and later; both read
the two formats in recent versions. Elsewhere 7-Zip or unrar does the job.
Nothing is downloaded or bundled: with no tool present, the user is told.
"""

import os
import shutil
import subprocess
from pathlib import Path

from . import platforms as plat

SUFFIXES = (".7z", ".rar")


def handles(path):
    return Path(path).suffix.lower() in SUFFIXES


def _tools():
    """[(kind, program)] worth trying, best first."""
    out = []
    tars = [shutil.which("bsdtar")]
    if plat.HOST == plat.MACOS:
        tars.insert(0, "/usr/bin/tar")
    elif plat.HOST == plat.WINDOWS:
        tars.insert(0, os.path.join(os.environ.get("SystemRoot", r"C:\Windows"),
                                    "System32", "tar.exe"))
    out += [("tar", t) for t in tars if t and os.path.exists(t)]
    sevens = [shutil.which(name) for name in ("7zz", "7z", "7za")]
    if plat.HOST == plat.WINDOWS:
        for root in ("ProgramFiles", "ProgramFiles(x86)"):
            if os.environ.get(root):
                sevens.append(os.path.join(os.environ[root], "7-Zip", "7z.exe"))
    out += [("7z", s) for s in sevens if s and os.path.exists(s)]
    unrar = shutil.which("unrar")
    if unrar:
        out.append(("unrar", unrar))
    return out


def _run(command, timeout):
    try:
        # No stdin: a password-protected archive must fail, not sit waiting.
        done = subprocess.run(command, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        return None
    return done.stdout if done.returncode == 0 else None


def names(path):
    """Every file name inside, or None if nothing here can read it."""
    path = os.path.abspath(str(path))
    for kind, program in _tools():
        if kind == "unrar" and not path.lower().endswith(".rar"):
            continue
        command = {"tar": [program, "-tf", path],
                   "7z": [program, "l", "-slt", "-ba", path],
                   "unrar": [program, "lb", path]}[kind]
        listed = _run(command, 30)
        if listed is None:
            continue
        lines = [l.rstrip("\r") for l in listed.decode("utf-8", "replace").split("\n")]
        if kind == "7z":
            lines = [l[len("Path = "):] for l in lines if l.startswith("Path = ")]
        return [l.replace("\\", "/") for l in lines if l]
    return None


def extract(path, folder):
    """Unpack into `folder`, which must be empty. True if it worked."""
    path, folder = os.path.abspath(str(path)), Path(folder)
    for kind, program in _tools():
        if kind == "unrar" and not path.lower().endswith(".rar"):
            continue
        shutil.rmtree(str(folder), ignore_errors=True)
        folder.mkdir(parents=True)
        command = {"tar": [program, "-xf", path, "-C", str(folder)],
                   "7z": [program, "x", "-y", "-o" + str(folder), path],
                   "unrar": [program, "x", "-y", path, str(folder) + os.sep]}[kind]
        if _run(command, 300) is not None:
            _drop_links(folder)
            return True
    return False


def _drop_links(folder):
    """A mod has no use for symlinks, and one could point anywhere."""
    for root, folders, files in os.walk(str(folder)):
        for name in folders + files:
            full = os.path.join(root, name)
            if os.path.islink(full):
                os.unlink(full)
