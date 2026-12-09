"""Launching Silksong and reading its BepInEx log.

Starting the game is the one job that changes completely between platforms.
A Windows build loads BepInEx by itself, because winhttp.dll sits next to the
exe and Windows picks it up; the macOS and Linux builds have no such hook, so
the loader ships a run_bepinex.sh that sets DYLD_INSERT_LIBRARIES / LD_PRELOAD
and then execs the game. Running a native build any other way boots it vanilla,
which is the single most confusing way for modding to fail, so that script is
preferred over the executable whenever it is there.
"""

import re
import time
from pathlib import Path

from . import config as cfg
from . import platforms as plat

BEPINEX_SCRIPT = "run_bepinex.sh"


class LaunchError(Exception):
    pass


def is_running():
    """True if a Silksong process (or its Wine wrapper) is already up."""
    return plat.game_is_running()


def resolve_wrapper(conf):
    """The .app to open. Falls back to walking up from the game folder."""
    wrapper = conf.wrapper
    if wrapper and wrapper.exists():
        return wrapper
    return cfg.wrapper_for(conf.game)


def from_steam(game_dir):
    """True if this copy sits inside a Steam library, Proton prefix included."""
    if game_dir is None:
        return False
    parts = {part.lower() for part in game_dir.parts}
    return "steamapps" in parts or "steam" in parts


def loader_script(conf):
    """The run_bepinex.sh that belongs to this install, if it is usable."""
    if conf.game is None:
        return None
    script = conf.game / BEPINEX_SCRIPT
    return script if plat.is_file(script) else None


ROSETTA = Path("/Library/Apple/usr/libexec/oah/libRosettaRuntime")


def mac_plan(conf):
    """How the loader can get into the macOS build on this Mac.

    BepInEx injects libdoorstop.dylib, and a library can only be loaded into a
    process of the same architecture. The Silksong pack ships an x86_64-only
    dylib, so on Apple Silicon the game has to run under Rosetta or the
    injection silently fails and the game boots vanilla.

    Returns {"arch": "x86_64" | None, "problem": str | None, "game": set,
    "loader": set}. `arch` is what to force with `arch -<arch>`; None means
    run as normal.
    """
    plan = {"arch": None, "problem": None, "game": set(), "loader": set()}
    if conf.game is None:
        return plan
    binary = plat.game_binary(conf.game)
    plan["game"] = plat.macho_archs(binary) if binary else set()
    plan["loader"] = plat.macho_archs(conf.game / "libdoorstop.dylib")
    if not plan["game"] or not plan["loader"]:
        return plan                         # can't tell; don't second-guess

    common = plan["game"] & plan["loader"]
    native = "arm64" if plat.apple_silicon() else "x86_64"
    if native in common:
        return plan
    if "x86_64" in common and plat.apple_silicon():
        plan["arch"] = "x86_64"
        if not plat.is_file(ROSETTA):
            plan["problem"] = (
                "Mods need the game to run under Rosetta, which isn't installed.\n"
                "  Install it once with:  softwareupdate --install-rosetta --agree-to-license")
        return plan
    plan["problem"] = (
        "The game is %s only but the loader is %s only, so mods can't load.\n"
        "  A newer BepInEx pack may fix this - try /setup to reinstall it."
        % ("/".join(sorted(plan["game"])), "/".join(sorted(plan["loader"]))))
    return plan


def launch(conf):
    """Start the game. Returns a short description of how it was started."""
    if not conf.configured:
        raise LaunchError("No game path configured. Run /setup first.")

    executable, build = plat.executable(conf.game)
    if executable is None:
        raise LaunchError("Couldn't find an executable in %s." % conf.game)

    if conf["launch_via_steam"]:
        described = _try_steam(conf, build)
        if described:
            return described

    wrapper = resolve_wrapper(conf)
    if conf["launch_via_wrapper"] and wrapper and plat.HOST == plat.MACOS:
        return _open_wrapper(wrapper)

    if build == plat.HOST:
        return _launch_native(conf, executable, build)
    if build == plat.WINDOWS:
        return _launch_windows_build(conf, executable, wrapper)
    raise LaunchError(
        "This is the %s build and you're on %s. Beastfly can manage its mods,\n"
        "  but only %s can run it." % (_build_name(build), plat.HOST_LABEL,
                                       _build_name(build)))


