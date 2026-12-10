#!/usr/bin/env python3
"""Checks for the parts of Beastfly that don't depend on the platform.

Version comparison, dependency closure, mod-name matching, reinstalling over
an existing mod, log parsing, Mach-O parsing, Wine registry edits and path
cleaning. Everything runs offline against fixtures built in a temp folder.

Run it directly: python3 tests/core.py
"""

import json
import os
import io
import struct
import sys
import tarfile
import tempfile
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="beastfly-core-"))
os.environ["BEASTFLY_HOME"] = str(WORK / "home")

from beastfly import config as cfg              # noqa: E402
from beastfly import deps as deps_mod           # noqa: E402
from beastfly import game as game_mod           # noqa: E402
from beastfly import mods as mods_mod           # noqa: E402
from beastfly import platforms as plat          # noqa: E402
from beastfly import selfupdate                  # noqa: E402
from beastfly.sources import thunderstore       # noqa: E402

PASSED, FAILED = [], []


def check(name, condition, detail=""):
    (PASSED if condition else FAILED).append(name)
    print(("ok    %s" if condition else "FAIL  %s") % name
          + ("" if condition or not detail else "  - " + str(detail)))


def equal(name, got, want):
    check(name, got == want, "got %r, wanted %r" % (got, want))


# ---------------------------------------------------------------- versions

def test_versions():
    check("versions: 1.10 is newer than 1.9", thunderstore.is_newer("1.10.0", "1.9.9"))
    check("versions: equal is not newer", not thunderstore.is_newer("1.2.0", "1.2.0"))
    check("versions: 1.2 equals 1.2.0", not thunderstore.is_newer("1.2", "1.2.0"))
    check("versions: a downgrade is not an update", not thunderstore.is_newer("1.0.0", "1.1.0"))
    check("versions: release beats prerelease", thunderstore.is_newer("1.0.0", "1.0.0-beta"))
    check("versions: newer satisfies a pin", thunderstore.satisfies("2.0.0", "1.5.0"))
    check("versions: older fails a pin", not thunderstore.satisfies("1.4.9", "1.5.0"))
    check("versions: unknown installed version passes", thunderstore.satisfies("", "1.0.0"))


# ------------------------------------------------------------ dependencies

def package(owner, name, version, deps=(), deprecated=False, downloads=0):
    return {"owner": owner, "name": name, "full_name": "%s-%s" % (owner, name),
            "is_deprecated": deprecated, "package_url": "",
            "versions": [{"version_number": version, "dependencies": list(deps),
                          "downloads": downloads, "download_url": "x"}]}


class FakeConf(dict):
    bepinex_installed = True


def test_closure():
    listing = [
        package("a", "Top", "1.0.0", ["b-Mid-1.0.0", "BepInEx-BepInExPack_Silksong-5.4.2304"]),
        package("b", "Mid", "1.0.0", ["c-Leaf-1.0.0", "z-Gone-1.0.0"]),
        package("c", "Leaf", "1.0.0"),
        package("BepInEx", "BepInExPack_Silksong", "5.4.75304",
                ["silksong_modding-BepInExPack_Silksong-1.0.3"], deprecated=True,
                downloads=10 ** 6),
        package("silksong_modding", "BepInExPack_Silksong", "1.0.3", downloads=10),
    ]
    thunderstore._memory = listing
    conf = FakeConf(thunderstore_community="test")
    order, missing = thunderstore.closure(conf, listing[0])
    equal("closure: dependencies first, target last",
          [p["name"] for p in order], ["Leaf", "Mid", "Top"])
    equal("closure: unpublished dependency reported", missing, ["z-Gone-1.0.0"])
    order, _ = thunderstore.closure(conf, listing[0], skip=lambda d: d.startswith("b-Mid"))
    equal("closure: satisfied dependencies are skipped", [p["name"] for p in order], ["Top"])

    chosen = mods_mod.find_bepinex_package(conf)
    equal("bepinex: live pack beats the deprecated one",
          thunderstore.full_name(chosen), "silksong_modding-BepInExPack_Silksong")
    thunderstore._memory = None


def mod(mod_id, enabled=True, version="", deps=(), group="", name=""):
    m = mods_mod.Mod(id=mod_id, version=version, dependencies=list(deps), group=group,
                     name=name)
    m.enabled = enabled
    return m


