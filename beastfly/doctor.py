"""/doctor: walk the whole chain from "game installed" to "mods loaded".

Modding fails silently far more often than it fails loudly: the game boots,
looks normal, and simply has no mods in it. Every link in the chain that can
cause that is checked here, on the platform it applies to, and each problem
that Beastfly can fix carries the fix with it.
"""

import time

from . import game as game_mod
from . import mods as mods_mod
from . import platforms as plat
from . import saves as saves_mod

OK, WARN, FAIL, INFO = "ok", "warn", "fail", "info"


class Check:
    def __init__(self, status, title, detail=(), fix=None, fix_label=""):
        self.status = status
        self.title = title
        self.detail = list(detail)
        # A callable taking no arguments that returns a short result message.
        self.fix = fix
        self.fix_label = fix_label


def run(conf, installed, deps_report=None):
    """Every check that applies to this install, in the order they matter."""
    checks = []
    if not conf.configured:
        checks.append(Check(FAIL, "No game configured", ["Run /setup to find Silksong."]))
        return checks

    executable, build = plat.executable(conf.game)
    if executable is None:
        checks.append(Check(FAIL, "No Silksong in the configured folder",
                            [str(conf.game), "Run /setup to point Beastfly at the game."]))
        return checks
    checks.append(Check(OK, "Game found", ["%s build · %s" % (
        _build_name(build),
        "runs natively" if plat.runs_natively(build) else "via a compatibility layer"),
        str(conf.game)]))

    if not conf.bepinex_installed:
        checks.append(Check(FAIL, "BepInEx is not installed",
                            ["Nothing loads without it. /setup installs it."]))
        return checks
    pack = conf["bepinex_pack"]
    checks.append(Check(OK, "BepInEx installed",
                        [pack if pack else str(conf.bepinex)]))

    if build == plat.WINDOWS:
        checks += _windows_hook(conf)
    else:
        checks += _unix_hook(conf, build)

    checks += _last_run(conf, installed)
    checks += _duplicates(installed)
    if deps_report is not None:
        checks.append(_dependencies(deps_report))
    checks.append(_saves(conf))
    return checks


# ------------------------------------------------------------ loader hook

def _windows_hook(conf):
    checks = []
    hook = conf.game / "winhttp.dll"
    ini = conf.game / "doorstop_config.ini"
    missing = [p.name for p in (hook, ini) if not plat.is_file(p)]
    if missing:
        checks.append(Check(FAIL, "Loader hook missing",
                            ["%s should sit next to the exe." % " and ".join(missing),
                             "Reinstall BepInEx with /setup."]))
        return checks

    enabled, target = _doorstop_ini(ini)
    if enabled is False:
        checks.append(Check(FAIL, "Doorstop is switched off",
                            ["doorstop_config.ini has enabled = false."],
                            fix=lambda: _enable_doorstop(ini),
                            fix_label="Switch it back on"))
    elif target and not plat.is_file(conf.game / target.replace("\\", "/")):
        checks.append(Check(FAIL, "Doorstop points at a missing file",
                            ["target_assembly = %s" % target]))
    else:
        checks.append(Check(OK, "Loader hook in place", ["winhttp.dll + doorstop_config.ini"]))

    if plat.HOST != plat.WINDOWS:
        checks.append(_wine_override(conf))
    return checks


def _wine_override(conf):
    """Wine has to load BepInEx's winhttp.dll instead of its own."""
    drive_c = plat.prefix_of(conf.game)
    proton = drive_c is None and game_mod.from_steam(conf.game)
    if proton:
        prefixes = plat.proton_prefixes()
        drive_c = prefixes[0] if prefixes else None

    state = plat.winhttp_override(drive_c) if drive_c else None
    if state == "native":
        return Check(OK, "Wine loads BepInEx's winhttp.dll",
                     ["winhttp is set to native in the prefix."])

    detail = ["Wine uses its own winhttp.dll unless told otherwise, so BepInEx",
              "never starts and the game runs vanilla."]
    if proton:
        detail += ["In Steam: Silksong → Properties → Launch Options:",
                   'WINEDLLOVERRIDES="%s" %%command%%' % plat.WINE_OVERRIDE]
    fix = None
    if drive_c is not None and plat.is_file(drive_c.parent / "user.reg"):
        def fix(prefix=drive_c):
            if plat.game_is_running():
                return "Close the game first - Wine rewrites the registry on exit."
            path = plat.set_winhttp_override(prefix)
            return "Set winhttp to native,builtin in %s." % path
    elif not proton:
        detail += ["Fix it in winecfg → Libraries: add winhttp, set it to native, builtin."]
    return Check(FAIL if state in ("builtin", "disabled") else WARN,
                 "Wine may not load BepInEx" if state is None
                 else "Wine is set to skip BepInEx's winhttp.dll",
                 detail, fix=fix, fix_label="Set winhttp to native in the prefix")