# ------------------------------------------------------------- strategies

def _launch_native(conf, executable, build):
    """A build compiled for this machine."""
    script = loader_script(conf)
    if script is not None and build != plat.WINDOWS:
        # The loader's own launcher: it exports the doorstop environment and
        # then execs the game, which is the only way mods load on macOS/Linux.
        plat.make_executable(script)
        command = ["/bin/sh", str(script), executable.name]
        how = "%s (mods loaded)" % BEPINEX_SCRIPT
        if build == plat.MACOS:
            plan = mac_plan(conf)
            if plan["problem"]:
                raise LaunchError(plan["problem"])
            if plan["arch"]:
                # The arch preference survives the exec inside the script, so
                # the game itself comes up as x86_64 and can take the dylib.
                command = ["arch", "-" + plan["arch"]] + command
                how = "%s under Rosetta (mods loaded)" % BEPINEX_SCRIPT
        try:
            plat.spawn(command, cwd=conf.game)
        except OSError as error:
            raise LaunchError("Could not run %s (%s)." % (BEPINEX_SCRIPT, error))
        return how

    if build == plat.MACOS:
        opener = plat.opener()
        if opener is None:
            raise LaunchError("Couldn't find `open` to start %s." % executable.name)
        try:
            plat.spawn(opener + [str(executable)])
        except OSError as error:
            raise LaunchError("Could not open %s (%s)." % (executable.name, error))
        return executable.name

    try:
        plat.spawn([str(executable)], cwd=conf.game)
    except OSError as error:
        raise LaunchError("Could not start the game (%s)." % error)
    return "the %s build" % _build_name(build).lower()


def _launch_windows_build(conf, executable, wrapper):
    """A Windows build on a Mac or a Linux box: something has to translate."""
    if wrapper:
        if plat.HOST == plat.MACOS:
            return _open_wrapper(wrapper)
        raise LaunchError(
            "%s is a macOS wrapper and this is %s. Point the Silksong path at\n"
            "  the Wine prefix instead, via /settings."
            % (wrapper.name, plat.HOST_LABEL))

    prefix = plat.prefix_of(conf.game)
    wine = plat.wine_command()
    if prefix is not None and wine:
        # WINEDLLOVERRIDES makes Wine load BepInEx's winhttp.dll instead of
        # its own, whatever the prefix's registry says.
        environment = plat.wine_env(prefix.parent)
        try:
            plat.spawn([wine, str(executable)], cwd=conf.game, env=environment)
        except OSError as error:
            raise LaunchError("Could not start Wine (%s)." % error)
        return "wine in %s" % prefix.parent.name

    described = _try_steam(conf, plat.WINDOWS)
    if described:
        return described

    if conf["launch_via_wrapper"]:
        raise LaunchError(
            "This is the Windows build and nothing here can run it directly.\n"
            "  Install Wine, or start it from Steam/Lutris/Porting Kit yourself -\n"
            "  mods are already in place either way.")
    raise LaunchError(
        "'Launch through Wine wrapper' is off and this is the Windows build.\n"
        "  Turn it back on in /settings, or start the game yourself.")


def _try_steam(conf, build):
    """Hand the game to Steam, if Steam is here and this copy came from it."""
    if not from_steam(conf.game):
        return None
    command = plat.steam_command()
    if command is None:
        return None
    try:
        plat.spawn(command)
    except OSError:
        return None
    if build != plat.WINDOWS and loader_script(conf) is not None:
        # Steam starts the executable, not run_bepinex.sh, so unless the user
        # has set launch options the game comes up vanilla.
        return "Steam (set launch options for mods - see /path)"
    return "Steam"


def _open_wrapper(wrapper):
    """Exactly what double-clicking the wrapper in Finder does."""
    opener = plat.opener()
    if opener is None:
        raise LaunchError(
            "Opening a .app wrapper needs macOS. On Linux, point the Silksong "
            "path at your Wine prefix and launch it yourself.")
    try:
        plat.spawn(opener + [str(wrapper)])
    except OSError as error:
        raise LaunchError("Could not open %s (%s)." % (wrapper.name, error))
    return wrapper.name


def _build_name(build):
    return {plat.WINDOWS: "Windows", plat.MACOS: "macOS",
            plat.LINUX: "Linux"}.get(build, str(build))