def test_audit():
    thunderstore._memory = []
    conf = FakeConf(thunderstore_community="test")
    installed = [mod("x-Needy", deps=["x-Lib-2.0.0", "x-Off-1.0.0", "x-Gone-1.0.0"]),
                 mod("x-Lib", version="1.0.0"), mod("x-Off", enabled=False, version="1.0.0")]
    report = deps_mod.audit(installed, conf)
    problems = {gap["key"]: gap["problem"] for _, gaps in report for gap in gaps}
    equal("audit: outdated dependency flagged", problems.get("x-Lib"), "outdated")
    equal("audit: disabled dependency flagged", problems.get("x-Off"), "disabled")
    equal("audit: missing dependency flagged", problems.get("x-Gone"), "missing")
    thunderstore._memory = None


def test_find():
    installed = [mod("Vitaxses-QoL", name="QoL"),
                 mod("QoL/ToggleHUD", group="QoL", name="ToggleHUD"),
                 mod("ShowDamage HealthBar-28-2-0-4-1758980847", name="ShowDamage HealthBar")]
    equal("find: exact name beats a group of the same name",
          [m.name for m in mods_mod.find(installed, "qol")], ["QoL"])
    equal("find: initials", [m.name for m in mods_mod.find(installed, "sdh")],
          ["ShowDamage HealthBar"])
    equal("find: spaces and case ignored",
          [m.name for m in mods_mod.find(installed, "show damage")], ["ShowDamage HealthBar"])


# -------------------------------------------------------------- installing

class InstallConf:
    def __init__(self, game):
        self.game = game
        self.bepinex = game / "BepInEx"


def make_zip(path, files):
    with zipfile.ZipFile(str(path), "w") as zf:
        for name, data in files.items():
            zf.writestr(name, data)
    return path


def test_reinstall():
    game = WORK / "install/Hollow Knight Silksong"
    (game / "BepInEx/plugins").mkdir(parents=True)
    conf = InstallConf(game)
    v1 = make_zip(WORK / "v1.zip", {"manifest.json": json.dumps(
        {"name": "Thing", "namespace": "me", "version_number": "1.0.0"}),
        "plugins/Old.dll": b"MZ", "plugins/Thing.dll": b"MZ"})
    v2 = make_zip(WORK / "v2.zip", {"manifest.json": json.dumps(
        {"name": "Thing", "namespace": "me", "version_number": "2.0.0"}),
        "plugins/Thing.dll": b"MZ2"})

    first = mods_mod.install_archive(v1, conf)
    mods_mod.set_enabled(first, False, conf.bepinex)
    second = mods_mod.install_archive(v2, conf)
    folder = game / "BepInEx/plugins/me-Thing"
    names = sorted(p.name for p in folder.iterdir())
    check("reinstall: stale assembly from the old version is gone",
          "Old.dll" not in names and "Old.dll.disabled" not in names, names)
    check("reinstall: reports it replaced a copy", second.replaced)
    check("reinstall: remembers the old copy was disabled", not second.was_enabled)
    check("reinstall: no holding folder left behind",
          not (game / "BepInEx" / mods_mod.ASIDE_DIR).exists())

    broken = WORK / "broken.zip"
    broken.write_bytes(b"not a zip")
    try:
        mods_mod.install_archive(broken.with_suffix(".zip"), conf)
        check("install: a corrupt zip is refused", False)
    except mods_mod.InstallError:
        check("install: a corrupt zip is refused", True)
    check("install: a failed install leaves the old copy",
          (folder / "Thing.dll").exists())

    nexus_zip = make_zip(WORK / "Cool Mod-77-1-2-0-1758980847.zip", {"Cool.dll": b"MZ"})
    cool = mods_mod.install_archive(nexus_zip, conf)
    equal("install: nexus file names keep their id", (cool.source, cool.source_id),
          ("nexus", "77"))
    equal("install: nexus file names keep their version", cool.version, "1.2.0")

    loader = make_zip(WORK / "pack.zip", {"BepInExPack/BepInEx/core/BepInEx.dll": b"MZ"})
    try:
        mods_mod.install_archive(loader, conf)
        check("install: the loader pack isn't installed as a mod", False)
    except mods_mod.InstallError:
        check("install: the loader pack isn't installed as a mod", True)


# ------------------------------------------------------------------- logs