def _unix_hook(conf, build):
    checks = []
    script = conf.game / game_mod.BEPINEX_SCRIPT
    library = conf.game / ("libdoorstop.dylib" if build == plat.MACOS else "libdoorstop.so")

    missing = [p.name for p in (script, library) if not plat.is_file(p)]
    if missing:
        checks.append(Check(FAIL, "Loader launcher missing",
                            ["%s should sit next to the game." % " and ".join(missing),
                             "Reinstall BepInEx with /setup."]))
        return checks

    if plat.HOST != plat.WINDOWS and not _executable(script):
        checks.append(Check(FAIL, "run_bepinex.sh can't be run",
                            ["It lost its executable bit when it was unzipped."],
                            fix=lambda: _make_runnable(conf), fix_label="Make it executable"))
    else:
        checks.append(Check(OK, "Loader launcher ready", ["run_bepinex.sh + " + library.name]))

    if build == plat.MACOS and plat.HOST == plat.MACOS:
        checks += _mac_checks(conf, script, library)

    options = game_mod.steam_launch_options(conf)
    if options:
        checks.append(Check(INFO, "Starting from Steam needs launch options",
                            ["Steam runs the game directly, which skips the loader.",
                             "Silksong → Properties → Launch Options:", options,
                             "/launch works without this."]))
    return checks


def _mac_checks(conf, script, library):
    checks = []
    plan = game_mod.mac_plan(conf)
    game_archs = "/".join(sorted(plan["game"])) or "unknown"
    loader_archs = "/".join(sorted(plan["loader"])) or "unknown"
    if plan["problem"]:
        checks.append(Check(FAIL, "Mods can't load on this Mac yet",
                            plan["problem"].replace("\n  ", "\n").split("\n")))
    elif plan["arch"]:
        checks.append(Check(OK, "Apple Silicon: game runs under Rosetta",
                            ["Game is %s, the loader is %s only." % (game_archs, loader_archs),
                             "/launch starts it under Rosetta so the loader can attach."]))
    elif plan["game"]:
        checks.append(Check(OK, "Game and loader architectures match",
                            ["game %s · loader %s" % (game_archs, loader_archs)]))

    flagged = [p for p in (script, library) if plat.quarantined(p)]
    if flagged:
        checks.append(Check(FAIL, "macOS has quarantined the loader",
                            ["%s came from a browser download, so dyld refuses it."
                             % ", ".join(p.name for p in flagged)],
                            fix=lambda: "Cleared %d file(s)." % len(plat.clear_quarantine(flagged)),
                            fix_label="Clear the quarantine flag"))

    app = conf.game / plat.MACOS_APP
    signature = plat.signing(app)
    if signature and not signature["allows_injection"]:
        def fix(app=app):
            if plat.game_is_running():
                return "Close the game first."
            plat.resign_adhoc(app)
            return "Re-signed %s. Steam's file verification will undo this." % app.name
        checks.append(Check(FAIL, "The game's signature blocks the loader",
                            ["It uses the hardened runtime, which ignores injected",
                             "libraries. Re-signing it ad hoc lifts that. This changes",
                             "the app bundle; Steam's file verification undoes it."],
                            fix=fix, fix_label="Re-sign the game ad hoc"))
    elif signature:
        checks.append(Check(OK, "Code signature allows the loader",
                            ["hardened runtime off" if not signature["hardened"]
                             else "hardened runtime, with the needed entitlements"]))
    return checks


# ------------------------------------------------------------- last run

