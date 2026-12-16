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
import plistlib
import shutil
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
WORK = Path(tempfile.mkdtemp(prefix="beastfly-core-"))
os.environ["BEASTFLY_HOME"] = str(WORK / "home")

from beastfly import archives                   # noqa: E402
from beastfly import arrivals                   # noqa: E402
from beastfly import config as cfg              # noqa: E402
from beastfly import deps as deps_mod           # noqa: E402
from beastfly import game as game_mod           # noqa: E402
from beastfly import mods as mods_mod           # noqa: E402
from beastfly import platforms as plat          # noqa: E402
from beastfly import selfupdate                  # noqa: E402
from beastfly.sources import nexus, thunderstore  # noqa: E402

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


# -------------------------------------------------------------- downloads

OURS, MINE, THEIRS = "hollowknightsilksong", "LoaderMod.dll", "ApiMod.dll"
FIXTURES = ROOT / "tests" / "fixtures"


def game_conf():
    game = WORK / "downloads/Hollow Knight Silksong"
    managed = game / plat.DATA_DIR / "Managed"
    managed.mkdir(parents=True, exist_ok=True)
    (game / "BepInEx/plugins").mkdir(parents=True, exist_ok=True)
    (game / plat.WINDOWS_EXE).write_bytes(b"MZ")
    shutil.copy(str(FIXTURES / "Assembly-CSharp.dll"), str(managed))
    return InstallConf(game)


def conf_mods(conf):
    return conf.bepinex / "plugins"


def test_which_game():
    conf = game_conf()
    for dll, want in (("LoaderMod.dll", arrivals.YES), ("ApiMod.dll", arrivals.NO),
                      ("OtherMod.dll", arrivals.NO)):
        path = zip_of(WORK / ("which-" + dll + ".zip"), dll)
        equal("which game: " + dll, arrivals.for_this_game(path, conf), want)
    equal("nexus name: a second copy still parses",
          nexus.parse_folder_name("Mod-12-1-2-1700000000 (1).zip")["version"], "1.2")

NEXUS_FILE = "https://supporter-files.nexus-cdn.com/1/12/Mod.zip?md5=x&expires=1"
NEXUS_PAGE = "https://www.nexusmods.com/%s/mods/12?tab=files"


def test_unpacked_folder():
    """Safari unzips downloads, and the folder must install like the zip."""
    conf = game_conf()
    folder = WORK / "Two Parts-12-1-2-1700000000"
    for area in ("plugins", "patchers"):
        (folder / "BepInEx" / area).mkdir(parents=True)
        shutil.copy(str(FIXTURES / MINE), str(folder / "BepInEx" / area / (area + ".dll")))
    found = mods_mod.install_archive(folder, conf)
    equal("unzipped folder: Nexus id and version", (found.source, found.source_id,
                                                    found.version), ("nexus", "12", "1.2"))
    check("unzipped folder: plugin in plugins",
          (conf.bepinex / "plugins" / found.id / "plugins.dll").exists())
    check("unzipped folder: patcher in patchers",
          (conf.bepinex / "patchers" / found.id / "patchers.dll").exists())


def mark_origin(path, address, page=""):
    """Record where a file came from, the way this system's browsers do."""
    if plat.HOST == plat.MACOS:
        blob = plistlib.dumps([address, page], fmt=plistlib.FMT_BINARY)
        subprocess.run(["/usr/bin/xattr", "-wx", "com.apple.metadata:kMDItemWhereFroms",
                        blob.hex(), str(path)], check=True)
    elif plat.HOST == plat.WINDOWS:
        with open(str(path) + ":Zone.Identifier", "w") as handle:
            handle.write("[ZoneTransfer]\nZoneId=3\nReferrerUrl=%s\nHostUrl=%s\n"
                         % (page, address))
    else:
        os.setxattr(str(path), "user.xdg.origin.url", address.encode())
        os.setxattr(str(path), "user.xdg.referrer.url", page.encode())


def age(path, seconds=60):
    when = time.time() - seconds
    os.utime(str(path), (when, when))


def zip_of(path, dll, inside=None):
    with zipfile.ZipFile(str(path), "w") as zf:
        if dll:
            zf.write(str(FIXTURES / dll), inside or dll)
        else:
            zf.writestr("Knight.png", b"not a dll")
    return path


def test_origins():
    path = WORK / "origin.zip"
    path.write_bytes(b"x")
    equal("origin: nothing recorded", arrivals.from_nexus(path), (False, ""))
    try:
        mark_origin(path, NEXUS_FILE, NEXUS_PAGE % OURS)
    except OSError:
        print("skip  origin: this disk keeps no file attributes")
        return
    equal("origin: Nexus, with the game", arrivals.from_nexus(path), (True, OURS))
    mark_origin(path, NEXUS_FILE, "https://www.nexusmods.com/games/%s/mods/12" % OURS)
    equal("origin: the newer page address", arrivals.from_nexus(path), (True, OURS))
    mark_origin(path, NEXUS_FILE, "https://www.nexusmods.com/")
    equal("origin: page withheld", arrivals.from_nexus(path), (True, ""))
    for name, address in (("a link out of a Nexus page", "https://evil.example/Mod.zip"),
                          ("a lookalike host", "https://nexusmods.com.evil.example/Mod.zip"),
                          ("a lookalike prefix", "https://notnexusmods.com/Mod.zip"),
                          ("a name in the path", "https://evil.example/nexusmods.com/Mod.zip"),
                          ("a login in the address", "https://nexusmods.com@evil.example/M.zip"),
                          ("an unencrypted address", "http://nexusmods.com/Mod.zip")):
        mark_origin(path, address, NEXUS_PAGE % OURS)
        equal("origin: not fooled by " + name, arrivals.from_nexus(path)[0], False)