LOG = """[Message:   BepInEx] BepInEx 5.4.23.4 - Hollow Knight Silksong (1/1/2026 1:00:00 PM)
[Message:   BepInEx] Chainloader started
[Info   :   BepInEx] Loading [Skip Intro 0.0.1]
[Error  :   BepInEx] Could not load [QoL 6.0.1] because it has missing dependencies: a, b
[Warning:   BepInEx] Skipping [Knight 0.5.0] because a newer version exists (Knight 0.5.1)
[Info   :   BepInEx] Loading [Knight 0.5.1]
[Error  :   BepInEx] Error loading [Broken 1.0] : boom
[Message:   BepInEx] Chainloader startup complete
"""


def test_log_summary():
    game = WORK / "logs/Hollow Knight Silksong"
    (game / "BepInEx").mkdir(parents=True)
    (game / "BepInEx/LogOutput.log").write_text(LOG)
    summary = game_mod.log_summary(InstallConf(game))
    equal("log: BepInEx version", summary["bepinex"], "5.4.23.4")
    equal("log: loaded plugins", summary["loaded"], [("Skip Intro", "0.0.1"),
                                                     ("Knight", "0.5.1")])
    equal("log: failures", [name for name, _ in summary["failed"]], ["QoL", "Broken"])
    equal("log: skipped duplicates aren't failures", summary["duplicates"], ["Knight"])
    check("log: chainloader finished", summary["started"] and summary["finished"])


# --------------------------------------------------------------- platform

def test_macho():
    thin = WORK / "thin"
    thin.write_bytes(struct.pack("<II", 0xFEEDFACF, 0x01000007) + b"\0" * 64)
    fat = WORK / "fat"
    fat.write_bytes(struct.pack(">II", 0xCAFEBABE, 2)
                    + struct.pack(">IIIII", 0x01000007, 3, 0, 0, 0)
                    + struct.pack(">IIIII", 0x0100000C, 0, 0, 0, 0) + b"\0" * 64)
    text = WORK / "text"
    text.write_text("#!/bin/sh\n")
    equal("macho: thin x86_64", plat.macho_archs(thin), {"x86_64"})
    equal("macho: universal", plat.macho_archs(fat), {"x86_64", "arm64"})
    equal("macho: not a binary", plat.macho_archs(text), set())


def test_wine_registry():
    drive_c = WORK / "prefix/drive_c"
    drive_c.mkdir(parents=True)
    registry = drive_c.parent / "user.reg"
    registry.write_text('WINE REGISTRY Version 2\n\n[Software\\\\Wine\\\\DllOverrides] 1\n'
                        '#time=1\n"d3d9"="native"\n\n[Software\\\\Other] 1\n"x"="y"\n')
    equal("wine: no override yet", plat.winhttp_override(drive_c), None)
    plat.set_winhttp_override(drive_c)
    equal("wine: override written", plat.winhttp_override(drive_c), "native")
    text = registry.read_text()
    check("wine: other overrides kept", '"d3d9"="native"' in text and '"x"="y"' in text)
    check("wine: written once", text.count("winhttp") == 1)
    env = plat.wine_env(drive_c.parent, base={})
    equal("wine: launch env overrides winhttp", env.get("WINEDLLOVERRIDES"), "winhttp=n,b")


def test_paths():
    if os.name != "nt":
        # Backslash escapes are a Unix terminal thing; on Windows a backslash
        # is the path separator and is left alone.
        saved = plat.HOST
        plat.HOST = plat.MACOS
        try:
            equal("paths: terminal drag-and-drop escapes",
                  cfg.clean_typed_path(r"/Games/Hollow\ Knight\ Silksong.app"),
                  Path("/Games/Hollow Knight Silksong.app"))
        finally:
            plat.HOST = saved
    equal("paths: quotes stripped", cfg.clean_typed_path('"/a b/c"'), Path("/a b/c"))
    equal("paths: file URLs", cfg.clean_typed_path("file:///My%20Games/x"),
          Path("/My Games/x"))

    game = WORK / "locate/Hollow Knight Silksong"
    (game / plat.MACOS_APP / "Contents/MacOS").mkdir(parents=True)
    for typed in (game, game / plat.MACOS_APP, game / plat.MACOS_APP / "Contents/MacOS",
                  game.parent):
        found = cfg.locate_game(typed)
        check("paths: %s leads to the game" % typed.relative_to(WORK),
              found is not None and found["game"].resolve() == game.resolve(), found)

    wrapper = WORK / "Docs/Silksong.app"
    inner = wrapper / "Contents/SharedSupport/prefix/drive_c/GOG Games/Hollow Knight Silksong"
    inner.mkdir(parents=True)
    (inner / plat.WINDOWS_EXE).write_bytes(b"")
    found = cfg.locate_game(wrapper)
    check("paths: a wrapper .app leads to the game inside it",
          found is not None and found["wrapper"] == wrapper.resolve(), found)


