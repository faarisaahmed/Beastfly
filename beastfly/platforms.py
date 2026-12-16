"""Where Silksong lives, and how to start it, on each machine it runs on.

Silksong ships native builds for Windows, macOS and Linux, and people buy it
from Steam, GOG, the Xbox app and Epic. On top of that the Windows build gets
run on macOS through Porting Kit, Whisky and CrossOver, and on Linux through
Proton, Lutris, Heroic and Bottles. The mod tree is identical in every one of
those cases - BepInEx's Silksong pack carries winhttp.dll, libdoorstop.so and
libdoorstop.dylib side by side - so the only things that actually differ are
paths and the command used to start the game.

All of that lives here, so config, saves and launching can stay platform-blind.
"""

import os
import platform
import plistlib
import re
import shutil
import string
import struct
import subprocess
import sys
from pathlib import Path

HOME = Path.home()

WINDOWS = "windows"
MACOS = "macos"
LINUX = "linux"


def _host():
    if sys.platform.startswith("win") or os.name == "nt":
        return WINDOWS
    if sys.platform == "darwin":
        return MACOS
    return LINUX          # anything else is close enough to Linux to try


HOST = _host()
HOST_LABEL = {WINDOWS: "Windows", MACOS: "macOS", LINUX: "Linux"}[HOST]

# Silksong's Steam app id, taken from the steam_appid.txt in BepInEx's own
# Silksong pack. Used to find Proton prefixes and to hand the game to Steam.
STEAM_APP_ID = "1030300"

# The install folder, whichever store it came from. Xbox nests the real files
# one more level down in Content/.
GAME_DIR_NAMES = ("Hollow Knight Silksong", "Hollow Knight Silksong Content",
                  "Hollow Knight Silksong Demo", "Silksong")

WINDOWS_EXE = "Hollow Knight Silksong.exe"
MACOS_APP = "Hollow Knight Silksong.app"
# Unity's Linux player keeps the plain name; .x86_64 shows up on older builds.
LINUX_BINARIES = ("Hollow Knight Silksong", "Hollow Knight Silksong.x86_64")
# Every Unity build has this beside its executable, which is what tells a Linux
# binary apart from the folder of the same name that contains it.
DATA_DIR = "Hollow Knight Silksong_Data"


# ------------------------------------------------------------ filesystem

def is_dir(path):
    """is_dir() that shrugs off the unreadable corners of /Applications."""
    try:
        return path.is_dir()
    except OSError:
        return False


def is_file(path):
    try:
        return path.is_file()
    except OSError:
        return False


def exists(path):
    try:
        return path.exists()
    except OSError:
        return False


def listdir(path):
    try:
        return list(path.iterdir())
    except OSError:
        return []


def children(path, limit=400):
    """Immediate subdirectories, capped so a huge folder can't stall a scan."""
    return [p for p in listdir(path)[:limit] if is_dir(p)]


# ------------------------------------------------------- build detection

def executable(game_dir):
    """The thing you actually run in `game_dir`, as (path, build).

    `build` is the platform the *game* was compiled for, which is not always
    the platform you are on: a Mac running Porting Kit has a Windows build.
    Returns (None, None) when the folder holds no Silksong at all.
    """
    if game_dir is None:
        return None, None
    game_dir = Path(game_dir)

    exe = game_dir / WINDOWS_EXE
    if is_file(exe):
        return exe, WINDOWS

    app = game_dir / MACOS_APP
    if is_dir(app):
        return app, MACOS

    if is_dir(game_dir / DATA_DIR):
        for name in LINUX_BINARIES:
            binary = game_dir / name
            if is_file(binary):
                return binary, LINUX

    return None, None


def game_assembly(game_dir):
    """The game's own code, Managed/Assembly-CSharp.dll, or None."""
    path, build = executable(game_dir)
    if path is None:
        return None
    data = path / "Contents/Resources/Data" if build == MACOS else path.parent / DATA_DIR
    return data / "Managed/Assembly-CSharp.dll"


def build_of(game_dir):
    return executable(game_dir)[1]


def holds_game(game_dir):
    return executable(game_dir)[0] is not None