def test_watcher():
    folder = WORK / "watched"
    folder.mkdir()
    zip_of(folder / "Old.zip", MINE)
    origin = {}
    real, arrivals.from_nexus = arrivals.from_nexus, lambda p: origin.get(p.name, (False, ""))

    def watcher():
        return arrivals.Watcher(folder, OURS, mods_mod.describe_archive,
                                lambda p: arrivals.for_this_game(p, conf))

    def names(found):
        return sorted(a.path.name for a in found)

    def add(name, dll, where=None, old=True):
        if where:
            origin[name] = where
        path = zip_of(folder / name, dll)
        if old:
            age(path)
        os.utime(str(folder))
        return path

    try:
        conf = game_conf()
        watch = watcher()
        check("watch: the first run says so", watch.fresh)
        equal("watch: what was already there is left alone", watch.poll(), [])

        add("Mod-12-1-2-1700000000.zip", MINE, (True, OURS))
        found = watch.poll()
        equal("watch: a new Nexus mod is noticed", names(found), ["Mod-12-1-2-1700000000.zip"])
        check("watch: and trusted", found and found[0].trusted)
        equal("watch: only once", watch.poll(), [])

        add("Elsewhere-12-1-2-1700000000.zip", MINE)
        found = watch.poll()
        check("watch: a Nexus-looking name alone isn't trusted",
              len(found) == 1 and not found[0].trusted)
        add("Theirs.zip", THEIRS)
        equal("watch: the other game's mod is ignored", watch.poll(), [])
        add("Wrong.zip", MINE, (True, "skyrim"))
        equal("watch: another game's Nexus page is ignored", watch.poll(), [])
        add("Photos.zip", None)
        equal("watch: an ordinary zip is ignored", watch.poll(), [])
        add("Skin.zip", None, (True, OURS))
        found = watch.poll()
        check("watch: a Nexus file with no DLL is explained, not installed",
              len(found) == 1 and found[0].description is None and not found[0].trusted)

        path = add("Arriving.zip", MINE, old=False)
        equal("watch: a file that just appeared waits", watch.poll(), [])
        equal("watch: then is taken once it stops changing", names(watch.poll()),
              ["Arriving.zip"])
        whole = path.read_bytes()
        (folder / "Slow.zip").write_bytes(whole[:900])
        equal("watch: half a zip waits", watch.poll() + watch.poll() + watch.poll(), [])
        (folder / "Slow.zip").write_bytes(whole)
        equal("watch: and is taken when complete",
              names(watch.poll() + watch.poll() + watch.poll()), ["Slow.zip"])
        (folder / "Browser.zip.crdownload").write_bytes(whole)
        (folder / "Firefox.zip").write_bytes(b"")
        equal("watch: unfinished browser files wait", watch.poll() + watch.poll(), [])
        (folder / "Firefox.zip").unlink()

        (folder / "Unzipped-12-1-2-1700000000").mkdir()
        shutil.copy(str(FIXTURES / MINE), str(folder / "Unzipped-12-1-2-1700000000"))
        watch.poll()
        equal("watch: a folder Safari unzipped is found", names(watch.poll()),
              ["Unzipped-12-1-2-1700000000"])

        add("Closed.zip", MINE)
        again = watcher()
        check("watch: the record survives a restart", not again.fresh)
        equal("watch: downloads made while closed are found", names(again.poll()),
              ["Closed.zip"])
        path = add("ByHand.zip", MINE)
        again.note(path)
        equal("watch: one installed by hand isn't offered again", again.poll(), [])

        away = arrivals.Watcher(WORK / "not-there", OURS, mods_mod.describe_archive, None)
        equal("watch: a missing folder is harmless", away.poll(), [])
    finally:
        arrivals.from_nexus = real


def test_other_archives():
    source = WORK / "Packed-12-1-2-1700000000"
    source.mkdir()
    shutil.copy(str(FIXTURES / MINE), str(source))
    packed = WORK / "Packed-12-1-2-1700000000.7z"
    tool = next((t for t in archives._tools() if t[0] in ("tar", "7z")), None)
    if tool:
        command = ([tool[1], "--format", "7zip", "-cf", str(packed), MINE] if tool[0] == "tar"
                   else [tool[1], "a", str(packed), MINE])
        subprocess.run(command, cwd=str(source), stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL)
    if not packed.exists() or archives.names(packed) is None:
        print("skip  7z: no tool here to make or read one")
        return
    conf = game_conf()
    equal("7z: contents listed", archives.names(packed), [MINE])
    equal("7z: recognised as a mod", mods_mod.describe_archive(packed), "1 dll")
    equal("7z: and for this game", arrivals.for_this_game(packed, conf), arrivals.YES)
    found = mods_mod.install_archive(packed, conf)
    found = found[0] if isinstance(found, list) else found
    equal("7z: installed with its Nexus id and version",
          (found.source, found.source_id, found.version), ("nexus", "12", "1.2"))
    check("7z: the DLL is in place", any(Path(conf_mods(conf)).rglob(MINE)))


def main():
    for test in (test_versions, test_closure, test_audit, test_find, test_reinstall,
                 test_log_summary, test_macho, test_wine_registry, test_paths,
                 test_self_update, test_which_game, test_unpacked_folder, test_origins,
                 test_watcher, test_other_archives):
        test()
    print("-" * 30)
    if FAILED:
        print("%d of %d failed" % (len(FAILED), len(PASSED) + len(FAILED)))
        return 1
    print("all %d checks passed" % len(PASSED))
    return 0


if __name__ == "__main__":
    sys.exit(main())