def _release(path, files):
    """A release tarball like the real one: everything under beastfly-X/."""
    with tarfile.open(str(path), "w:gz") as archive:
        for name, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(name)
            info.size = len(data)
            info.mode = 0o755 if name.endswith(".sh") else 0o644
            archive.addfile(info, io.BytesIO(data))
    return path


def test_self_update():
    install = WORK / "selfupdate/app"
    (install / "beastfly").mkdir(parents=True)
    (install / "beastfly/__init__.py").write_text("old = True\n")
    (install / "beastfly/stale.py").write_text("gone in the new release\n")
    (install / "install.sh").write_text("old installer\n")
    (install / "my-notes.txt").write_text("mine\n")

    good = _release(WORK / "selfupdate/good.tar.gz", {
        "beastfly-9.9.9/beastfly/__init__.py": "new = True\n",
        "beastfly-9.9.9/beastfly/__main__.py": "",
        "beastfly-9.9.9/install.sh": "new installer\n",
    })
    selfupdate.apply(good, install)
    equal("self-update: new code is in place",
          (install / "beastfly/__init__.py").read_text(), "new = True\n")
    check("self-update: files the new release dropped are gone",
          not (install / "beastfly/stale.py").exists())
    equal("self-update: files that aren't Beastfly's are kept",
          (install / "my-notes.txt").read_text(), "mine\n")
    check("self-update: the installer stays executable",
          os.name == "nt" or os.access(str(install / "install.sh"), os.X_OK))
    leftovers = [p.name for p in install.parent.iterdir() if p.name.startswith(".beastfly-update")]
    equal("self-update: nothing left behind", leftovers, [])

    def refused(label, archive):
        before = (install / "beastfly/__init__.py").read_text()
        try:
            selfupdate.apply(archive, install)
            raised = False
        except selfupdate.UpdateError:
            raised = True
        check("self-update: refuses " + label, raised)
        equal("self-update: %s leaves the old copy" % label,
              (install / "beastfly/__init__.py").read_text(), before)

    damaged = WORK / "selfupdate/damaged.tar.gz"
    damaged.write_bytes(good.read_bytes()[:40])
    refused("a damaged download", damaged)
    refused("something that isn't Beastfly", _release(
        WORK / "selfupdate/other.tar.gz", {"thing-1.0/README.md": "hi\n"}))
    refused("paths outside the folder", _release(
        WORK / "selfupdate/evil.tar.gz", {"beastfly-1/beastfly/__init__.py": "",
                                          "beastfly-1/../../escaped.txt": "x"}))
    check("self-update: nothing escaped", not (WORK / "escaped.txt").exists())

    cache = selfupdate._cache_file()
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps({"version": "99.0.0", "checked": 0}))
    equal("self-update: a newer release is noticed", selfupdate.cached_newer(), "99.0.0")
    cache.write_text(json.dumps({"version": selfupdate.VERSION, "checked": 0}))
    equal("self-update: the same version isn't offered", selfupdate.cached_newer(), None)
    cache.unlink()
    equal("self-update: a Homebrew copy is left to Homebrew",
          selfupdate.managed_elsewhere(Path("/opt/homebrew/Cellar/beastfly/0.3.0/libexec")),
          "brew upgrade beastfly")
    equal("self-update: a plain copy updates itself",
          selfupdate.managed_elsewhere(install), None)
    check("self-update: a git clone is left to git",
          selfupdate.is_git_checkout(ROOT) == (ROOT / ".git").exists())


def main():
    for test in (test_versions, test_closure, test_audit, test_find, test_reinstall,
                 test_log_summary, test_macho, test_wine_registry, test_paths,
                 test_self_update):
        test()
    print("-" * 30)
    if FAILED:
        print("%d of %d failed" % (len(FAILED), len(PASSED) + len(FAILED)))
        return 1
    print("all %d checks passed" % len(PASSED))
    return 0


if __name__ == "__main__":
    sys.exit(main())