def app_info(app):
    """Info.plist of a macOS bundle as a dict, or {} if it can't be read."""
    try:
        with open(str(Path(app) / "Contents/Info.plist"), "rb") as handle:
            data = plistlib.load(handle)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError, plistlib.InvalidFileException):
        return {}


def app_binary(app):
    """The real executable inside an .app: Contents/MacOS/<CFBundleExecutable>."""
    app = Path(app)
    name = app_info(app).get("CFBundleExecutable")
    if name and is_file(app / "Contents/MacOS" / name):
        return app / "Contents/MacOS" / name
    # No readable plist: a bundle normally holds exactly one binary.
    binaries = [p for p in listdir(app / "Contents/MacOS") if is_file(p)]
    return binaries[0] if len(binaries) == 1 else None


def game_binary(game_dir):
    """The file the CPU actually runs - what to check architectures against."""
    path, build = executable(game_dir)
    if path is None:
        return None
    if build == MACOS:
        return app_binary(path)
    return path


# Mach-O CPU types for the two architectures a Mac can run.
_CPU_X86_64 = 0x01000007
_CPU_ARM64 = 0x0100000C
_CPU_NAMES = {_CPU_X86_64: "x86_64", _CPU_ARM64: "arm64"}


def macho_archs(path):
    """Architectures in a Mach-O file or universal binary, e.g. {"x86_64"}.

    Parsed by hand so it works on a Mac without the Xcode tools (lipo and
    otool aren't there by default). Returns an empty set for anything that
    isn't Mach-O.
    """
    try:
        with open(str(path), "rb") as handle:
            head = handle.read(4096)
    except OSError:
        return set()
    if len(head) < 8:
        return set()
    magic = struct.unpack(">I", head[:4])[0]
    found = set()
    if magic in (0xCAFEBABE, 0xCAFEBABF):          # universal ("fat") binary
        wide = magic == 0xCAFEBABF
        count = struct.unpack(">I", head[4:8])[0]
        # Java class files share this magic; they have a huge "count".
        if count > 20:
            return set()
        step = 32 if wide else 20
        for index in range(count):
            offset = 8 + index * step
            if offset + 4 > len(head):
                break
            cpu = struct.unpack(">I", head[offset:offset + 4])[0]
            found.add(_CPU_NAMES.get(cpu, "other"))
        return found
    for order in ("<", ">"):
        magic = struct.unpack(order + "I", head[:4])[0]
        if magic in (0xFEEDFACF, 0xFEEDFACE):
            cpu = struct.unpack(order + "I", head[4:8])[0]
            return {_CPU_NAMES.get(cpu, "other")}
    return set()


_apple_silicon = None


def apple_silicon():
    """True on an M-series Mac, even when this Python runs under Rosetta."""
    global _apple_silicon
    if _apple_silicon is not None:
        return _apple_silicon
    result = False
    if HOST == MACOS:
        if platform.machine() == "arm64":
            result = True
        else:
            try:
                out = subprocess.run(["sysctl", "-n", "hw.optional.arm64"],
                                     capture_output=True, text=True, timeout=5)
                result = out.stdout.strip() == "1"
            except (OSError, subprocess.SubprocessError):
                result = False
    _apple_silicon = result
    return result


def runs_natively(build):
    """True if this machine can start that build without a compatibility layer."""
    return build == HOST


def prefix_of(path):
    """The drive_c a path sits inside, or None if it isn't in a Wine prefix."""
    if path is None:
        return None
    for parent in [Path(path)] + list(Path(path).parents):
        if parent.name == "drive_c":
            return parent
    return None


# ------------------------------------------------------------ Steam

_VDF_PATH = re.compile(r'"path"\s*"([^"]+)"')


def _steam_roots():
    if HOST == WINDOWS:
        roots = [_program_files("Steam"), _program_files("Steam", x86=False),
                 Path("C:/Steam")]
    elif HOST == MACOS:
        roots = [HOME / "Library/Application Support/Steam"]
    else:
        roots = [
            HOME / ".steam/steam",
            HOME / ".steam/root",
            HOME / ".local/share/Steam",
            # Flatpak keeps its own copy of everything under ~/.var.
            HOME / ".var/app/com.valvesoftware.Steam/.local/share/Steam",
            HOME / "snap/steam/common/.local/share/Steam",
        ]
    return [r for r in roots if r is not None and is_dir(r)]