def steam_launch_options(conf):
    """The Steam launch-options line that makes this install load mods.

    Steam runs the game's own executable, so on macOS and Linux the loader
    has to be wedged in front of it, and under Proton Wine has to be told to
    use BepInEx's winhttp.dll. There is no API for any of this - the string
    has to be pasted into Steam by hand. None when nothing is needed.
    """
    if conf.game is None or not from_steam(conf.game):
        return None
    build = plat.build_of(conf.game)
    if build == plat.WINDOWS:
        if plat.HOST == plat.LINUX:
            return 'WINEDLLOVERRIDES="%s" %%command%%' % plat.WINE_OVERRIDE
        return None
    script = loader_script(conf)
    if script is None or plat.HOST == plat.WINDOWS:
        return None
    if build == plat.MACOS and mac_plan(conf)["arch"]:
        return 'arch -%s "%s" %%command%%' % (mac_plan(conf)["arch"], script)
    return '"%s" %%command%%' % script


# ------------------------------------------------------------------ logs

def log_path(conf):
    if not conf.bepinex:
        return None
    candidate = conf.bepinex / "LogOutput.log"
    return candidate if candidate.exists() else None


def read_log(conf, lines=40, only_errors=False, path=None):
    path = path or log_path(conf)
    if path is None:
        return None, []
    try:
        # BepInEx logs are UTF-8 but can carry stray bytes from mod output.
        content = path.read_text(encoding="utf-8", errors="replace").split("\n")
    except OSError:
        return path, []
    if only_errors:
        content = [l for l in content
                   if any(tag in l for tag in ("Error", "Warning", "Exception", "Fatal"))]
    return path, [l for l in content if l.strip()][-lines:]


def log_age(conf, path=None):
    path = path or log_path(conf)
    if path is None:
        return None
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return None


# BepInEx announces each plugin as it loads, then says whether it worked:
#   [Info   :   BepInEx] Loading [ShowDamage 2.0.4]
#   [Error  :   BepInEx] Error loading [Broken 1.0.0] : ...
#   [Warning:   BepInEx] Could not load [Needy 1.0.0] because it has missing dependencies: ...
_LOADING = re.compile(r"Loading \[(?P<name>.+?) (?P<version>[^ \]]+)\]")
_FAILED = re.compile(r"(?:Error loading|Could not load|Skipping) \[(?P<name>.+?)(?: (?P<version>[^ \]]+))?\][ :]*(?P<why>.*)")
_VERSION = re.compile(r"BepInEx (?P<version>\d+\.\d+[\d.]*)")
_CHAINLOADER = "Chainloader started"
_DONE = "Chainloader startup complete"


def log_summary(conf):
    """What the last run's BepInEx log says, or None if there's no log.

    Returns {"bepinex", "started", "finished", "loaded": [(name, version)],
    "failed": [(name, reason)], "errors": int}.
    """
    path = log_path(conf)
    if path is None:
        return None
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    summary = {"bepinex": "", "started": False, "finished": False,
               "loaded": [], "failed": [], "duplicates": [], "errors": 0, "path": path}
    for line in text.splitlines():
        if not summary["bepinex"]:
            match = _VERSION.search(line)
            if match:
                summary["bepinex"] = match.group("version")
        if _CHAINLOADER in line:
            summary["started"] = True
        if _DONE in line:
            summary["finished"] = True
        failed = _FAILED.search(line)
        if failed:
            why = failed.group("why").strip()[:160]
            if "newer version exists" in why:
                # Two copies installed; BepInEx kept the newer one.
                summary["duplicates"].append(failed.group("name"))
            else:
                summary["failed"].append((failed.group("name"), why))
            continue
        loading = _LOADING.search(line)
        if loading:
            summary["loaded"].append((loading.group("name"), loading.group("version")))
        if line.startswith("[Error") or line.startswith("[Fatal"):
            summary["errors"] += 1
    return summary


def player_log(conf):
    """Unity's Player.log for this install - the record when BepInEx never ran."""
    logs = plat.player_logs(conf.game) if conf.game else []
    if not logs:
        return None
    try:
        return max(logs, key=lambda path: path.stat().st_mtime)
    except OSError:
        return logs[0]