def _last_run(conf, installed):
    summary = game_mod.log_summary(conf)
    player = game_mod.player_log(conf)
    log_age = game_mod.log_age(conf)
    player_age = _age(player)

    if summary is None:
        if player_age is not None:
            return [Check(FAIL, "The game ran, but BepInEx never started",
                          ["Unity wrote Player.log %s, and there's no BepInEx log."
                           % _ago(player_age),
                           "The loader hook isn't running - see the checks above."])]
        return [Check(INFO, "No BepInEx log yet", ["Launch the game once with /launch."])]

    checks = []
    # Player.log is rewritten on every run. If it's much newer than BepInEx's
    # log, the game has been started since without the loader.
    if player_age is not None and log_age is not None and log_age - player_age > 120:
        checks.append(Check(WARN, "The last run didn't load BepInEx",
                            ["Player.log is from %s, the BepInEx log from %s."
                             % (_ago(player_age), _ago(log_age)),
                             "Start the game with /launch, or set Steam's launch options."]))

    if not summary["started"]:
        checks.append(Check(WARN, "BepInEx started but its chainloader didn't",
                            ["/logs shows how far it got."]))
        return checks

    loaded = len(summary["loaded"])
    enabled = sum(1 for m in installed if m.enabled and _has_assemblies(m))
    detail = ["%d plugin%s loaded %s%s" % (
        loaded, "" if loaded == 1 else "s", _ago(log_age or 0),
        (" · BepInEx " + summary["bepinex"]) if summary["bepinex"] else "")]
    if summary["failed"]:
        for name, why in summary["failed"][:6]:
            detail.append("✗ %s  %s" % (name, why))
        checks.insert(len(checks) - (1 if summary["duplicates"] else 0), Check(FAIL, "%d plugin%s failed to load last run" % (
            len(summary["failed"]), "" if len(summary["failed"]) == 1 else "s"),
            detail + ["/logs --errors has the details."]))
    if summary["duplicates"]:
        checks.append(Check(WARN, "Older duplicate copies were skipped",
                            ["%s is installed twice; BepInEx loaded the newer copy." % name
                             for name in sorted(set(summary["duplicates"]))]
                            + ["Remove the old one with /remove to tidy up."]))
    if summary["failed"]:
        pass
    elif loaded == 0 and enabled:
        checks.append(Check(WARN, "No plugins loaded last run",
                            detail + ["%d mod%s enabled now - were they added since?"
                                      % (enabled, "" if enabled == 1 else "s")]))
    else:
        checks.append(Check(OK, "Last run loaded cleanly", detail))
    return checks


def _has_assemblies(mod):
    return any(mods_mod._assemblies(root) for root in mod.paths)


def _duplicates(installed):
    """The same assembly enabled twice - BepInEx skips one, often the newer."""
    owners = {}
    for mod in installed:
        if not mod.enabled:
            continue
        for root in mod.paths:
            for assembly in mods_mod._assemblies(root):
                if mods_mod._is_disabled_name(assembly.name):
                    continue
                owners.setdefault(assembly.name.lower(), set()).add(mod.name or mod.id)
    clashes = {name: sorted(mods) for name, mods in owners.items() if len(mods) > 1}
    if not clashes:
        return []
    detail = ["%s in %s" % (name, ", ".join(mods)) for name, mods in sorted(clashes.items())][:6]
    return [Check(WARN, "%d assembl%s installed twice" % (
        len(clashes), "y" if len(clashes) == 1 else "ies"),
        detail + ["BepInEx loads only one copy. Remove or disable the older mod."])]


def _dependencies(report):
    if not report:
        return Check(OK, "Every mod has its dependencies")
    gaps = sum(len(gaps) for _, gaps in report)
    return Check(FAIL, "%d missing dependenc%s" % (gaps, "y" if gaps == 1 else "ies"),
                 ["%s needs %s" % (mod.name or mod.id, ", ".join(g["key"] for g in gaps))
                  for mod, gaps in report][:6] + ["/missing installs them."])


def _saves(conf):
    folder = saves_mod.find_save_dir(conf)
    if folder is None:
        return Check(INFO, "No save folder yet", ["It appears after the first save in game."])
    return Check(OK, "Save folder found", [str(folder)])


# ------------------------------------------------------------- helpers

def _doorstop_ini(path):
    """(enabled, target_assembly) from doorstop_config.ini, None where unknown."""
    enabled, target = None, ""
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None, ""
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#") or "=" not in stripped:
            continue
        key, value = [part.strip() for part in stripped.split("=", 1)]
        if key.lower() == "enabled":
            enabled = value.lower() in ("true", "1", "yes")
        elif key.lower() in ("target_assembly", "targetassembly"):
            target = value
    return enabled, target


def _enable_doorstop(ini):
    lines = ini.read_text(encoding="utf-8", errors="replace").splitlines()
    out = []
    for line in lines:
        key = line.split("=", 1)[0].strip().lower() if "=" in line else ""
        out.append("enabled = true" if key == "enabled" and not line.strip().startswith("#")
                   else line)
    ini.write_text("\n".join(out) + "\n", encoding="utf-8")
    return "Doorstop enabled."


def _make_runnable(conf):
    fixed = mods_mod.make_loader_runnable(conf)
    return "Fixed %s." % ", ".join(p.name for p in fixed) if fixed else "Nothing to fix."


def _executable(path):
    import os
    return os.access(str(path), os.X_OK)


def _age(path):
    if path is None:
        return None
    try:
        return time.time() - path.stat().st_mtime
    except OSError:
        return None


def _ago(seconds):
    from .ui import ago
    return ago(seconds)


def _build_name(build):
    return {plat.WINDOWS: "Windows", plat.MACOS: "macOS",
            plat.LINUX: "Linux"}.get(build, str(build))