def steam_libraries():
    """Every steamapps folder Steam knows about, including extra drives.

    Steam records additional libraries in libraryfolders.vdf. Parsing it is the
    difference between finding a game on D: and telling the user we looked.
    """
    found, seen = [], set()

    def add(apps):
        try:
            resolved = apps.resolve()
        except OSError:
            return
        if resolved in seen or not is_dir(resolved):
            return
        seen.add(resolved)
        found.append(resolved)

    for root in _steam_roots():
        apps = root / "steamapps"
        add(apps)
        manifest = apps / "libraryfolders.vdf"
        try:
            text = manifest.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for raw in _VDF_PATH.findall(text):
            # VDF escapes backslashes, so "D:\\Games" comes through doubled.
            add(Path(raw.replace("\\\\", "\\")) / "steamapps")
    return found


def proton_prefixes():
    """drive_c folders Proton made for Silksong, newest library first."""
    out = []
    for library in steam_libraries():
        drive_c = library / "compatdata" / STEAM_APP_ID / "pfx" / "drive_c"
        if is_dir(drive_c):
            out.append(drive_c)
    return out


# ------------------------------------------------------- native installs

def _program_files(*parts, **kwargs):
    """A path under Program Files, honouring the env vars Windows sets."""
    if kwargs.get("x86", True):
        base = os.environ.get("ProgramFiles(x86)") or "C:/Program Files (x86)"
    else:
        base = os.environ.get("ProgramFiles") or "C:/Program Files"
    return Path(base).joinpath(*parts)


def _drives():
    """Drive roots that exist, so C:, D: and an external E: all get searched."""
    if HOST != WINDOWS:
        return []
    # A: and B: are the floppy letters; probing them can spin up a card
    # reader and, on an empty drive, pop a "no disk" dialog.
    return [Path("%s:/" % letter) for letter in string.ascii_uppercase[2:]
            if is_dir(Path("%s:/" % letter))]


# Store layouts inside a Windows filesystem - a real one, or a Wine drive_c.
WINDOWS_STORE_DIRS = (
    "GOG Games",
    "Program Files (x86)/Steam/steamapps/common",
    "Program Files/Steam/steamapps/common",
    "SteamLibrary/steamapps/common",
    "Steam/steamapps/common",
    "Games",
    "XboxGames",
    "Program Files/Epic Games",
    "Program Files (x86)/Epic Games",
    "Program Files (x86)/GOG Galaxy/Games",
    "Program Files/GOG Galaxy/Games",
    "Program Files",
    "Program Files (x86)",
)


def windows_roots():
    """(folder, store) pairs to look for a Windows install under `folder`."""
    out = []
    for drive in _drives():
        for store in WINDOWS_STORE_DIRS:
            candidate = drive / store
            if is_dir(candidate):
                out.append((candidate, _store_name(store)))
    return out


def _store_name(store):
    lowered = store.lower()
    if "steam" in lowered:
        return "steam"
    if "gog" in lowered:
        return "gog"
    if "xbox" in lowered:
        return "xbox"
    if "epic" in lowered:
        return "epic"
    return "installed"


def native_roots():
    """(folder, store) pairs that hold native builds for this platform."""
    out = [(library / "common", "steam") for library in steam_libraries()]

    if HOST == MACOS:
        out += [(HOME / "Applications", "installed"),
                (Path("/Applications"), "installed"),
                (HOME / "Games", "installed"),
                (HOME / "Library/Application Support/GOG.com", "gog")]
    elif HOST == LINUX:
        out += [(HOME / "GOG Games", "gog"),
                (HOME / "Games", "installed"),
                (HOME / "Games/Heroic", "gog"),
                (HOME / ".itch/apps", "itch")]
    elif HOST == WINDOWS:
        out += windows_roots()

    return [(root, store) for root, store in out if is_dir(root)]


# --------------------------------------------------------- Wine prefixes

def _glob_prefixes(root, tail="drive_c", depth=1):
    """drive_c folders `depth` levels under `root`."""
    out = []
    if not is_dir(root):
        return out
    frontier = [(root, 0)]
    while frontier:
        current, level = frontier.pop()
        candidate = current / tail
        if is_dir(candidate):
            out.append(candidate)
        if level < depth:
            for child in children(current, limit=60):
                frontier.append((child, level + 1))
    return out


def _app_roots():
    """Folders where a Wineskin/Porting Kit .app plausibly sits."""
    return [HOME / "Applications", Path("/Applications"), HOME / "Downloads",
            HOME / "Documents", HOME / "Games", HOME / "Desktop",
            HOME / "Library/Application Support/Porting Kit",
            HOME / "Applications/Wineskin", HOME / "Applications/Porting Kit"]


def _app_bundles(root):
    """.app bundles in `root`, and one folder down (~/Documents/Games/X.app)."""
    out = []
    for entry in listdir(root)[:400]:
        if entry.name.endswith(".app"):
            out.append(entry)
        elif is_dir(entry) and not entry.name.startswith("."):
            out += [child for child in listdir(entry)[:200] if child.name.endswith(".app")]
    return out


def _app_prefixes(app):
    """drive_c locations for Wineskin, CrossOver and Whisky style wrappers."""
    return [app / "Contents/SharedSupport/prefix/drive_c",
            app / "Contents/drive_c",
            app / "drive_c"]


def wine_prefixes():
    """Every Wine prefix worth searching, as (drive_c, wrapper, kind).

    `wrapper` is the .app to open when launching, when there is one. `kind`
    names the tool so the install list can say where a copy came from.
    """
    out, seen = [], set()

    def add(drive_c, wrapper, kind):
        if not is_dir(drive_c):
            return
        try:
            resolved = drive_c.resolve()
        except OSError:
            return
        if resolved in seen:
            return
        seen.add(resolved)
        out.append((resolved, wrapper, kind))

    if HOST == MACOS:
        for root in _app_roots():
            for app in _app_bundles(root):
                kind = "wineskin" if is_dir(app / "Contents/Wineskin.app") else "porting-kit"
                for drive_c in _app_prefixes(app):
                    add(drive_c, app, kind)
            for entry in listdir(root):
                if is_dir(entry / "drive_c"):
                    add(entry / "drive_c", None, "wine-prefix")
        for bottles in (HOME / "Library/Application Support/CrossOver/Bottles",
                        HOME / "Library/Containers/com.codeweavers.CrossOver"
                               "/Data/Library/Application Support/CrossOver/Bottles"):
            for bottle in children(bottles):
                add(bottle / "drive_c", None, "crossover")
        whisky = (HOME / "Library/Containers/com.isaacmarovitz.Whisky/Bottles")
        for bottle in children(whisky):
            add(bottle / "drive_c", None, "whisky")

    elif HOST == LINUX:
        add(HOME / ".wine/drive_c", None, "wine-prefix")
        for root in (HOME / ".local/share/wineprefixes",
                     HOME / "Games",
                     HOME / ".local/share/lutris/runners/winesteam/prefix"):
            for drive_c in _glob_prefixes(root, depth=1):
                add(drive_c, None, "wine-prefix")
        # Heroic and Bottles each bury the prefix a level or two down.
        for root in (HOME / "Games/Heroic/Prefixes",
                     HOME / ".var/app/com.heroicgameslauncher.hgl/config/heroic/Prefixes"):
            for drive_c in _glob_prefixes(root, tail="pfx/drive_c", depth=2):
                add(drive_c, None, "heroic")
        for root in (HOME / ".local/share/bottles/bottles",
                     HOME / ".var/app/com.usebottles.bottles/data/bottles/bottles"):
            for drive_c in _glob_prefixes(root, depth=1):
                add(drive_c, None, "bottles")
        for drive_c in proton_prefixes():
            add(drive_c, None, "proton")

    return out


# --------------------------------------------------------------- saves

# Unity writes to <persistentDataPath>, which is spelt differently everywhere.
SAVE_FOLDER = "Team Cherry/Hollow Knight Silksong"


def save_candidates(game_dir):
    """Places this install's saves could be, best guess first.

    A Windows build keeps them inside whichever prefix runs it, so the prefix
    around the game is checked before anything on the host.
    """
    out = []

    drive_c = prefix_of(game_dir)
    prefixes = [drive_c] if drive_c else []
    # A Windows build in a Steam library is Proton's: the game sits in
    # steamapps/common but its saves land in steamapps/compatdata.
    if build_of(game_dir) == WINDOWS and HOST != WINDOWS:
        prefixes += proton_prefixes()
    for prefix in prefixes:
        out += _prefix_saves(prefix)

    if HOST == WINDOWS:
        profile = Path(os.environ.get("USERPROFILE") or HOME)
        out.append(profile / "AppData/LocalLow" / SAVE_FOLDER)
    elif HOST == MACOS:
        support = HOME / "Library/Application Support"
        # Unity has used three spellings over the years: nested company/product
        # folders, unity.<company>.<product>, and the app's bundle identifier.
        out.append(support / SAVE_FOLDER)
        out.append(support / "unity.Team Cherry.Hollow Knight Silksong")
        executable_path, build = executable(game_dir)
        if build == MACOS:
            bundle_id = app_info(executable_path).get("CFBundleIdentifier")
            if bundle_id:
                out.append(support / bundle_id)
    else:
        out.append(HOME / ".config/unity3d" / SAVE_FOLDER)
        out.append(HOME / ".var/app/com.valvesoftware.Steam/.config/unity3d" / SAVE_FOLDER)

    unique = []
    for path in out:
        if is_dir(path) and path not in unique:
            unique.append(path)
    # A folder that actually holds save slots beats an empty one the game (or
    # an old install) left behind - stable sort keeps the order otherwise.
    unique.sort(key=lambda path: 0 if has_saves(path) else 1)
    return unique


def has_saves(folder):
    """True if a save folder holds at least one userN.dat, at any depth."""
    try:
        for index, path in enumerate(Path(folder).rglob("user*.dat")):
            return True
    except OSError:
        return False
    return False


def _prefix_saves(drive_c):
    """AppData/LocalLow saves for every user inside a Wine prefix."""
    out = []
    users = drive_c / "users"
    if not is_dir(users):
        return out
    for user in sorted(listdir(users)):
        if user.name in ("Public", "public"):
            continue
        candidate = user / "AppData/LocalLow" / SAVE_FOLDER
        if is_dir(candidate):
            out.append(candidate)
    return out


# -------------------------------------------------------- other managers

def manager_roots():
    """Where r2modman-style managers keep their own BepInEx trees."""
    if HOST == WINDOWS:
        appdata = Path(os.environ.get("APPDATA") or (HOME / "AppData/Roaming"))
        return [appdata / "r2modmanPlus-local",
                appdata / "ThunderstoreModManager",
                Path(os.environ.get("LOCALAPPDATA") or (HOME / "AppData/Local"))
                / "cogfly"]
    if HOST == MACOS:
        support = HOME / "Library/Application Support"
        return [support / "r2modmanPlus-local",
                support / "ThunderstoreModManager",
                support / "cogfly",
                HOME / ".cogfly"]
    return [HOME / ".config/r2modmanPlus-local",
            HOME / ".config/ThunderstoreModManager",
            HOME / ".config/cogfly",
            HOME / ".cogfly"]


# ------------------------------------------------------------ processes

def game_is_running():
    """True if a Silksong process (or the wrapper running it) is already up.

    Matches the game's own executable name rather than any command line that
    mentions Silksong, so an editor open on a mod folder doesn't count.
    """
    if HOST == WINDOWS:
        command = ["tasklist", "/fo", "csv", "/nh"]
    else:
        command = ["ps", "-A", "-o", "pid=,args="]
    try:
        output = subprocess.run(command, capture_output=True, text=True,
                                timeout=10).stdout
    except (OSError, subprocess.SubprocessError):
        return False
    own = str(os.getpid())
    for line in output.splitlines():
        lowered = line.lower()
        if "hollow knight silksong" not in lowered:
            continue
        if "beastfly" in lowered or line.strip().startswith(own + " "):
            continue
        if HOST == WINDOWS:
            if lowered.startswith('"hollow knight silksong'):
                return True
            continue
        # The binary itself, the .exe under Wine, or the .app bundle.
        if re.search(r"hollow knight silksong(\.exe|\.x86_64|\.app/contents/macos/|$|\s)",
                     lowered):
            return True
    return False


def spawn(command, cwd=None, env=None):
    """Start a detached process, letting it outlive this shell."""
    options = {"stdout": subprocess.DEVNULL, "stderr": subprocess.DEVNULL}
    if cwd is not None:
        options["cwd"] = str(cwd)
    if env is not None:
        options["env"] = env
    if HOST == WINDOWS:
        # Without this the game dies with the terminal it was started from.
        options["creationflags"] = getattr(subprocess, "DETACHED_PROCESS", 0)
    else:
        options["start_new_session"] = True
    subprocess.Popen([str(part) for part in command], **options)


def opener():
    """The command that hands a path to the desktop, or None if there isn't one."""
    if HOST == MACOS:
        return ["open"] if shutil.which("open") else None
    if HOST == WINDOWS:
        return ["cmd", "/c", "start", ""]
    for candidate in ("xdg-open", "gio"):
        if shutil.which(candidate):
            return [candidate, "open"] if candidate == "gio" else [candidate]
    return None


def steam_command(app_id=STEAM_APP_ID):
    """How to ask Steam to launch the game, or None if Steam isn't installed."""
    if shutil.which("steam"):
        return ["steam", "-applaunch", app_id]
    if HOST == MACOS:
        for steam_app in (Path("/Applications/Steam.app"), HOME / "Applications/Steam.app"):
            if is_dir(steam_app) and shutil.which("open"):
                return ["open", "steam://rungameid/%s" % app_id]
    if HOST == WINDOWS:
        exe = _program_files("Steam", "steam.exe")
        if is_file(exe):
            return [str(exe), "-applaunch", app_id]
    launcher = opener()
    if launcher and HOST == LINUX:
        return launcher + ["steam://rungameid/%s" % app_id]
    return None


def wine_command():
    """The wine binary to run a Windows exe with, if one is on PATH."""
    for candidate in ("wine64", "wine"):
        found = shutil.which(candidate)
        if found:
            return found
    return None


# BepInEx on the Windows build hooks in by shipping its own winhttp.dll. Wine
# prefers its built-in copy unless told otherwise, which is the single most
# common reason mods do nothing under Wine, Proton and the Mac wrappers.
WINE_OVERRIDE = "winhttp=n,b"


def wine_env(prefix_root, base=None):
    """Environment for running the Windows build under Wine with BepInEx."""
    environment = dict(os.environ if base is None else base)
    environment["WINEPREFIX"] = str(prefix_root)
    existing = environment.get("WINEDLLOVERRIDES", "")
    if "winhttp" not in existing.lower():
        environment["WINEDLLOVERRIDES"] = (
            WINE_OVERRIDE + (";" + existing if existing else ""))
    return environment


def winhttp_override(drive_c):
    """How the prefix's registry overrides winhttp: "native", "builtin", or None.

    Reads user.reg directly - it's plain text - so this works without Wine
    installed, which is the usual state of a Mac with a wrapper app.
    """
    if drive_c is None:
        return None
    registry = Path(drive_c).parent / "user.reg"
    try:
        text = registry.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    section = re.search(r"^\[Software\\\\Wine\\\\DllOverrides\][^\n]*\n(.*?)(?:^\[|\Z)",
                        text, re.M | re.S)
    if not section:
        return None
    match = re.search(r'^"\*?winhttp"="([^"]*)"', section.group(1), re.M | re.I)
    if not match:
        return None
    value = match.group(1).lower().replace(" ", "")
    if not value:
        return "disabled"
    return "native" if value.startswith("n") else "builtin"


def set_winhttp_override(drive_c):
    """Write winhttp=native,builtin into the prefix's user.reg.

    Only safe while Wine isn't running in that prefix - wineserver rewrites
    the file on exit - so callers check that the game is closed first.
    """
    registry = Path(drive_c).parent / "user.reg"
    text = registry.read_text(encoding="utf-8", errors="replace")
    line = '"winhttp"="native,builtin"'
    header = re.search(r"^\[Software\\\\Wine\\\\DllOverrides\][^\n]*\n", text, re.M)
    existing = re.compile(r'^"\*?winhttp"="[^"]*"\s*$', re.M | re.I)
    if header:
        body_start = header.end()
        following = re.search(r"^\[", text[body_start:], re.M)
        body_end = body_start + following.start() if following else len(text)
        body = text[body_start:body_end]
        if existing.search(body):
            body = existing.sub(line, body)
        else:
            # Keep Wine's own "#time=" metadata lines directly under the header.
            meta = re.match(r"(?:#[^\n]*\n)*", body).end()
            body = body[:meta] + line + "\n" + body[meta:]
        text = text[:body_start] + body + text[body_end:]
    else:
        text = text.rstrip("\n") + "\n\n[Software\\\\Wine\\\\DllOverrides]\n" + line + "\n"
    registry.write_text(text, encoding="utf-8")
    return registry


# ------------------------------------------------------------- macOS only

def spotlight(query, limit=20):
    """Paths Spotlight knows for a query, or [] when it's off or not a Mac."""
    if HOST != MACOS or not shutil.which("mdfind"):
        return []
    try:
        out = subprocess.run(["mdfind", query], capture_output=True, text=True,
                             timeout=8).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [Path(line) for line in out.splitlines() if line.strip()][:limit]


def quarantined(path):
    """True if macOS has flagged a file as downloaded from the internet.

    A quarantined libdoorstop.dylib is refused by dyld, which looks exactly
    like BepInEx not being installed. Browsers and Archive Utility set the flag
    when someone unpacks the pack by hand; Beastfly's own downloads don't.
    """
    if HOST != MACOS or not shutil.which("xattr"):
        return False
    try:
        result = subprocess.run(["xattr", "-p", "com.apple.quarantine", str(path)],
                                capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return False
    return result.returncode == 0


def clear_quarantine(paths):
    """Drop the quarantine flag. Returns the paths it was removed from."""
    cleared = []
    for path in paths:
        if not quarantined(path):
            continue
        try:
            subprocess.run(["xattr", "-dr", "com.apple.quarantine", str(path)],
                           capture_output=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        if not quarantined(path):
            cleared.append(path)
    return cleared


def signing(app):
    """What macOS will let an .app load, judged from its code signature.

    Returns {"signed", "hardened", "allows_injection"} or None if codesign
    isn't available. A hardened-runtime binary ignores DYLD_INSERT_LIBRARIES
    unless it carries the allow-dyld-environment-variables entitlement, and
    refuses unsigned libraries unless library validation is off - either one
    stops doorstop dead with no error.
    """
    if HOST != MACOS or not shutil.which("codesign"):
        return None
    try:
        detail = subprocess.run(["codesign", "-dv", "--verbose=2", str(app)],
                                capture_output=True, text=True, timeout=15)
        entitlements = subprocess.run(
            ["codesign", "-d", "--entitlements", ":-", str(app)],
            capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    text = detail.stderr + detail.stdout
    signed = detail.returncode == 0 and "not signed" not in text
    flags = re.search(r"flags=0x([0-9a-f]+)", text)
    hardened = bool(flags and int(flags.group(1), 16) & 0x10000)
    granted = entitlements.stdout + entitlements.stderr
    allows = (not hardened) or (
        "allow-dyld-environment-variables" in granted
        and "disable-library-validation" in granted)
    return {"signed": signed, "hardened": hardened, "allows_injection": allows}


def resign_adhoc(app):
    """Re-sign an .app ad hoc, without the hardened runtime.

    This is the standard fix when a Mac game's signature blocks injected
    libraries. Steam's "Verify integrity of game files" undoes it.
    """
    result = subprocess.run(["codesign", "--force", "--deep", "--sign", "-", str(app)],
                            capture_output=True, text=True, timeout=180)
    if result.returncode != 0:
        raise OSError((result.stderr or result.stdout).strip() or "codesign failed")


# ------------------------------------------------------------ Unity logs

def player_logs(game_dir):
    """Where Unity writes Player.log for this install, best guess first.

    BepInEx's own log only exists once the loader runs. When it never does,
    Player.log is the only record of what happened.
    """
    out = []
    for folder in save_candidates(game_dir):
        out.append(folder / "Player.log")
    if HOST == MACOS:
        out.append(HOME / "Library/Logs/Team Cherry/Hollow Knight Silksong/Player.log")
    elif HOST == LINUX:
        out.append(HOME / ".config/unity3d" / SAVE_FOLDER / "Player.log")
    return [path for path in out if is_file(path)]


def make_executable(path):
    """chmod +x, ignoring platforms and filesystems where that means nothing."""
    try:
        mode = path.stat().st_mode
        path.chmod(mode | 0o111)
        return True
    except OSError:
        return False
