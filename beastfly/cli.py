"""The Beastfly command loop: dispatch, rendering, and every command."""

import os
import sys
import tempfile
import time
from pathlib import Path

from . import archives
from . import arrivals as arrivals_mod
from . import config as cfg
from . import deps as deps_mod
from . import doctor as doctor_mod
from . import game as game_mod
from . import keys
from . import mods as mods_mod
from . import picker
from . import platforms as plat
from . import prompt as prompt_mod
from . import saves as saves_mod
from . import selfupdate
from . import ui
from .config import Config, find_bepinex, find_installs
from .ui import ago as _ago, size as _bytes
from .profiles import Profiles, ProfileError
from .sources import nexus, thunderstore

PROMPT = "beastfly> "


class App:
    def __init__(self):
        self.conf = Config()
        self.profiles = Profiles()
        self._mods = None
        self.running = True
        # Set once BepInEx has been offered, so a "no" isn't re-asked on
        # every command for the rest of the session.
        self.asked_bepinex = False
        self._watcher = None
        self.in_repl = False

    # ------------------------------------------------------------ state

    def mods(self, refresh=False):
        if self._mods is None or refresh:
            self._mods = mods_mod.scan(self.conf)
        return self._mods

    def invalidate(self):
        self._mods = None

    def require_game(self):
        if not self.conf.configured:
            if self.conf["game_path"] and relocate(self):
                ensure_bepinex(self)
                return True
            ui.fail("No game path configured yet. Run " + ui.accent("/setup") + ".")
            return False
        ensure_bepinex(self)
        return True

    def pick_mod(self, query, action="use"):
        """Resolve a user-typed name to one installed mod, asking if ambiguous."""
        matches = mods_mod.find(self.mods(), query)
        if not matches:
            ui.fail("No installed mod matching " + ui.bold(query) + ".")
            ui.info("/ls lists what's installed.")
            return None
        if len(matches) == 1:
            return matches[0]
        return ui.choose(
            "Which mod to %s?" % action,
            matches[:12],
            lambda m: ("%s %s" % (ui.state(m.enabled), m.name or m.id),
                       " ".join(x for x in (m.version, m.id) if x)),
        )

    def pending_updates(self):
        """{mod id: newer version} from the cached Thunderstore index only.

        Never touches the network, so it's safe for startup and list views.
        """
        listing = thunderstore.cached(self.conf)
        if not listing:
            return {}
        by_name = {thunderstore.full_name(p).lower(): p for p in listing}
        out = {}
        for mod in self.mods():
            if mod.source != "thunderstore" or not mod.source_id or not mod.version:
                continue
            package = by_name.get(mod.source_id.replace("/", "-").lower())
            if package and thunderstore.is_newer(thunderstore.version_of(package), mod.version):
                out[mod.id] = thunderstore.version_of(package)
        return out

    # ------------------------------------------------------------ dispatch

    def dispatch(self, line):
        line = line.strip()
        if not line:
            return
        line = line.lstrip("/").strip()
        if not line:
            return
        parts = line.split()
        name, args = parts[0].lower(), parts[1:]

        handler = COMMANDS.get(name)
        if handler is None:
            suggestions = [c for c in COMMANDS if c.startswith(name)]
            ui.fail("Unknown command " + ui.bold("/" + name) + ".")
            if suggestions:
                ui.info("Did you mean: " + ", ".join("/" + s for s in sorted(suggestions)))
            else:
                ui.info("/help lists everything.")
            return
        self.guard(name, handler[0], self, args)

    @staticmethod
    def guard(name, action, *args):
        """Run one command, turning whatever goes wrong into a message."""
        try:
            action(*args)
        except (ProfileError, mods_mod.InstallError, mods_mod.UnsafePath,
                game_mod.LaunchError, thunderstore.SourceError,
                nexus.NexusError) as error:
            ui.fail(str(error))
        except KeyboardInterrupt:
            print()
            ui.info("Cancelled.")
        except Exception as error:                    # noqa: BLE001 - see below
            # A bug in one command must not take down the session. Show enough
            # to report it, then carry on.
            print()
            ui.fail("%s: %s" % (type(error).__name__, error))
            ui.info("That's a bug in Beastfly, not your setup.")
            ui.info("Details: BEASTFLY_DEBUG=1 beastfly %s" % name)
            if os.environ.get("BEASTFLY_DEBUG"):
                import traceback
                traceback.print_exc()

    # ------------------------------------------------------------ downloads

    def watcher(self):
        """Keeps an eye on Downloads; None while that's off or has no point."""
        if not self.conf["watch_downloads"] or not self.conf.configured:
            return None
        folder = self.conf.downloads
        if self._watcher is None or self._watcher.folder != Path(folder):
            self._watcher = arrivals_mod.Watcher(
                folder, self.conf["nexus_game_slug"], mods_mod.describe_archive,
                lambda path: arrivals_mod.for_this_game(path, self.conf))
        return self._watcher

    def new_downloads(self):
        watcher = self.watcher()
        return watcher.poll() if watcher else []

    def repl(self):
        print()
        print(ui.title())
        self.in_repl = prompt_mod.interactive()
        self.startup_report()
        entries = menu_entries()
        provider = arg_provider(self)
        history = []
        interrupts = 0
        while self.running:
            try:
                line = prompt_mod.read_line(ui.accent(PROMPT), entries, history,
                                            provider, watch=self.new_downloads)
            except prompt_mod.Interrupted as found:
                self.guard("add", _take_in, self, found.payload)
                continue
            except EOFError:
                print()
                cmd_exit(self, [])
                break
            except KeyboardInterrupt:
                print()
                interrupts += 1
                if interrupts >= 2:
                    cmd_exit(self, [])
                    break
                ui.info("Press Ctrl-C again to exit, or /exit.")
                continue
            interrupts = 0
            if line.strip() and (not history or history[-1] != line.strip()):
                history.append(line.strip())
            self.dispatch(line)

    def startup_report(self):
        print()
        if (self.conf["check_updates"] and self.conf["show_update_notifications"]
                and not os.environ.get("BEASTFLY_NO_SELF_UPDATE")):
            newer = selfupdate.cached_newer()
            if newer:
                ui.note("Beastfly %s is out - %s to get it." % (
                    newer, ui.accent(selfupdate.managed_elsewhere() or "type /update")))
            selfupdate.refresh_in_background()
        if not self.conf.configured:
            ui.note("No game set up yet. Type " + ui.accent("/setup") + " to find Silksong.")
            print()
            return
        installed = self.mods()
        enabled = sum(1 for m in installed if m.enabled)
        drifted = ui.warn(" *") if self.profiles.modified(installed) else ""
        build = plat.build_of(self.conf.game)
        where = {plat.WINDOWS: "Windows", plat.MACOS: "macOS",
                 plat.LINUX: "Linux"}.get(build, "unknown")
        if build and not plat.runs_natively(build):
            where += " build via " + (self.conf.wrapper.name if self.conf.wrapper
                                      else "Wine")
        loader = (ui.ok("BepInEx ready") if self.conf.bepinex_installed
                  else ui.bad("BepInEx missing"))
        print("  " + ui.accent(ui.ACTIVE) + " " + ui.bold(ui.white(self.profiles.active))
              + drifted + ui.grey("  ·  %d of %s on  ·  " % (
                  enabled, ui.plural(len(installed), "mod")))
              + loader + ui.grey("  ·  " + where))
        if not self.conf.bepinex_installed:
            # Nothing else works without the loader, so deal with it before
            # showing update counts and a prompt.
            print()
            ensure_bepinex(self)
        if self.conf["show_update_notifications"] and self.conf["check_updates"]:
            pending = self.pending_updates()
            if pending:
                ui.note("%s available - %s." % (ui.plural(len(pending), "update"),
                                                ui.accent("/updates")))
        # The slash menu is the whole interface, but a bare prompt doesn't
        # advertise it - the first thing to type has to be on screen.
        if sys.stdin.isatty():
            ui.info("Type " + ui.accent("/") + ui.grey(" for commands, ")
                    + ui.accent("/doctor") + ui.grey(" if mods aren't loading."))
            watcher = self.watcher() if self.in_repl else None
            if watcher and watcher.fresh:
                ui.info("Download a mod from Nexus and it installs itself from now on.")
        print()


# ==================================================================== MODS

def cmd_ls(app, args):
    if not app.require_game():
        return
    installed = app.mods(refresh=True)
    if not installed:
        print()
        ui.info("No mods installed. /search browses Thunderstore, /add installs.")
        print()
        return

    show_disabled_only = "--disabled" in args
    show_enabled_only = "--enabled" in args
    listing = [m for m in installed
               if not (show_disabled_only and m.enabled)
               and not (show_enabled_only and not m.enabled)]
    updates = app.pending_updates()

    enabled = sum(1 for m in installed if m.enabled)
    print()
    print(ui.header("Mods  " + ui.grey("· profile " + app.profiles.active)))
    print()

    rows, group = [], object()
    for mod in listing:
        if mod.group != group:
            group = mod.group
            if group:
                rows.append([ui.grey(group + "/"), "", "", ""])
        indent = "  " if mod.group else ""
        name = mod.name or mod.id
        label = indent + ui.state(mod.enabled) + " " + (
            ui.white(name) if mod.enabled else ui.grey(name))
        version = mod.version or ui.grey("—")
        if mod.id in updates:
            version = mod.version + ui.warn(" " + ui.UPDATE + " " + updates[mod.id])
        rows.append([label, version, ui.grey(_source_label(mod)),
                     ui.grey(ui.truncate(mod.description or "", 60))])
    for line in ui.table(rows):
        print(line)

    print()
    summary = "%s · %d on · %d off" % (ui.plural(len(installed), "mod"), enabled,
                                       len(installed) - enabled)
    if updates:
        summary += " · " + ui.warn("%s available" % ui.plural(len(updates), "update"))
    ui.info(summary)
    print()


def _source_label(mod):
    return {"thunderstore": "thunderstore", "nexus": "nexus"}.get(mod.source, "manual")


def _mod_row(mod, label, updates):
    """A picker row for an installed mod, with its description as the detail."""
    meta = " ".join(x for x in (mod.version, _source_label(mod)) if x)
    badge = ""
    if mod.id in updates:
        badge = ui.warn(ui.UPDATE)
        meta += "  " + ui.warn("→ " + updates[mod.id])
    detail = mod.description or ""
    if mod.dependencies:
        names = [thunderstore.split_dependency(d)[0].split("-", 1)[-1]
                 for d in mod.dependencies if not deps_mod.is_bepinex(d)]
        if names:
            detail = (detail + "  ·  " if detail else "") + "needs " + ", ".join(names)
    return picker.Row(label, meta, checked=mod.enabled, payload=mod, detail=detail,
                      badge=badge)


def cmd_toggle(app, args):
    """Turn mods on and off. A name flips that mod; no name opens the list."""
    if not app.require_game():
        return
    if args:
        mod = app.pick_mod(" ".join(args), "toggle")
        if mod is None:
            return
        return _toggle(app, [mod.id], not mod.enabled)

    installed = app.mods(refresh=True)
    if not installed:
        ui.info("No mods installed. /search browses Thunderstore, /add installs.")
        return
    if not picker.available():
        return cmd_ls(app, [])

    labels = _label_for(installed)
    updates = app.pending_updates()
    rows, group = [], object()
    for mod in installed:
        if mod.group != group:
            group = mod.group
            if group:
                rows.append(picker.Row.section(group + "/"))
        rows.append(_mod_row(mod, labels[mod.id], updates))
    header = (ui.bold(ui.white("Mods")) + ui.grey("  ·  profile ")
              + ui.white(app.profiles.active) + ui.grey("  ·  %s installed"
                                                       % ui.plural(len(installed), "mod")))

    result = picker.checklist(header, rows, footer=(
        "↑↓ move   space toggle   a all   n none   / filter   enter save   q cancel"))
    if result is None:
        ui.info("No changes.")
        return
    _note_if_running(app)

    changed = []
    for row in result:
        if row.heading:
            continue
        mod = row.payload
        if row.checked != mod.enabled:
            if mods_mod.set_enabled(mod, row.checked, app.conf.bepinex):
                changed.append((mod, row.checked))

    if not changed:
        ui.info("No changes.")
        return
    for mod, enabled in changed:
        print("  " + ui.state(enabled) + " " + (mod.name or mod.id)
              + ui.grey("  " + ("on" if enabled else "off")))

    app.invalidate()
    if app.conf["remember_profile"]:
        app.profiles.store(app.profiles.active, app.mods(refresh=True))
        ui.good("%s · saved to %s." % (ui.plural(len(changed), "change"),
                                       app.profiles.active))
    else:
        ui.good("%s updated." % ui.plural(len(changed), "mod"))
        _drift_hint(app)
    _warn_new_gaps(app, [mod for mod, enabled in changed if enabled])


def _warn_new_gaps(app, switched_on):
    """After switching mods on, say if any of them now can't load."""
    if not switched_on:
        return
    ids = {m.id for m in switched_on}
    report = [(mod, gaps) for mod, gaps in deps_mod.audit(app.mods(), app.conf, True)
              if mod.id in ids]
    if not report:
        return
    print()
    for mod, gaps in report:
        ui.note("%s needs %s" % (mod.name or mod.id, ", ".join(
            "%s (%s)" % (g["key"], g["problem"]) for g in gaps)))
    ui.info("/missing fixes these.")


def cmd_info(app, args):
    if not args:
        return usage("/info <mod>")
    if not app.require_game():
        return
    mod = app.pick_mod(" ".join(args), "inspect")
    if mod is None:
        return

    print()
    print(ui.header(mod.name or mod.id))
    print()
    rows = [
        ("Id", mod.id),
        ("Version", mod.version or ui.grey("unknown")),
        ("Author", mod.author or ui.grey("unknown")),
        ("Source", {"thunderstore": "Thunderstore", "nexus": "Nexus Mods"}.get(
            mod.source, "Manual install")),
        ("Status", ui.ok("enabled") if mod.enabled else ui.bad("disabled")),
    ]
    if mod.source == "nexus" and mod.source_id:
        rows.append(("Nexus page", nexus.page_url(app.conf, mod.source_id)))
    elif mod.website:
        rows.append(("Website", mod.website))
    for label, value in rows:
        print(ui.field(label, value, 14))

    if mod.description:
        print()
        print(ui.field("About", "", 14).rstrip())
        for line in _wrap(mod.description, ui.width() - 20):
            print("      " + ui.grey(line))

    print()
    print("  " + ui.white("Files"))
    for root in mod.paths:
        try:
            shown = root.relative_to(app.conf.bepinex)
        except ValueError:
            shown = root
        print("      " + ui.grey("BepInEx/" + str(shown)))

    if app.conf["show_deps"]:
        print()
        print("  " + ui.white("Dependencies"))
        tree = deps_mod.tree(mod, app.mods(), app.conf)
        if not tree["children"]:
            print("      " + ui.grey("none declared"))
        else:
            _print_branches(tree["children"], "      ")
        gaps = deps_mod.missing(mod, app.mods(), app.conf)
        if gaps:
            print()
            ui.note("%s not installed:" % ui.plural(len(gaps), "dependency", "dependencies"))
            _report_missing(app, [
                {"dependency": g, "key": thunderstore.split_dependency(g)[0],
                 "wanted": thunderstore.split_dependency(g)[1],
                 "package": deps_mod.available(g, app.conf)} for g in gaps])
            ui.info("/missing installs the ones on Thunderstore.")
    print()


def _print_branches(children, prefix):
    for index, node in enumerate(children):
        last = index == len(children) - 1
        elbow = "└── " if last else "├── "
        note = ui.grey("  " + node["note"]) if node["note"] else ""
        mark = ui.ok(ui.ON) if node["ok"] else ui.bad(ui.OFF)
        print(ui.grey(prefix + elbow) + node["label"] + " " + mark + note)
        if node["children"]:
            _print_branches(node["children"], prefix + ("    " if last else "│   "))


def cmd_enable(app, args):
    _toggle(app, args, True)


def cmd_disable(app, args):
    _toggle(app, args, False)


def _toggle(app, args, enabled):
    verb = "enable" if enabled else "disable"
    if not args:
        # Nothing named: the checklist is a better answer than a usage line.
        if picker.available():
            return cmd_toggle(app, [])
        return usage("/%s <mod>" % verb)
    if not app.require_game():
        return

    if args[0] in ("--all", "all"):
        targets = [m for m in app.mods() if m.enabled != enabled]
        if not targets:
            ui.info("Nothing to %s." % verb)
            return
        if not ui.confirm("%s %s?" % (verb.capitalize(), ui.plural(len(targets), "mod")), True):
            return
        for mod in targets:
            mods_mod.set_enabled(mod, enabled, app.conf.bepinex)
        ui.good("%sd %s." % (verb.capitalize(), ui.plural(len(targets), "mod")))
        app.invalidate()
        _drift_hint(app)
        return

    mod = app.pick_mod(" ".join(args), verb)
    if mod is None:
        return
    if mod.enabled == enabled:
        ui.info("%s is already %sd." % (mod.id, verb))
        return

    _note_if_running(app)
    touched = mods_mod.set_enabled(mod, enabled, app.conf.bepinex)
    if not touched:
        ui.fail("Couldn't rename any assemblies for %s. Is the game running?" % mod.id)
        return
    ui.good("%s %s." % (mod.name or mod.id, verb + "d"))

    app.invalidate()
    if enabled:
        _warn_new_gaps(app, [mod])
    _drift_hint(app)


def cmd_remove(app, args):
    if not args:
        return usage("/remove <mod>")
    if not app.require_game():
        return
    mod = app.pick_mod(" ".join(args), "remove")
    if mod is None:
        return

    dependents = _dependents(app, mod)
    if dependents:
        ui.note("%s is required by: %s" % (mod.id, ", ".join(d.id for d in dependents)))

    if app.conf["confirm_remove"]:
        print()
        for root in mod.paths:
            print("  " + ui.grey("delete " + str(root)))
        print()
        if not ui.confirm("Remove %s?" % ui.bold(mod.id), False):
            ui.info("Kept.")
            return

    _note_if_running(app)
    removed = mods_mod.remove(mod, app.conf.bepinex)
    app.profiles.drop_mod(mod.id)
    app.invalidate()
    ui.good("Removed %s (%s)." % (mod.id, ui.plural(len(removed), "path")))


def _report_missing(app, gaps, indent="      "):
    """Print each unmet dependency with what's wrong and somewhere to get it."""
    for gap in gaps:
        problem = gap.get("problem", "missing")
        wanted = ui.grey("  wants " + gap["wanted"]) if gap.get("wanted") else ""
        if problem == "disabled":
            where = ui.warn("  installed but switched off")
        elif problem == "outdated":
            have = gap.get("installed")
            where = ui.warn("  installed %s, too old" % (have.version if have else "?"))
        elif gap.get("package"):
            where = ui.grey("  on Thunderstore")
        else:
            where = ui.grey("  not on Thunderstore")
        print(indent + ui.bad(ui.OFF) + " " + ui.white(gap["key"]) + wanted + where)
        if problem == "disabled":
            continue
        for label, url in deps_mod.links(gap["dependency"], app.conf, gap.get("package")):
            print(indent + "    " + ui.grey(label + ": ") + url)


_running_warned = []


def _note_if_running(app):
    """Say so once per session: a running game won't pick up changes."""
    if _running_warned:
        return
    if game_mod.is_running():
        _running_warned.append(True)
        ui.note("Silksong is running - changes take effect next launch.")


def _drift_hint(app):
    """Nudge towards /profiles save once the live set leaves the saved snapshot."""
    if not app.profiles.modified(app.mods(refresh=True)):
        return
    ui.info("Unsaved changes to profile %s - /profiles save to keep them."
            % app.profiles.active)


def _dependents(app, mod):
    """Installed mods that declare `mod` as a dependency."""
    keys = {mod.id.lower(), (mod.name or "").lower()}
    if mod.source_id:
        keys.add(mod.source_id.replace("/", "-").lower())
    out = []
    for other in app.mods():
        if other.id == mod.id:
            continue
        for dependency in deps_mod.dependencies_of(other, app.conf):
            key, _ = thunderstore.split_dependency(dependency)
            if key.lower() in keys:
                out.append(other)
                break
    return out


def cmd_search(app, args):
    """Browse or search Thunderstore, and install straight from the list."""
    query = " ".join(args).strip()
    with ui.spinner("Loading the Thunderstore index..."):
        results = (thunderstore.search(app.conf, query, limit=80) if query
                   else thunderstore.browse(app.conf, limit=80))
    if not results:
        ui.fail("Nothing on Thunderstore matches " + ui.bold(query) + ".")
        return

    installed = {}
    if app.conf.configured:
        for mod in app.mods():
            if mod.source_id:
                installed[mod.source_id.replace("/", "-").lower()] = mod

    title = ("Thunderstore  " + ui.grey("· " + query) if query
             else "Thunderstore  " + ui.grey("· most downloaded"))
    if not picker.available() or not app.conf.configured:
        _search_listing(title, results, installed)
        return

    rows = []
    for package in results:
        name = thunderstore.full_name(package)
        version = thunderstore.latest(package) or {}
        have = installed.get(name.lower())
        meta = "%s  %s ↓" % (version.get("version_number", ""),
                             _count(thunderstore.downloads(package)))
        badge = ""
        if have is not None:
            newer = thunderstore.is_newer(version.get("version_number"), have.version)
            badge = ui.warn(ui.UPDATE) if newer else ui.ok(ui.ON)
        detail = "%s  ·  by %s" % (version.get("description") or "", package.get("owner", ""))
        deps = [d for d in thunderstore.dependencies(package) if not deps_mod.is_bepinex(d)]
        if deps:
            detail += "  ·  needs " + ", ".join(
                thunderstore.split_dependency(d)[0].split("-", 1)[-1] for d in deps)
        rows.append(picker.Row(package.get("name", name), meta, payload=package,
                               detail=detail, badge=badge))

    header = ui.bold(ui.white(title)) + ui.grey("  ·  ✓ installed  ↑ update")
    result = picker.checklist(header, rows, footer=(
        "↑↓ move   space mark   / filter   enter install marked   q cancel"))
    if result is None:
        ui.info("Nothing installed.")
        return
    chosen = [row.payload for row in result if row.checked]
    if not chosen:
        ui.info("Nothing marked - press space on a mod to mark it.")
        return
    if not app.require_game():
        return
    for package in chosen:
        try:
            _install_package(app, package)
        except (thunderstore.SourceError, mods_mod.InstallError) as error:
            ui.fail("%s: %s" % (thunderstore.full_name(package), error))
    app.invalidate()


def _search_listing(title, results, installed):
    """Plain-text results, for pipes and for before /setup."""
    print()
    print(ui.header(title))
    print()
    rows = []
    for package in results[:25]:
        version = thunderstore.latest(package) or {}
        mark = ui.ok(ui.ON) if thunderstore.full_name(package).lower() in installed else " "
        rows.append([mark + " " + ui.white(package.get("name", "")),
                     ui.grey(version.get("version_number", "")),
                     ui.grey(_count(thunderstore.downloads(package)) + " ↓"),
                     ui.grey(version.get("description", ""))])
    for line in ui.table(rows):
        print(line)
    print()
    ui.info("%s. Install with /add <name>." % ui.plural(len(results), "result"))
    print()


def _count(number):
    if number >= 1000000:
        return "%.1fM" % (number / 1000000.0)
    if number >= 1000:
        return "%.1fk" % (number / 1000.0) if number < 10000 else "%dk" % (number // 1000)
    return str(number)


def cmd_add(app, args):
    if not app.require_game():
        return
    words = [a for a in args if not a.startswith("--")]

    if not words:
        return _add_from_downloads(app, preselect=False)
    if words[0].lower() == "all":
        return _add_from_downloads(app, preselect=True)

    query = " ".join(words)
    prefer_local = "--local" in args
    prefer_remote = "--thunderstore" in args or "--remote" in args

    # A path dragged into the terminal: install exactly that.
    typed = cfg.clean_typed_path(query)
    if not prefer_remote and typed.is_absolute() and typed.exists():
        _install_local(app, typed)
        app.invalidate()
        return

    candidates = []
    if not prefer_remote:
        candidates += [("local", path) for path in _local_candidates(app, query)]
    if not prefer_local:
        try:
            with ui.spinner("Searching Thunderstore..."):
                found = thunderstore.search(app.conf, query, limit=8)
            for package in found:
                candidates.append(("thunderstore", package))
        except thunderstore.SourceError as error:
            if not candidates:
                raise
            ui.note(str(error))

    if not candidates:
        ui.fail("Nothing matching " + ui.bold(query) + ".")
        ui.info("Looked in %s and on Thunderstore." % app.conf.downloads)
        return

    # An exact Thunderstore name match is what was meant - don't ask.
    exact = [value for kind, value in candidates if kind == "thunderstore"
             and mods_mod._norm(value.get("name", "")) == mods_mod._norm(query)]
    if len(exact) == 1 and not any(kind == "local" for kind, _ in candidates):
        _install_package(app, exact[0])
        app.invalidate()
        return

    def render(item):
        kind, value = item
        if kind == "local":
            size = _human_size(value)
            return (ui.white(value.name), "Downloads" + (" · " + size if size else ""))
        version = thunderstore.latest(value) or {}
        return (ui.white(thunderstore.full_name(value)),
                "Thunderstore · %s · %s" % (version.get("version_number", ""),
                                            ui.truncate(version.get("description", ""), 50)))

    chosen = ui.choose("Install which?", candidates[:12], render, always=True)
    if chosen is None:
        ui.info("Cancelled.")
        return

    kind, value = chosen
    if kind == "local":
        _install_local(app, value)
    else:
        _install_package(app, value)
    app.invalidate()


def _add_from_downloads(app, preselect):
    """Install several mods from the Downloads folder in one pass."""
    found = _installable_downloads(app)
    if not found:
        ui.fail("Nothing installable in %s." % app.conf.downloads)
        ui.info("Beastfly looks for .zip, .7z, .rar and .dll files, and mod folders.")
        return

    known = {m.id.split("/")[-1].lower() for m in app.mods()}
    rows = []
    for path, description in found:
        meta = description
        size = _human_size(path)
        if size:
            meta += "  " + size
        rows.append(picker.Row(path.name, meta,
                               checked=preselect or path.stem.lower() not in known,
                               payload=path))

    if preselect:
        # /add all is the no-interaction path: just confirm the whole list.
        chosen = [row.payload for row in rows]
        print()
        for path in chosen:
            print("  " + ui.grey(path.name))
        print()
        if not ui.confirm("Install %s into profile %s?"
                          % (ui.plural(len(chosen), "item"), app.profiles.active), True):
            return
    elif picker.available():
        header = (ui.bold(ui.white("Install from Downloads")) + ui.grey("  ·  ")
                  + ui.grey("into profile " + app.profiles.active))
        result = picker.checklist(header, rows)
        if result is None:
            ui.info("Nothing installed.")
            return
        chosen = [row.payload for row in result if row.checked]
    else:
        ui.info("Interactive mode needs a terminal; use /add all or /add <name>.")
        return

    if not chosen:
        ui.info("Nothing selected.")
        return

    installed_count = 0
    for path in chosen:
        try:
            _install_local(app, path)
            installed_count += 1
        except (mods_mod.InstallError, OSError) as error:
            ui.fail("%s: %s" % (path.name, error))
    app.invalidate()
    print()
    ui.good("Installed %s into profile %s."
            % (ui.plural(installed_count, "mod"), app.profiles.active))


def _local_candidates(app, query):
    """Installable things in the Downloads folder matching the query."""
    downloads = app.conf.downloads
    if not downloads.is_dir():
        return []
    lowered = query.lower()
    hits = []
    try:
        entries = list(downloads.iterdir())
    except OSError:
        return []
    for entry in entries:
        if mods_mod._norm(lowered) not in mods_mod._norm(entry.name):
            continue
        if mods_mod.describe_archive(entry) is None:
            continue
        hits.append(entry)
    # Newest first: the thing you just downloaded is usually the thing you want.
    hits.sort(key=lambda p: -p.stat().st_mtime)
    return hits[:9]


def _watching(app):
    """True when a finished download will be noticed: an open, watched prompt."""
    return app.in_repl and bool(app.conf["watch_downloads"])


def _take_in(app, arrivals):
    """Deal with mods that have just turned up in the Downloads folder.

    From Nexus and built for this game: installed on the spot, which is what
    downloading it was for. Anything else is asked about, because a mod is
    code and a website can drop a file in Downloads without being invited.
    """
    asking = []
    count = 0
    for arrival in arrivals:
        if arrival.description is None:
            _explain_no_dll(arrival)
        elif arrival.trusted and app.conf["trust_nexus"] and not _older_than_installed(
                app, arrival):
            count += _take_in_one(app, arrival)
        else:
            asking.append(arrival)

    if len(asking) > 3:
        ui.note("%d new downloads look like mods - %s to pick from them." % (
            len(asking), ui.accent("/add")))
    else:
        for arrival in asking:
            likely = arrival.verdict == arrivals_mod.YES and (
                arrival.nexus or bool(arrival.parsed))
            size = _human_size(arrival.path)
            print("  " + ui.accent("+") + " "
                  + ui.bold(ui.white(arrival.path.name))
                  + ui.grey("  " + arrival.description + (" · " + size if size else "")))
            newer = _older_than_installed(app, arrival)
            if newer:
                ui.info("You have %s %s, which is newer." % (newer.name, newer.version))
            elif arrival.verdict != arrivals_mod.YES:
                ui.info("Can't tell whether it's a Silksong mod.")
            elif not arrival.nexus:
                ui.info("Couldn't confirm it came from Nexus, so only say yes if you "
                        "trust it.")
            keys.discard()
            if ui.confirm("Install it?", likely and not newer):
                count += _take_in_one(app, arrival)
            else:
                ui.info("Left alone. /add installs it if you change your mind.")
    if count:
        _note_if_running(app)
    print()


def _take_in_one(app, arrival):
    """Install one arrival. A failure is reported here so the rest still go."""
    if arrival.nexus:
        print("  " + ui.grey("New from Nexus: " + arrival.path.name))
    try:
        twin = _nexus_twin(app, arrival)
        _install_local(app, arrival.path, mod_id=twin.id if twin else None)
        return 1
    except (mods_mod.InstallError, mods_mod.UnsafePath, OSError) as error:
        ui.progress_done()
        ui.fail("%s: %s" % (arrival.path.name, error))
        return 0
    finally:
        app.invalidate()


def _explain_no_dll(arrival):
    name = arrival.path.name
    if archives.handles(arrival.path) and archives.names(arrival.path) is None:
        ui.note("%s is here, but nothing on this computer can open it." % name)
        ui.info("Install 7-Zip, or unpack it and /add the folder.")
    else:
        ui.note("%s from Nexus has no mod DLL in it, so it's still in Downloads." % name)
        ui.info("It may be a skin or texture pack - its Nexus page says where it goes.")


def _nexus_twin(app, arrival):
    """The installed mod this is another version of, if there is exactly one.

    A Nexus page can offer several files, and authors rename them between
    versions, so the page's id and a shared DLL have to agree.
    """
    if not arrival.parsed:
        return None
    number = str(arrival.parsed["mod_id"])
    candidates = [m for m in app.mods() if m.source == "nexus" and m.source_id == number]
    if not candidates:
        return None
    inside = {a.name.lower() for a in arrivals_mod.assemblies_in(arrival.path)}
    twins = [m for m in candidates
             if inside & {Path(name).stem.lower() for name in mods_mod.assembly_names(m)}]
    return twins[0] if len(twins) == 1 else None


def _older_than_installed(app, arrival):
    """The installed copy, when it is newer than what was just downloaded."""
    twin = _nexus_twin(app, arrival)
    if twin and twin.version and thunderstore.is_newer(twin.version, arrival.parsed["version"]):
        return twin
    return None


def _install_local(app, path, mod_id=None):
    label = ui.truncate(path.name, 24)
    watcher = app.watcher()
    if watcher:
        watcher.note(path)                           # no need to bring it up again
    mod = mods_mod.install_archive(
        path, app.conf, mod_id,
        on_progress=lambda done, total: ui.progress(label, done, total))
    ui.progress_done()
    _post_install(app, mod, resolve_deps=True)


def _download_and_install(app, package, version_data=None):
    """Fetch one package and unpack it, replacing any older copy cleanly."""
    name = thunderstore.full_name(package)
    version_data = version_data or thunderstore.latest(package)
    if version_data is None:
        raise thunderstore.SourceError("%s has no published versions." % name)
    number = version_data.get("version_number", "")
    with tempfile.TemporaryDirectory(prefix="beastfly-") as scratch:
        archive = Path(scratch) / ("%s-%s.zip" % (name, number))
        label = ui.truncate(package.get("name", name), 24)
        try:
            thunderstore.download(package, archive, version_data,
                                  on_progress=lambda d, t: ui.progress(label, d, t))
        finally:
            ui.progress_done()
        return mods_mod.install_archive(
            archive, app.conf, mod_id=name, source="thunderstore",
            source_id="%s/%s" % (package.get("owner", ""), package.get("name", "")),
            version=number)


def _install_package(app, package, version=None, quiet=False, as_dependency=False):
    """Install a Thunderstore package and, unless `quiet`, its whole dependency tree."""
    if quiet:
        mod = _download_and_install(app, package, version)
        _settle(app, mod)
        return mod

    index = deps_mod.installed_index(app.mods(refresh=True))

    def satisfied(dependency):
        found, _, wanted = deps_mod.resolve(dependency, index)
        return found is not None and thunderstore.satisfies(found.version, wanted)

    if app.conf["auto_install_deps"]:
        order, unavailable = thunderstore.closure(app.conf, package, skip=satisfied)
    else:
        order, unavailable = [package], []
    needed = order[:-1]
    if needed:
        ui.info("%s also needs %s: %s" % (
            package.get("name"), ui.plural(len(needed), "dependency", "dependencies"),
            ", ".join(p.get("name", "") for p in needed)))

    mod = None
    for current in order:
        is_target = current is package
        try:
            installed = _download_and_install(app, current, version if is_target else None)
        except (thunderstore.SourceError, mods_mod.InstallError) as error:
            if is_target:
                raise
            ui.fail("Dependency %s failed: %s" % (thunderstore.full_name(current), error))
            continue
        _settle(app, installed, dependency=as_dependency or not is_target)
        if is_target:
            mod = installed
        else:
            ui.good("%s %s" % (installed.name or installed.id, ui.grey(installed.version
                                                                     + "  dependency")))
    if mod is not None:
        verb = "Reinstalled" if mod.replaced else "Installed"
        ui.good("%s %s %s" % (verb, ui.bold(mod.name or mod.id), ui.grey(mod.version)))

    if not app.conf["auto_install_deps"]:
        _report_gaps_after_install(app, mod)
    elif unavailable:
        ui.note("%s not on Thunderstore - download by hand:"
                % ui.plural(len(unavailable), "dependency", "dependencies"))
        _report_missing(app, [_gap(d, app) for d in unavailable])
    return mod


def _settle(app, mod, dependency=False):
    """Put a freshly unpacked mod into the right enabled state and profiles.

    A reinstall keeps whatever state the old copy was in. A new mod follows
    the auto-enable setting and belongs to the active profile only - except a
    dependency, which stays on everywhere, because a shared library switched
    off in one profile would quietly break whatever needed it there.
    """
    app.invalidate()
    if mod.replaced:
        if not mod.was_enabled:
            mods_mod.set_enabled(mod, False, app.conf.bepinex)
        return
    enabled = True if dependency else app.conf["auto_enable_new"]
    if not enabled:
        mods_mod.set_enabled(mod, False, app.conf.bepinex)
    if not dependency:
        app.profiles.scope_to_active(mod.id, enabled)


def _gap(dependency, app):
    key, wanted = thunderstore.split_dependency(dependency)
    return {"dependency": dependency, "key": key, "wanted": wanted,
            "package": deps_mod.available(dependency, app.conf), "problem": "missing"}


def _report_gaps_after_install(app, mod):
    if mod is None:
        return
    gaps = deps_mod.missing(mod, app.mods(refresh=True), app.conf)
    if gaps:
        ui.note("%s missing (auto-install is off):"
                % ui.plural(len(gaps), "dependency", "dependencies"))
        _report_missing(app, [_gap(g, app) for g in gaps])


def _post_install(app, mod, resolve_deps=False):
    """After installing from a file: settle state, then chase its dependencies."""
    _settle(app, mod)
    verb = "Reinstalled" if mod.replaced else "Installed"
    ui.good("%s %s %s" % (verb, ui.bold(mod.name or mod.id), ui.grey(mod.version or "")))
    if not mod.enabled and not mod.was_enabled:
        ui.info("Left disabled (auto-enable is off).")
    if not resolve_deps:
        return

    declared = deps_mod.dependencies_of(mod, app.conf)
    index = deps_mod.installed_index(app.mods(refresh=True))
    pending = []
    for dependency in declared:
        if deps_mod.is_bepinex(dependency):
            if not app.conf.bepinex_installed:
                ui.note("This mod needs BepInEx. Run /setup to install it.")
            continue
        found, _, wanted = deps_mod.resolve(dependency, index)
        if found is None or not thunderstore.satisfies(found.version, wanted):
            pending.append(dependency)
    if not pending:
        return

    gaps = [_gap(d, app) for d in pending]
    if not app.conf["auto_install_deps"]:
        ui.note("%s missing (auto-install is off):"
                % ui.plural(len(gaps), "dependency", "dependencies"))
        _report_missing(app, gaps)
        return
    for gap in [g for g in gaps if g["package"]]:
        try:
            _install_package(app, gap["package"], as_dependency=True)
        except (thunderstore.SourceError, mods_mod.InstallError) as error:
            ui.fail("Dependency %s failed: %s" % (gap["key"], error))
    unavailable = [g for g in gaps if not g["package"]]
    if unavailable:
        ui.note("%s not on Thunderstore - download by hand:"
                % ui.plural(len(unavailable), "dependency", "dependencies"))
        _report_missing(app, unavailable)


def cmd_missing(app, args):
    if not app.require_game():
        return
    installed = app.mods(refresh=True)
    with ui.spinner("Checking dependencies..."):
        report = deps_mod.audit(installed, app.conf)

    print()
    print(ui.header("Dependencies"))
    print()
    if not report:
        ui.good("Every installed mod has what it needs.")
        print()
        return

    installable, to_enable, needs_bepinex = {}, {}, False
    for mod, gaps in report:
        status = ui.ok("on") if mod.enabled else ui.grey("off")
        print("  " + ui.white(mod.name or mod.id) + "  " + status)
        _report_missing(app, gaps)
        print()
        for gap in gaps:
            if gap["key"] == "BepInEx":
                needs_bepinex = True
            elif gap["problem"] == "disabled":
                to_enable[gap["installed"].id] = gap["installed"]
            elif gap["package"]:
                installable[thunderstore.full_name(gap["package"])] = gap["package"]

    ui.info("%s with unmet dependencies." % ui.plural(len(report), "mod"))
    if needs_bepinex:
        ui.note("BepInEx itself is missing - run /setup to install it.")

    if to_enable:
        print()
        if ui.confirm("Switch on %s that other mods need (%s)?" % (
                ui.plural(len(to_enable), "disabled dependency", "disabled dependencies"),
                ", ".join(m.name or m.id for m in to_enable.values())), True):
            for mod in to_enable.values():
                mods_mod.set_enabled(mod, True, app.conf.bepinex)
            app.invalidate()
            ui.good("Enabled %s." % ui.plural(len(to_enable), "mod"))

    if installable:
        print()
        if ui.confirm("Install %s from Thunderstore (%s)?" % (
                ui.plural(len(installable), "dependency", "dependencies"),
                ", ".join(p.get("name", "") for p in installable.values())), True):
            for package in installable.values():
                try:
                    _install_package(app, package, as_dependency=True)
                except (thunderstore.SourceError, mods_mod.InstallError) as error:
                    ui.fail("%s: %s" % (thunderstore.full_name(package), error))
            app.invalidate()
    elif not to_enable:
        ui.info("None of the gaps are on Thunderstore; use the links above.")
        print()
        return

    remaining = deps_mod.audit(app.mods(refresh=True), app.conf)
    print()
    if remaining:
        ui.note("%s still has gaps - see the links above."
                % ui.plural(len(remaining), "mod"))
    else:
        ui.good("All dependencies satisfied.")
    print()


def _apply_update(app, mod, package):
    """Install the newer version, then retire the old copy if it lived elsewhere.

    The download happens before anything on disk changes, and install_archive
    keeps the old copy until the new one has unpacked, so a failed update
    leaves the working version exactly where it was.
    """
    fresh = _download_and_install(app, package)
    if fresh.id != mod.id:
        # Installed by hand under a different folder name: remove that copy
        # now that the new one is safely in place, or BepInEx loads both.
        if not mod.enabled:
            mods_mod.set_enabled(fresh, False, app.conf.bepinex)
        mods_mod.remove(mod, app.conf.bepinex)
        app.profiles.rename_mod(mod.id, fresh.id)
    elif fresh.replaced and not fresh.was_enabled:
        mods_mod.set_enabled(fresh, False, app.conf.bepinex)
    app.invalidate()
    return fresh


def _report_nexus(app, mod, current, latest):
    print("  " + ui.warn(ui.UPDATE) + " " + ui.white(mod.name or mod.id)
          + ui.grey("  %s → " % (current or "?")) + ui.warn(latest) + ui.grey("  nexus"))
    ui.info("    " + ("Download it here and Beastfly installs it:" if _watching(app)
                      else "Nexus blocks API downloads. Grab it here, then /add it:"))
    ui.info("    " + nexus.page_url(app.conf, mod.source_id))


def _check_one(app, mod):
    """Returns (current, latest, package) or None if not checkable."""
    if mod.source == "thunderstore" and mod.source_id:
        package = thunderstore.by_full_name(app.conf, mod.source_id.replace("/", "-"))
        if package is None:
            return mod.version, "", None
        return mod.version, thunderstore.version_of(package), package
    if mod.source == "nexus" and mod.source_id:
        if not nexus.configured(app.conf):
            return None
        return mod.version, nexus.latest_version(app.conf, mod.source_id), None
    return None


def _restart():
    """Start the freshly installed Beastfly in place of this one, with the
    same arguments, so `beastfly update` carries on into the mod updates."""
    folder = str(selfupdate.install_dir())
    env = dict(os.environ)
    env["PYTHONPATH"] = folder + (os.pathsep + env["PYTHONPATH"]
                                  if env.get("PYTHONPATH") else "")
    command = [sys.executable, "-m", "beastfly"] + sys.argv[1:]
    sys.stdout.flush()
    if os.name == "nt":
        import subprocess
        raise SystemExit(subprocess.call(command, env=env))
    os.execve(sys.executable, command, env)


def _offer_self_update(app):
    """Update Beastfly itself if there's a newer release. True if it did."""
    with ui.spinner("Checking for a new version of Beastfly..."):
        version = selfupdate.newer(force=True)
    if not version:
        return False
    print()
    ui.note("Beastfly %s is out (you have %s)." % (ui.bold(version), ui.VERSION))
    other = selfupdate.managed_elsewhere()
    if other:
        how = "Homebrew" if selfupdate.is_homebrew() else "git"
        ui.info("This copy is managed by %s. Update it with: %s" % (how, ui.accent(other)))
        print()
        return False
    if not ui.confirm("Update Beastfly now?", True):
        print()
        return False
    try:
        with ui.spinner("Downloading Beastfly %s..." % version):
            selfupdate.update(version)
    except selfupdate.UpdateError as error:
        ui.fail(str(error))
        ui.info("Nothing was changed.")
        print()
        return False
    ui.good("Updated to Beastfly %s. Restarting..." % version)
    print()
    _restart()
    return True


def cmd_updates(app, args):
    if app.conf["check_updates"] and not os.environ.get("BEASTFLY_NO_SELF_UPDATE"):
        _offer_self_update(app)
    if not app.require_game():
        return
    installed = app.mods(refresh=True)
    sourced = [m for m in installed if m.source in ("thunderstore", "nexus") and m.source_id]
    # Nexus needs a key; without one those mods can be listed but not checked.
    blocked = [m for m in sourced if m.source == "nexus" and not nexus.configured(app.conf)]
    checkable = [m for m in sourced if m not in blocked]
    manual = [m for m in installed if m not in sourced]

    print()
    print(ui.header("Updates"))
    print()

    outdated, errors = [], []
    loader_update = None
    with ui.spinner("Checking %s..." % ui.plural(len(checkable), "mod")):
        try:
            thunderstore.fetch(app.conf, force="--refresh" in args or "-r" in args)
        except thunderstore.SourceError as error:
            errors.append((None, str(error)))
        for mod in checkable:
            try:
                result = _check_one(app, mod)
            except (nexus.NexusError, thunderstore.SourceError) as error:
                errors.append((mod, str(error)))
                continue
            if result is None:
                continue
            current, latest, package = result
            if thunderstore.is_newer(latest, current):
                outdated.append((mod, current, latest, package))
        loader_update = _bepinex_update(app)

    if not outdated and not loader_update:
        ui.good("Everything is up to date." if checkable
                else "No mods Beastfly can version-check right now.")
    rows = []
    for mod, current, latest, _ in outdated:
        rows.append([ui.warn(ui.UPDATE) + " " + ui.white(mod.name or mod.id),
                     ui.grey(current + " →"), ui.warn(latest), ui.grey(mod.source)])
    if loader_update:
        rows.append([ui.warn(ui.UPDATE) + " " + ui.white("BepInEx pack"),
                     ui.grey(loader_update[0] + " →"), ui.warn(loader_update[1]),
                     ui.grey("loader")])
    for line in ui.table(rows):
        print(line)
    for mod, message in errors:
        print("  " + ui.bad(ui.OFF) + " " + (ui.white(mod.name or mod.id) + "  " if mod else "")
              + ui.grey(message))

    print()
    _manual_hint(app, manual, blocked)
    if not outdated and not loader_update:
        print()
        return

    thunderstore_updates = [row for row in outdated if row[0].source == "thunderstore"
                            and row[3] is not None]
    nexus_updates = [row for row in outdated if row[0].source == "nexus"]

    if thunderstore_updates:
        auto = app.conf["auto_update"]
        if auto or ui.confirm("Update %s from Thunderstore?" % ui.plural(
                len(thunderstore_updates), "mod"), True):
            for mod, current, latest, package in thunderstore_updates:
                try:
                    fresh = _apply_update(app, mod, package)
                    ui.good("%s %s" % (fresh.name or fresh.id,
                                       ui.grey(current + " → ") + ui.ok(fresh.version or latest)))
                except (thunderstore.SourceError, mods_mod.InstallError,
                        mods_mod.UnsafePath, OSError) as error:
                    ui.fail("%s: %s - the old version is still installed."
                            % (mod.name or mod.id, error))
            app.invalidate()
    if loader_update:
        print()
        if ui.confirm("Update the BepInEx pack to %s? Your BepInEx settings are kept."
                      % loader_update[1], True):
            _install_bepinex(app, quiet=True)
    if nexus_updates:
        print()
    for mod, current, latest, _ in nexus_updates:
        _report_nexus(app, mod, current, latest)
    print()


def _bepinex_update(app):
    """(installed, newer) if Beastfly installed the pack and there's a newer one."""
    recorded = app.conf["bepinex_pack"]
    if not recorded or not app.conf.bepinex_installed:
        return None
    try:
        package = mods_mod.find_bepinex_package(app.conf)
    except thunderstore.SourceError:
        return None
    if package is None:
        return None
    name, _, version = recorded.partition(" ")
    latest = thunderstore.version_of(package)
    if name.lower() != thunderstore.full_name(package).lower():
        # A different pack is now the recommended one (the old one was
        # deprecated): that's an update too.
        return (recorded, "%s %s" % (thunderstore.full_name(package), latest))
    if thunderstore.is_newer(latest, version):
        return (version, latest)
    return None


def _manual_hint(app, manual, blocked=()):
    if blocked:
        ui.info("%s skipped - add a Nexus API key in /settings to check them."
                % ui.plural(len(blocked), "Nexus mod"))
        for mod in blocked:
            print("      " + ui.grey("%s  (nexus id %s)" % (mod.name or mod.id, mod.source_id)))
    if manual:
        ui.info("%s can't be version-checked (installed by hand, no source recorded)."
                % ui.plural(len(manual), "mod"))


# ================================================================ PROFILES

def cmd_profiles(app, args):
    """Switch, create, rename, delete and save profiles - one screen."""
    if not app.require_game():
        return

    if args:
        return _profile_words(app, args)
    if not picker.available():
        return _profile_listing(app)

    actions = {"n": "new", "r": "rename", "d": "delete", "s": "save"}
    footer = ("↑↓ move   enter switch   n new   r rename   s save here   "
              "d delete   q quit")

    while True:
        installed = app.mods(refresh=True)
        dirty = app.profiles.modified(installed)
        rows = []
        for name in app.profiles.names:
            disabled = app.profiles.disabled(name)
            on = sum(1 for m in installed if m.id not in disabled)
            meta = "%d of %d on" % (on, len(installed))
            if name == app.profiles.active and dirty:
                meta += "   unsaved changes"
            rows.append(picker.Row(name, meta,
                                   checked=name == app.profiles.active, payload=name))

        header = (ui.bold(ui.white("Profiles")) + ui.grey("  ·  ")
                  + ui.grey("active: " + app.profiles.active))
        result = picker.manage(header, rows, actions, footer)
        if result is None:
            return

        kind = result[0]
        row = result[-1]
        if kind == "select":
            if row.payload == app.profiles.active and not dirty:
                ui.info("Already on %s." % row.payload)
                return
            return _switch_to(app, row.payload)

        key = result[1]
        try:
            if key == "n":
                name = ui.ask("Name for the new profile (from the current mods)")
                if name:
                    created = app.profiles.create(name, app.mods())
                    ui.good("Created %s and switched to it." % created)
            elif key == "r":
                name = ui.ask("New name for %s" % row.payload, row.payload)
                if name and name != row.payload:
                    ui.good("Renamed to %s." % app.profiles.rename(row.payload, name))
            elif key == "s":
                if ui.confirm("Save the current mods into %s?" % ui.bold(row.payload), True):
                    app.profiles.store(row.payload, app.mods(refresh=True))
                    ui.good("Saved into %s." % row.payload)
            elif key == "d":
                if ui.confirm("Delete profile %s?" % ui.bold(row.payload), False):
                    app.profiles.delete(row.payload)
                    ui.good("Deleted %s. Active is %s."
                            % (row.payload, app.profiles.active))
        except ProfileError as error:
            ui.fail(str(error))


def _switch_to(app, name):
    installed = app.mods(refresh=True)
    if app.profiles.modified(installed):
        off, on = app.profiles.drift(installed)
        ui.note("Profile %s has unsaved changes (%d off, %d on)."
                % (app.profiles.active, len(off), len(on)))
        question = ("Revert %s to its saved state?" % ui.bold(name)
                    if name == app.profiles.active
                    else "Discard them and switch to %s?" % ui.bold(name))
        if not ui.confirm(question, False):
            ui.info("Staying on %s." % app.profiles.active)
            return
    resolved, changed = app.profiles.switch(name, app.mods(refresh=True),
                                            app.conf.bepinex)
    app.invalidate()
    if not changed:
        ui.good("Switched to %s (already matching)." % resolved)
        return
    ui.good("Switched to %s." % resolved)
    for mod, enabled in changed:
        print("    " + ui.state(enabled) + " " + ui.grey(mod.name or mod.id))


def _profile_words(app, args):
    """Typed forms, kept for one-shot use: /profiles [create|delete|save|rename] ..."""
    action = args[0].lower()
    rest = args[1:]

    if action == "create":
        if not rest:
            return usage("/profiles create <name>")
        created = app.profiles.create(" ".join(rest), app.mods())
        ui.good("Created %s and switched to it." % created)
        return
    if action == "delete":
        if not rest:
            return usage("/profiles delete <name>")
        name = " ".join(rest)
        resolved = app.profiles.resolve(name)
        if resolved is None:
            raise ProfileError("No profile called '%s'." % name)
        if ui.confirm("Delete profile %s?" % ui.bold(resolved), False):
            app.profiles.delete(resolved)
            ui.good("Deleted %s. Active is %s." % (resolved, app.profiles.active))
        return
    if action == "save":
        saved = app.profiles.store(" ".join(rest) or app.profiles.active,
                                   app.mods(refresh=True))
        ui.good("Saved current mods into %s." % saved)
        return
    if action == "rename":
        if len(rest) < 2:
            return usage("/profiles rename <old> <new>")
        ui.good("Renamed to %s." % app.profiles.rename(rest[0], " ".join(rest[1:])))
        return

    name = " ".join(args)
    if app.profiles.resolve(name) is None:
        raise ProfileError("No profile called '%s'." % name)
    return _switch_to(app, name)


def _profile_listing(app):
    """Text fallback when there's no terminal to draw a picker on."""
    installed = app.mods(refresh=True)
    dirty = app.profiles.modified(installed)
    print()
    print(ui.header("Profiles"))
    print()
    for name in app.profiles.names:
        active = name == app.profiles.active
        marker = ui.accent(ui.ACTIVE) if active else " "
        suffix = ui.warn("  (unsaved changes)") if active and dirty else ""
        print("%s %s%s" % (marker, ui.bold(ui.white(name)) if active
                           else ui.white(name), suffix))
        disabled = app.profiles.disabled(name)
        for mod in installed:
            enabled = mod.id not in disabled
            label = ui.truncate(mod.name or mod.id, 40)
            print("  " + ui.state(enabled) + " "
                  + (ui.white(label) if enabled else ui.grey(label)))
        print()
    print(ui.grey("%s = active profile   %s = enabled   %s = disabled"
                  % (ui.ACTIVE, ui.ON, ui.OFF)))
    print()


# ==================================================================== GAME

def cmd_launch(app, args):
    if not app.require_game():
        return
    if game_mod.is_running():
        ui.note("Silksong already looks like it's running.")
        if not ui.confirm("Launch anyway?", False):
            return

    installed = app.mods(refresh=True)
    enabled = [m for m in installed if m.enabled]

    if app.conf["confirm_launch"]:
        print()
        ui.info("Profile %s with %s:" % (ui.bold(app.profiles.active),
                                         ui.plural(len(enabled), "mod")))
        for mod in enabled:
            print("    " + ui.ok(ui.ON) + " " + ui.grey(mod.id))
        print()
        if not ui.confirm("Launch Silksong?", True):
            return

    broken = [(m, deps_mod.missing(m, installed, app.conf)) for m in enabled]
    broken = [(m, gaps) for m, gaps in broken if gaps]
    if broken:
        for mod, gaps in broken:
            ui.note("%s is missing %s" % (mod.name or mod.id, ", ".join(
                thunderstore.split_dependency(g)[0] for g in gaps)))
        ui.info("Run /missing to see download links or install them.")
        if not ui.confirm("Launch anyway?", True):
            return

    if app.conf["backup_saves_on_launch"]:
        try:
            path, count = saves_mod.create(app.conf, app.profiles.active)
            ui.info("Saves backed up (%s) → %s" % (ui.plural(count, "file"), path.name))
        except OSError as error:
            ui.note("Couldn't back up saves: %s" % error)

    _launch_preflight(app)
    how = game_mod.launch(app.conf)
    ui.good("Launching Silksong with %s  %s"
            % (ui.plural(len(enabled), "mod"), ui.grey("via " + how)))
    ui.info("Mods not showing up? /doctor checks everything, /logs shows the log.")


def _launch_preflight(app):
    """Cheap checks for the silent failures, said before the game hides them."""
    build = plat.build_of(app.conf.game)
    if build == plat.WINDOWS and plat.HOST != plat.WINDOWS:
        drive_c = plat.prefix_of(app.conf.game)
        if drive_c is not None and plat.winhttp_override(drive_c) != "native" \
                and app.conf.wrapper is not None:
            ui.note("This prefix may not load BepInEx's winhttp.dll - /doctor can fix it.")
    if build == plat.MACOS and plat.HOST == plat.MACOS:
        for name in ("run_bepinex.sh", "libdoorstop.dylib"):
            path = app.conf.game / name
            if plat.is_file(path) and plat.quarantined(path):
                plat.clear_quarantine([path])


def cmd_backup(app, args):
    """Snapshot save files, list snapshots, or restore one."""
    if not app.require_game():
        return
    action = args[0].lower() if args else "pick"

    if action in ("ls", "list"):
        return _backup_list(app)
    if action == "restore":
        return _backup_restore(app)
    if action == "all":
        return _make_backup(app, None, app.profiles.active)

    _note_extra_save_dirs(app)

    slots, other = saves_mod.slots(app.conf)
    if not slots:
        # Nothing recognisable - just take the lot.
        return _make_backup(app, None, app.profiles.active)
    if not picker.available():
        return _make_backup(app, None, app.profiles.active)

    rows = []
    for slot in slots:
        rows.append(picker.Row(
            slot["label"],
            "%s · %s · %s" % (_bytes(slot["size"]),
                              ui.plural(len(slot["files"]), "file"),
                              _ago(time.time() - slot["mtime"])),
            checked=True, payload=slot["files"]))
    if other:
        rows.append(picker.Row("Settings and mod data",
                               ui.plural(len(other), "file"),
                               checked=True, payload=other))

    header = (ui.bold(ui.white("Back up which saves?")) + ui.grey("  ·  ")
              + ui.grey("newest first"))
    result = picker.checklist(header, rows)
    if result is None:
        ui.info("Nothing backed up.")
        return
    selected = [f for row in result if row.checked for f in row.payload]
    if not selected:
        ui.info("Nothing selected.")
        return
    label = app.profiles.active
    if len([r for r in result if r.checked]) == 1:
        label = result[[r.checked for r in result].index(True)].label.replace(".dat", "")
    _make_backup(app, selected, label)


def _note_extra_save_dirs(app):
    """Say so when more than one save folder could be the right one.

    Someone with both a Steam copy and a GOG copy, or who has played the same
    game natively and under Wine, has two - and silently backing up the wrong
    one is worse than saying which was chosen.
    """
    folders = saves_mod.save_dirs(app.conf)
    if len(folders) < 2:
        return
    ui.note("Found %s for Silksong. Backing up the first:"
            % ui.plural(len(folders), "save folder"))
    for index, folder in enumerate(folders):
        mark = ui.ok(ui.ACTIVE) if index == 0 else " "
        print("    " + mark + " " + ui.grey(str(folder)))
    print()


def _make_backup(app, only, label):
    try:
        path, count = saves_mod.create(app.conf, label, only)
    except OSError as error:
        ui.fail(str(error))
        return
    ui.good("Backed up %s to %s." % (ui.plural(count, "save file"), path.name))


def _backup_list(app):
    existing = saves_mod.snapshots()
    print()
    print(ui.header("Save backups"))
    print()
    if not existing:
        ui.info("No backups yet. /backup makes one.")
    for path, when, size in existing:
        print("  " + ui.white(ui.pad(path.stem.replace("saves_", ""), 34))
              + ui.grey(ui.pad(_bytes(size), 10) + _ago(time.time() - when)))
    print()
    ui.info(str(saves_mod.backup_dir()))
    print()


def _backup_restore(app):
    existing = saves_mod.snapshots()
    if not existing:
        ui.fail("No backups to restore.")
        return

    print()
    ui.note(ui.bold("Restoring saves is experimental."))
    ui.info("It copies the backed-up bytes back over your save folder. That is")
    ui.info("all it does - it does not understand Silksong's own integrity")
    ui.info("checks, its .bak1 shadow files, or version-stamped copies. It may")
    ui.info("not give you the run you expect, and a game version change since")
    ui.info("the backup makes it less likely to work. Close the game first.")
    print()

    if picker.available():
        rows = [picker.Row(path.stem.replace("saves_", ""),
                           "%s · %s" % (_bytes(size), _ago(time.time() - when)),
                           payload=path)
                for path, when, size in existing]
        chosen = picker.choose(ui.bold(ui.white("Restore which backup?")), rows)
        if chosen is None:
            ui.info("Nothing restored.")
            return
        snapshot = chosen.payload
    else:
        snapshot = existing[0][0]
        ui.info("Newest backup: " + snapshot.name)

    only = None
    slots, other = saves_mod.contents(snapshot)
    if picker.available() and slots:
        rows = [picker.Row(slot["label"], ui.plural(len(slot["files"]), "file"),
                           checked=True, payload=slot["files"])
                for slot in slots]
        if other:
            rows.append(picker.Row("Settings and mod data",
                                   ui.plural(len(other), "file"),
                                   checked=True, payload=other))
        result = picker.checklist(
            ui.bold(ui.white("Restore which slots?"))
            + ui.grey("  ·  from " + snapshot.stem.replace("saves_", "")), rows)
        if result is None:
            ui.info("Nothing restored.")
            return
        only = [f for row in result if row.checked for f in row.payload]
        if not only:
            ui.info("Nothing selected.")
            return

    if game_mod.is_running():
        ui.note("Silksong is running. It will overwrite these on exit.")
        if not ui.confirm("Restore anyway?", False):
            return

    scope = "everything in it" if only is None else ui.plural(len(only), "file")
    if not ui.confirm("Overwrite your current saves with %s?" % scope, False):
        ui.info("Nothing restored.")
        return

    safety = saves_mod.restore(app.conf, snapshot, only)
    ui.good("Restored from %s." % snapshot.stem.replace("saves_", ""))
    ui.info("Your saves from a moment ago were kept as %s"
            % safety.stem.replace("saves_", ""))
    ui.info("If the result looks wrong, /backup restore that one to undo.")


def cmd_path(app, args):
    print()
    print(ui.header("Paths"))
    print()
    saves = saves_mod.find_save_dir(app.conf)
    rows = [
        ("Silksong", app.conf["game_path"]),
        ("BepInEx", str(app.conf.bepinex) if app.conf.bepinex else ""),
        ("Saves", str(saves) if saves else ""),
        ("Downloads", app.conf["downloads_path"]),
        ("Wrapper", app.conf["wrapper_path"]),
        ("State", str(cfg.STATE_DIR)),
    ]
    for label, value in rows:
        if not value:
            print("    " + ui.pad(ui.white(label), 13) + ui.grey("not set"))
            continue
        exists = Path(value).exists()
        mark = ui.ok(ui.ON) if exists else ui.bad(ui.OFF)
        print("  " + mark + " " + ui.pad(ui.white(label), 13) + ui.grey(value))
    print()
    print("    " + ui.pad(ui.white("Running on"), 13) + ui.grey(plat.HOST_LABEL))
    build = plat.build_of(app.conf.game)
    if build:
        name = {plat.WINDOWS: "Windows", plat.MACOS: "macOS",
                plat.LINUX: "Linux"}[build]
        note = "runs natively" if build == plat.HOST else "needs a compatibility layer"
        print("    " + ui.pad(ui.white("Build"), 13)
              + ui.grey("%s · %s" % (name, note)))
    if build == plat.MACOS and plat.HOST == plat.MACOS:
        plan = game_mod.mac_plan(app.conf)
        if plan["game"]:
            chip = "Apple Silicon" if plat.apple_silicon() else "Intel"
            how = ("runs under Rosetta for mods" if plan["arch"]
                   else plan["problem"].split("\n")[0] if plan["problem"] else "native")
            print("    " + ui.pad(ui.white("Mac"), 13) + ui.grey(
                "%s · game %s · %s" % (chip, "/".join(sorted(plan["game"])), how)))
    print("    " + ui.pad(ui.white("BepInEx"), 13)
          + (ui.ok("installed") + ui.grey("  " + app.conf["bepinex_pack"])
             if app.conf.bepinex_installed else ui.bad("not installed")))
    age = game_mod.log_age(app.conf)
    if age is not None:
        print("    " + ui.pad(ui.white("Last log"), 13) + ui.grey(_ago(age)))
    print()
    _steam_hint(app)
    ui.info("Change these with /settings.")
    print()


def _steam_hint(app):
    """Native builds started from Steam need the loader in their launch options.

    Steam runs the game executable directly, so doorstop never gets a chance to
    load. There is no way to set this from outside Steam - the string has to be
    pasted in - so the least Beastfly can do is print it ready to copy.
    """
    options = game_mod.steam_launch_options(app.conf)
    if not options:
        return
    ui.info("Playing from Steam? Library → Silksong → Properties → Launch Options:")
    print("      " + ui.white(options))
    ui.info("Without it Steam starts the game unmodded. /launch works either way.")
    print()


def cmd_logs(app, args):
    if not app.require_game():
        return
    lines = 40
    only_errors = "--errors" in args or "-e" in args or "errors" in args
    for arg in args:
        if arg.isdigit():
            lines = int(arg)

    path = None
    label = "BepInEx log"
    if "player" in args or "unity" in args:
        path = game_mod.player_log(app.conf)
        label = "Unity Player.log"
        if path is None:
            ui.fail("No Player.log found for this install yet.")
            return
    elif "summary" in args:
        return _log_summary(app)

    path, content = game_mod.read_log(app.conf, lines, only_errors, path=path)
    if path is None:
        ui.fail("No BepInEx log yet.")
        player = game_mod.player_log(app.conf)
        if player is not None:
            ui.info("The game has run (Unity wrote Player.log), so BepInEx isn't starting.")
            ui.info("/doctor works out why. /logs player shows Unity's own log.")
        else:
            ui.info("Launch the game once with /launch.")
        return
    print()
    print(ui.header(label + "  " + ui.grey("· " + _ago(game_mod.log_age(app.conf, path) or 0))))
    print()
    if not content:
        ui.info("Nothing to show." + (" (no errors logged)" if only_errors else ""))
    for line in content:
        colour = ui.grey
        if "Error" in line or "Exception" in line or "Fatal" in line:
            colour = ui.bad
        elif "Warning" in line:
            colour = ui.warn
        elif "Loading [" in line or "Loaded " in line or "Chainloader" in line:
            colour = ui.white
        print("  " + colour(ui.truncate(line.rstrip(), ui.width() - 4)))
    print()
    ui.info(str(path))
    if label.startswith("BepInEx"):
        ui.info("/logs summary · /logs --errors · /logs player")
    print()


def _log_summary(app):
    summary = game_mod.log_summary(app.conf)
    if summary is None:
        ui.fail("No BepInEx log yet.")
        return
    print()
    print(ui.header("Last run  " + ui.grey("· " + _ago(game_mod.log_age(app.conf) or 0))))
    print()
    if summary["bepinex"]:
        print(ui.field("BepInEx", summary["bepinex"], 12))
    print(ui.field("Chainloader", "started" if summary["started"] else "never started", 12))
    print()
    rows = [[ui.ok(ui.ON) + " " + ui.white(name), ui.grey(version)]
            for name, version in summary["loaded"]]
    rows += [[ui.bad(ui.OFF) + " " + ui.white(name), ui.bad(ui.truncate(why, 70))]
             for name, why in summary["failed"]]
    for line in ui.table(rows):
        print(line)
    print()
    ui.info("%d loaded, %d failed, %s logged." % (
        len(summary["loaded"]), len(summary["failed"]),
        ui.plural(summary["errors"], "error")))
    print()


def cmd_setup(app, args):
    print()
    print(ui.header("Setup"))
    print()

    # ---- game path
    if app.conf.configured and not ui.confirm(
            "Game already set to %s. Change it?" % ui.grey(app.conf["game_path"]), False):
        pass
    else:
        with ui.spinner("Looking for Silksong..."):
            installs = find_installs()
        chosen = None
        if installs:
            ui.good("Found %s." % ui.plural(len(installs), "install"))
            chosen = ui.choose("Use which install?", installs,
                               lambda i: (ui.white(str(i["game"])),
                                          cfg.describe_install(i)), always=True)
        else:
            ui.note("Couldn't find Silksong in the usual places.")
        while chosen is None:
            ui.info("Drag the game's folder, its .app or its .exe into this window,")
            ui.info("or type the path. Blank to cancel.")
            typed = ui.ask("Silksong location", app.conf["game_path"])
            if not typed:
                ui.fail("Setup cancelled - no game path.")
                return
            candidate = cfg.clean_typed_path(typed)
            chosen = cfg.locate_game(candidate)
            if chosen is None:
                ui.fail("No Silksong in %s." % candidate)
                ui.info("Looking for %s, %s, or the Linux binary." % (
                    plat.MACOS_APP, plat.WINDOWS_EXE))

        app.conf["game_path"] = str(chosen["game"])
        app.conf["bepinex_path"] = ""
        app.conf["wrapper_path"] = str(chosen["wrapper"]) if chosen.get("wrapper") else ""
        ui.good("Game path: " + str(chosen["game"]))
        _describe_build(app, chosen)

    # ---- downloads path
    if not Path(app.conf["downloads_path"]).is_dir():
        typed = ui.ask("Downloads folder", app.conf["downloads_path"])
        if typed:
            app.conf["downloads_path"] = str(Path(typed).expanduser())

    # ---- BepInEx
    print()
    if app.conf.bepinex_installed:
        ui.good("BepInEx found at " + ui.grey(str(app.conf.bepinex)))
    else:
        # Setup is the place people come to fix this, so ask again even if the
        # offer was already declined earlier in the session.
        app.asked_bepinex = False
        if not ensure_bepinex(app):
            typed = ui.ask("Path to an existing BepInEx folder (blank to skip)")
            if typed:
                app.conf["bepinex_path"] = str(cfg.clean_typed_path(typed))
                app.invalidate()

    # ---- adopt existing mods
    print()
    installed = app.mods(refresh=True)
    if installed:
        ui.good("Found %s already in the BepInEx folder." % ui.plural(len(installed), "mod"))
        known = mods_mod.load_registry()
        adopted = [m for m in installed if m.id not in known]
        if adopted:
            for mod in adopted:
                mods_mod.remember(mod)
            ui.good("Adopted %s (kept exactly as they are)."
                    % ui.plural(len(adopted), "existing mod"))
        app.profiles.store(app.profiles.active, installed)
        ui.good("Saved the current state as profile %s." % app.profiles.active)

    # ---- nexus
    print()
    if not nexus.configured(app.conf):
        nexus_like = [m for m in installed if m.source == "nexus"]
        if nexus_like:
            ui.info("%s look like Nexus downloads."
                    % ui.plural(len(nexus_like), "installed mod"))
        if ui.confirm("Add a Nexus Mods API key now? (optional, enables update checks)", False):
            _set_nexus_key(app)

    # ---- health
    if app.conf.bepinex_installed:
        problems = [c for c in doctor_mod.run(app.conf, app.mods(refresh=True))
                    if c.status == doctor_mod.FAIL]
        if problems:
            print()
            ui.note("%s to sort out before mods will load:"
                    % ui.plural(len(problems), "thing"))
            for check in problems:
                print("      " + ui.bad(ui.OFF) + " " + check.title)
            ui.info("Run /doctor to see the details and fix them.")

    print()
    ui.good("Setup done.")
    ui.info("/search finds mods · /toggle turns them on and off · /launch plays.")
    print()


def _describe_build(app, chosen):
    """Say which build this is and how it will be started, while setup runs."""
    build = chosen.get("build") or plat.build_of(chosen["game"])
    if build is None:
        return
    name = {plat.WINDOWS: "Windows", plat.MACOS: "macOS", plat.LINUX: "Linux"}[build]
    if chosen.get("wrapper"):
        ui.good("%s build, launched through %s." % (name, chosen["wrapper"].name))
    elif build == plat.HOST:
        ui.good("%s build - runs natively here." % name)
    elif build == plat.WINDOWS and plat.wine_command():
        ui.good("Windows build - Beastfly will run it with Wine.")
    elif build == plat.WINDOWS:
        ui.note("Windows build on %s. Mods install fine; start the game from "
                "Steam, Lutris or your wrapper." % plat.HOST_LABEL)
    else:
        ui.note("%s build on %s - mods install fine, but you'll need a %s "
                "machine to play." % (name, plat.HOST_LABEL, name))

    if build == plat.MACOS and plat.HOST == plat.MACOS and plat.apple_silicon():
        ui.info("Apple Silicon: /launch runs it under Rosetta so the loader can attach.")

    if cfg.is_shared_folder(chosen["game"]):
        # A bare .app dropped in /Applications means BepInEx would unpack
        # alongside every other program on the machine.
        ui.note("That folder holds more than the game, so BepInEx would be")
        ui.note("unpacked among your other apps. Move Silksong into a folder")
        ui.note("of its own first, then run /setup again.")


def relocate(app):
    """The configured game folder is gone: find where Silksong went.

    Wrappers get moved between Downloads, Documents and Applications all the
    time, and the old answer was a "No game configured" that made people
    start over. Mods live inside the game folder, so they move with it.
    """
    if getattr(app, "relocated", False):
        return False
    app.relocated = True
    old = app.conf["game_path"]
    ui.note("Silksong isn't at its old location any more:")
    ui.info("  " + old)
    with ui.spinner("Looking for where it went..."):
        installs = find_installs()
    if not installs:
        ui.info("Couldn't find it anywhere else. /setup to point Beastfly at it.")
        return False
    if len(installs) == 1:
        found = installs[0]
        ui.good("Found it at " + ui.white(str(found["game"])))
        if not ui.confirm("Use this one?", True):
            return False
        chosen = found
    else:
        chosen = ui.choose("Found %d installs - use which?" % len(installs), installs,
                           lambda i: (ui.white(str(i["game"])), cfg.describe_install(i)),
                           always=True)
        if chosen is None:
            return False
    app.conf["game_path"] = str(chosen["game"])
    app.conf["wrapper_path"] = str(chosen["wrapper"]) if chosen.get("wrapper") else ""
    app.conf["bepinex_path"] = ""
    app.invalidate()
    ui.good("Updated. Your mods came along with the game folder.")
    return True


def ensure_bepinex(app):
    """Make sure a mod loader is in place, offering to fetch one if not.

    BepInEx is what actually runs mods: without it the game boots vanilla and
    every installed plugin just sits in the folder doing nothing. That makes it
    worth asking about wherever the user lands, not only inside /setup.

    Returns True if BepInEx is present by the time it returns.
    """
    if app.conf.bepinex_installed:
        return True
    if app.conf.game is None:
        return False

    if app.asked_bepinex:
        # Already offered once this session and turned down - a single quiet
        # reminder beats re-asking on every command.
        ui.note("BepInEx still isn't installed, so mods won't load. /setup to fix.")
        return False

    ui.note("BepInEx is missing - it's the loader that runs your mods.")

    # It may just be somewhere unexpected: nested under Content/, kept by
    # another manager, or elsewhere in the Wine prefix.
    with ui.spinner("Looking for an existing BepInEx..."):
        candidates = find_bepinex(app.conf.game)
    if candidates:
        ui.good("Found one already on disk.")
        chosen = ui.choose("Use which BepInEx?", candidates,
                           lambda row: (ui.white(str(row[0])), row[1]), always=True)
        if chosen is not None:
            app.conf["bepinex_path"] = str(chosen[0])
            app.invalidate()
            ui.good("BepInEx path: " + str(chosen[0]))
            return True
        # They passed on the trees we found. Installing a second copy over the
        # top of one they might still be using would be the wrong guess, so
        # stop here rather than offering it.
        app.asked_bepinex = True
        ui.info("Skipped. Run /setup to point Beastfly at it later.")
        return False

    if not sys.stdin.isatty():
        # Piped or scripted: never download something this big unprompted.
        app.asked_bepinex = True
        ui.info("Run /setup to install it.")
        return False

    app.asked_bepinex = True
    print()
    ui.info("Beastfly can download and install it for you now.")
    if not ui.confirm("Install BepInEx? Mods won't run without it.", True):
        ui.info("No problem - run /setup whenever you want it.")
        return False
    return _install_bepinex(app)


def _install_bepinex(app, quiet=False):
    """Download the recommended BepInEx pack and unpack it beside the game."""
    # A stale custom path would scatter the plugin folders somewhere the loader
    # never looks, so a fresh install always targets <game>/BepInEx.
    app.conf["bepinex_path"] = ""
    try:
        with ui.spinner("Finding the current BepInEx pack..."):
            package = mods_mod.find_bepinex_package(app.conf)
        if package is None:
            ui.fail("Couldn't find a BepInEx pack on Thunderstore. Install it manually.")
            return False
        name = thunderstore.full_name(package)
        version = thunderstore.latest(package)
        with tempfile.TemporaryDirectory(prefix="beastfly-bep-") as scratch:
            archive = Path(scratch) / "bepinex.zip"
            try:
                thunderstore.download(package, archive, version,
                                      on_progress=lambda d, t: ui.progress("BepInEx", d, t))
            finally:
                ui.progress_done()
            written = mods_mod.install_bepinex(archive, app.conf)
    except (thunderstore.SourceError, mods_mod.InstallError) as error:
        ui.fail(str(error))
        ui.info("Nothing was changed. Try again, or install BepInEx by hand.")
        return False

    app.invalidate()
    number = version.get("version_number", "")
    app.conf["bepinex_pack"] = "%s %s" % (name, number)
    if not app.conf.bepinex_installed:
        # The pack unpacked but not into the layout we expect - better to say
        # so than to report success and have mods silently not load.
        ui.note("Unpacked, but no core/BepInEx.dll turned up. Check /path.")
        return False
    ui.good("Installed %s %s %s" % (ui.bold("BepInEx"), ui.grey(name + " " + number),
                                    ui.grey("(%s)" % ui.plural(written, "file"))))
    if quiet:
        return True
    _loader_hook_hint(app)
    ui.info("Next: /search to find mods, then /launch.")
    return True


def _loader_hook_hint(app):
    """Explain - and where possible fix - how the loader reaches the game here.

    Windows needs nothing: the game loads winhttp.dll on its own. Under Wine
    that DLL has to be marked native; on macOS and Linux a launcher script has
    to start the game, and on Apple Silicon it has to run under Rosetta. Each
    of those is a step people miss before reporting that mods do nothing.
    """
    build = plat.build_of(app.conf.game)
    if build == plat.WINDOWS and plat.HOST != plat.WINDOWS:
        drive_c = plat.prefix_of(app.conf.game)
        if drive_c is not None and plat.is_file(drive_c.parent / "user.reg") \
                and plat.winhttp_override(drive_c) != "native":
            if not plat.game_is_running() and ui.confirm(
                    "Tell Wine to load BepInEx's winhttp.dll in this prefix? "
                    "(needed for mods)", True):
                plat.set_winhttp_override(drive_c)
                ui.good("Set winhttp to native,builtin in the prefix.")
                return
        if game_mod.from_steam(app.conf.game):
            _steam_hint(app)
            return
        ui.info("Under Wine, set " + ui.white("winhttp") + " to 'native, builtin' in winecfg")
        ui.info("→ Libraries, or the loader never runs. /launch does this for you.")
        return
    if build in (plat.MACOS, plat.LINUX):
        fixed = mods_mod.make_loader_runnable(app.conf)
        if fixed:
            ui.good("run_bepinex.sh is ready - /launch uses it to load mods.")
        else:
            ui.note("No run_bepinex.sh in the game folder; this pack may be "
                    "Windows-only.")
        if build == plat.MACOS and plat.HOST == plat.MACOS:
            plan = game_mod.mac_plan(app.conf)
            if plan["problem"]:
                ui.note(plan["problem"])
            elif plan["arch"]:
                ui.info("Apple Silicon: /launch starts the game under Rosetta, which the")
                ui.info("loader needs. Launching from Steam needs the options below.")
        _steam_hint(app)


# ================================================================ SETTINGS

TOGGLES = [
    ("INSTALLATION", [
        ("auto_install_deps", "Auto-install dependencies"),
        ("auto_enable_new", "Auto-enable new mods"),
        ("confirm_remove", "Confirm before removing"),
        ("watch_downloads", "Pick up new downloads"),
        ("trust_nexus", "Install Nexus downloads unasked"),
    ]),
    ("UPDATES", [
        ("check_updates", "Check for updates"),
        ("auto_update", "Auto-update mods"),
    ]),
    ("PROFILES", [
        ("remember_profile", "Remember active profile"),
    ]),
    ("GAME", [
        ("launch_via_wrapper", "Launch through Wine wrapper"),
        ("launch_via_steam", "Launch through Steam"),
        ("confirm_launch", "Confirm before launching"),
        ("backup_saves_on_launch", "Back up saves before launching"),
    ]),
    ("DISPLAY", [
        ("show_deps", "Show dependency information"),
        ("show_update_notifications", "Show update notifications"),
    ]),
]

PATH_ITEMS = [
    ("game_path", "Silksong path"),
    ("bepinex_path", "BepInEx path"),
    ("downloads_path", "Downloads path"),
]

INTEGRATION_ITEMS = [
    ("thunderstore_community", "Thunderstore community"),
    ("nexus_api_key", "Nexus Mods API key"),
]


def _settings_items(app):
    """Flatten the menu into an ordered list of (kind, key, label)."""
    items = []
    for _, entries in TOGGLES:
        for key, label in entries:
            items.append(("toggle", key, label))
    for key, label in PATH_ITEMS:
        items.append(("path", key, label))
    for key, label in INTEGRATION_ITEMS:
        items.append(("text", key, label))
    items.append(("reset", "", "Reset settings"))
    items.append(("back", "", "Back"))
    return items


SETTING_HELP = {
    "auto_install_deps": "Fetch a mod's dependencies from Thunderstore when installing it.",
    "auto_enable_new": "Switch newly installed mods on straight away.",
    "confirm_remove": "Ask before deleting a mod's files.",
    "watch_downloads": "Notice mods that land in your Downloads folder and install them.",
    "trust_nexus": "Skip the question for files your browser got from Nexus. Others always ask.",
    "check_updates": "Look for updates in the cached index at startup.",
    "auto_update": "Install Thunderstore updates from /updates without asking.",
    "remember_profile": "Save /toggle changes into the active profile automatically.",
    "launch_via_wrapper": "Open the Porting Kit / Wine wrapper app instead of running the game.",
    "launch_via_steam": "Hand the game to Steam on /launch (Steam won't load mods by itself).",
    "confirm_launch": "List the enabled mods and ask before /launch.",
    "backup_saves_on_launch": "Zip your saves into ~/.beastfly/backups before every launch.",
    "show_deps": "Show the dependency tree in /info.",
    "show_update_notifications": "Mention available updates at startup.",
    "game_path": "The folder holding the game's .exe, .app or binary.",
    "bepinex_path": "Only needed if BepInEx isn't next to the game.",
    "downloads_path": "Where /add looks for downloaded mods.",
    "thunderstore_community": "The Thunderstore community to install from.",
    "nexus_api_key": "Personal API key, for Nexus update checks.",
}


def cmd_settings(app, args):
    # Non-interactive form: /settings auto_update on
    if args:
        return _settings_direct(app, args)
    if not picker.available():
        return _settings_numbered(app)

    position = None
    while True:
        rows = []
        for title, entries in TOGGLES:
            rows.append(picker.Row.section(title))
            for key, label in entries:
                rows.append(picker.Row(label, ui.ok("on") if app.conf[key] else ui.grey("off"),
                                       checked=bool(app.conf[key]), payload=("toggle", key),
                                       detail=SETTING_HELP.get(key, "")))
        rows.append(picker.Row.section("PATHS"))
        for key, label in PATH_ITEMS:
            shown = app.conf[key] or (str(app.conf.bepinex) if key == "bepinex_path"
                                      and app.conf.bepinex else "")
            rows.append(picker.Row(label, shown or ui.bad("not set"), payload=("path", key),
                                   detail=SETTING_HELP.get(key, "")))
        rows.append(picker.Row.section("INTEGRATIONS"))
        for key, label in INTEGRATION_ITEMS:
            if key == "nexus_api_key":
                shown = (ui.ok("set") + ui.grey(" · " + nexus.key_source(app.conf))
                         if nexus.configured(app.conf) else ui.grey("not set"))
            else:
                shown = app.conf[key] or ui.grey("not set")
            rows.append(picker.Row(label, shown, payload=("text", key),
                                   detail=SETTING_HELP.get(key, "")))
        rows.append(picker.Row.section("OTHER"))
        rows.append(picker.Row("Reset settings", ui.grey("paths and keys are kept"),
                               payload=("reset", "")))

        header = ui.bold(ui.white("Settings")) + ui.grey("  ·  " + str(cfg.CONFIG_FILE))
        result = picker.manage(header, rows, {}, footer=(
            "↑↓ move   enter/space change   / filter   q done"), start=position,
            boxes=False)
        if result is None:
            return
        row = result[-1]
        position = picker.index_of(rows, row)
        kind, key = row.payload
        if kind == "toggle":
            app.conf.toggle(key)
        elif kind == "path":
            _edit_path(app, key, row.label)
        elif kind == "text":
            if key == "nexus_api_key":
                _set_nexus_key(app)
            else:
                typed = ui.ask("New value for " + row.label, app.conf[key])
                if typed:
                    app.conf[key] = typed
                    thunderstore._memory = None
                    ui.good("%s set to %s." % (row.label, typed))
        elif kind == "reset":
            if ui.confirm("Reset all settings to defaults? (paths and keys are kept)", False):
                app.conf.reset()
                ui.good("Settings reset.")


def _settings_numbered(app):
    """The settings menu for terminals without raw key input."""
    items = _settings_items(app)
    while True:
        print()
        print(ui.header("Settings"))
        number = 0
        for title, entries in TOGGLES:
            print()
            print(ui.section("  " + title))
            for key, label in entries:
                number += 1
                value = ui.ok("ON") if app.conf[key] else ui.grey("OFF")
                print("  %s %s %s" % (ui.accent("[%2d]" % number),
                                      ui.white(label.ljust(30)), value))
        print()
        print(ui.section("  PATHS"))
        for key, label in PATH_ITEMS:
            number += 1
            shown = app.conf[key] or (str(app.conf.bepinex) if key == "bepinex_path"
                                      and app.conf.bepinex else "")
            display = ui.grey(ui.truncate(shown, ui.width() - 40)) if shown else ui.bad("not set")
            print("  %s %s %s" % (ui.accent("[%2d]" % number),
                                  ui.white(label.ljust(30)), display))
        print()
        print(ui.section("  INTEGRATIONS"))
        for key, label in INTEGRATION_ITEMS:
            number += 1
            raw = app.conf[key]
            if key == "nexus_api_key":
                display = (ui.ok("set") + ui.grey("  from " + nexus.key_source(app.conf))
                           if nexus.configured(app.conf) else ui.grey("not set"))
            else:
                display = ui.grey(raw or "not set")
            print("  %s %s %s" % (ui.accent("[%2d]" % number),
                                  ui.white(label.ljust(30)), display))
        print()
        print(ui.section("  OTHER"))
        for label in ("Reset settings", "Back"):
            number += 1
            print("  %s %s" % (ui.accent("[%2d]" % number), ui.white(label)))
        print()

        try:
            raw = input("  Enter a number to change:\n  > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        if not raw or raw.lower() in ("q", "back", "exit"):
            return
        if not raw.isdigit() or not (1 <= int(raw) <= len(items)):
            ui.fail("Pick a number from 1 to %d." % len(items))
            continue

        kind, key, label = items[int(raw) - 1]
        if kind == "back":
            return
        if kind == "toggle":
            state = app.conf.toggle(key)
            ui.good("%s is now %s." % (label, "ON" if state else "OFF"))
        elif kind == "path":
            _edit_path(app, key, label)
        elif kind == "text":
            if key == "nexus_api_key":
                _set_nexus_key(app)
            else:
                typed = ui.ask("New value for " + label, app.conf[key])
                if typed:
                    app.conf[key] = typed
                    thunderstore._memory = None
                    ui.good("%s set to %s." % (label, typed))
        elif kind == "reset":
            if ui.confirm("Reset all settings to defaults? (paths and keys are kept)", False):
                app.conf.reset()
                ui.good("Settings reset.")


def _settings_direct(app, args):
    """/settings <key> [on|off|value] for scripting and muscle memory."""
    key = args[0].lower()
    known = {k for _, entries in TOGGLES for k, _ in entries}
    known |= {k for k, _ in PATH_ITEMS} | {k for k, _ in INTEGRATION_ITEMS}
    if key not in known:
        ui.fail("Unknown setting " + ui.bold(key) + ".")
        ui.info("Known: " + ", ".join(sorted(known)))
        return
    if len(args) == 1:
        ui.info("%s = %s" % (key, app.conf[key]))
        return
    value = " ".join(args[1:])
    if value.lower() in ("on", "true", "yes", "1"):
        app.conf[key] = True
    elif value.lower() in ("off", "false", "no", "0"):
        app.conf[key] = False
    else:
        app.conf[key] = value
    ui.good("%s = %s" % (key, app.conf[key]))


def _edit_path(app, key, label):
    typed = ui.ask("New " + label + " (blank to keep, '-' to clear)", app.conf[key])
    if typed is None:
        return
    if typed == "-":
        app.conf[key] = ""
        ui.good("%s cleared." % label)
        return
    path = cfg.clean_typed_path(typed)
    if key == "game_path":
        located = cfg.locate_game(path)
        if located is not None:
            path = located["game"]
    if not path.exists():
        ui.note("That path doesn't exist yet.")
        if not ui.confirm("Save it anyway?", False):
            return
    app.conf[key] = str(path)
    if key == "game_path":
        wrapper = cfg.wrapper_for(path)
        app.conf["wrapper_path"] = str(wrapper) if wrapper else ""
        app.conf["bepinex_path"] = ""
        _describe_build(app, {"game": path, "wrapper": wrapper})
    app.invalidate()
    ui.good("%s set to %s." % (label, path))


def _set_nexus_key(app):
    print()
    ui.info("Nexus -> your avatar -> Site Preferences -> API Keys tab:")
    ui.info("  " + ui.white("https://www.nexusmods.com/users/myaccount?tab=api"))
    ui.info("Ignore the long list of per-application keys at the top. Scroll to")
    ui.info("the bottom, generate the single " + ui.white("Personal API Key") + ", and paste it here.")
    ui.info("Or skip this and export $%s instead." % nexus.ENV_KEY)
    print()
    typed = ui.ask("Nexus API key (blank to keep, '-' to clear)")
    if typed is None:
        return
    if typed == "-":
        app.conf["nexus_api_key"] = ""
        ui.good("Nexus key cleared.")
        return
    key = nexus.clean_key(typed)
    if not key:
        ui.fail("Couldn't find a key in that.")
        return
    if key != typed.strip():
        ui.info("Trimmed the surrounding shell syntax off the paste.")
    app.conf["nexus_api_key"] = key
    ui.info("Stored in %s - keep that file out of git." % cfg.CONFIG_FILE)
    try:
        user = nexus.validate(app.conf)
        ui.good("Nexus key accepted (%s%s)." % (
            user.get("name", "ok"), ", premium" if user.get("is_premium") else ""))
        if not user.get("is_premium"):
            ui.info("Free accounts can't download via API - Beastfly will only check versions.")
    except nexus.NexusError as error:
        ui.fail(str(error))


# ================================================================== DOCTOR

_MARKS = {doctor_mod.OK: lambda: ui.ok(ui.ON), doctor_mod.WARN: lambda: ui.warn("!"),
          doctor_mod.FAIL: lambda: ui.bad(ui.OFF), doctor_mod.INFO: lambda: ui.grey("i")}


def cmd_doctor(app, args):
    """Check every step between an installed game and loaded mods."""
    print()
    print(ui.header("Doctor"))
    print()
    installed = app.mods(refresh=True) if app.conf.configured else []
    with ui.spinner("Checking your setup..."):
        report = (deps_mod.audit(installed, app.conf, only_enabled=True)
                  if app.conf.bepinex_installed else None)
        checks = doctor_mod.run(app.conf, installed, report)

    fixable = []
    for check in checks:
        print("  " + _MARKS[check.status]() + " " + (
            ui.white(check.title) if check.status == doctor_mod.OK
            else ui.bold(ui.white(check.title))))
        for line in check.detail:
            print("      " + ui.grey(line))
        if check.fix is not None:
            fixable.append(check)

    print()
    failures = sum(1 for c in checks if c.status == doctor_mod.FAIL)
    warnings = sum(1 for c in checks if c.status == doctor_mod.WARN)
    if not failures and not warnings:
        ui.good("Everything checks out.")
        print()
        return
    ui.info("%s, %s." % (ui.plural(failures, "problem"), ui.plural(warnings, "warning")))
    for check in fixable:
        print()
        if ui.confirm("%s?" % check.fix_label, True):
            try:
                ui.good(check.fix())
            except OSError as error:
                ui.fail(str(error))
    if report:
        print()
        ui.info("/missing sorts out the dependencies.")
    print()


def cmd_open(app, args):
    """Open a Beastfly-relevant folder in Finder / Explorer / the file manager."""
    targets = {
        "game": app.conf.game,
        "mods": app.conf.plugins,
        "plugins": app.conf.plugins,
        "bepinex": app.conf.bepinex,
        "config": app.conf.bepinex / "config" if app.conf.bepinex else None,
        "saves": saves_mod.find_save_dir(app.conf),
        "backups": cfg.BACKUP_DIR,
        "downloads": app.conf.downloads,
        "beastfly": cfg.STATE_DIR,
    }
    which = (args[0].lower() if args else "mods")
    if which not in targets:
        return usage("/open [%s]" % "|".join(k for k in targets if k != "plugins"))
    folder = targets[which]
    if folder is None or not Path(folder).exists():
        ui.fail("No %s folder yet." % which)
        return
    command = plat.opener()
    if command is None:
        ui.info(str(folder))
        return
    try:
        plat.spawn(command + [str(folder)])
        ui.good("Opened " + ui.grey(str(folder)))
    except OSError:
        ui.info(str(folder))


# =================================================================== OTHER

def cmd_help(app, args):
    if args:
        name = args[0].lstrip("/").lower()
        entry = COMMANDS.get(name)
        if entry is None:
            ui.fail("No command " + ui.bold("/" + name) + ".")
            return
        print()
        print("  " + ui.accent("/" + name) + " " + ui.grey(entry[1]))
        print("  " + entry[2])
        if len(entry) > 4 and entry[4]:
            print()
            for line in entry[4]:
                print("  " + ui.grey(line))
        print()
        return

    print()
    print("  " + ui.bold(ui.accent("Beastfly")) + ui.grey(" — Silksong mod manager"))
    order = ["MODS", "PROFILES", "GAME", "OTHER"]
    for group in order:
        print()
        print(ui.section("  " + group))
        for name, entry in COMMANDS.items():
            if entry[3] != group or name in ALIASES or name in HIDDEN:
                continue
            invocation = "/" + name + (" " + entry[1] if entry[1] else "")
            print("  " + ui.pad(ui.accent(invocation), 28) + ui.grey(entry[2]))
            for sub_invocation, sub_text in SUBCOMMANDS.get(name, ()):
                print("  " + ui.pad(ui.accent(sub_invocation), 28) + ui.grey(sub_text))
    print()
    print(ui.section("  EXAMPLES"))
    for line in ["/search              browse Thunderstore and install",
                 "/search map          search, then space to mark, enter to install",
                 "/toggle              turn mods on and off",
                 "/add all             install everything in Downloads",
                 "/doctor              work out why mods aren't loading"]:
        print("  " + ui.grey(line))
    print()
    ui.info("In any list: / filters, space marks, enter confirms, q backs out.")
    print()


def cmd_clear(app, args):
    os.system("clear")
    print()
    print(ui.title())
    print()


def cmd_exit(app, args):
    if app.conf["remember_profile"]:
        app.profiles.save()
    app.running = False
    print(ui.grey("  Bye."))


def usage(text):
    ui.info("Usage: " + text)


def _wrap(text, width):
    words, lines, current = str(text).split(), [], ""
    for word in words:
        if len(current) + len(word) + 1 > width:
            lines.append(current)
            current = word
        else:
            current = (current + " " + word).strip()
    if current:
        lines.append(current)
    return lines[:6]


def _human_size(path):
    try:
        size = path.stat().st_size if path.is_file() else 0
    except OSError:
        return ""
    if not size:
        return ""
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024:
            return "%.0f %s" % (size, unit)
        size /= 1024.0
    return "%.1f TB" % size


# Extra lines rendered under a command in /help.
SUBCOMMANDS = {
    "profiles": (
        ("/profiles <name>", "Switch straight to a profile"),
    ),
}

# name -> (handler, args, description, group, [extra help lines])
COMMANDS = {
    "search":   (cmd_search, "", "Browse and install from Thunderstore", "MODS",
                 ["/search          the most downloaded mods",
                  "/search <words>  search by name, author or description",
                  "Space marks mods, enter installs them with their dependencies."]),
    "toggle":   (cmd_toggle, "", "Turn mods on and off", "MODS",
                 ["Arrow keys and space, or /toggle <mod> to flip one."]),
    "add":      (cmd_add, "", "Install from Downloads or by name", "MODS",
                 ["New mods in Downloads are picked up by themselves while",
                  "Beastfly is open, or the next time it opens.",
                  "/add            pick from Downloads in a list",
                  "/add all        install everything in Downloads",
                  "/add <name>     from Downloads or Thunderstore",
                  "/add <path>     a zip, dll or folder dragged into the terminal"]),
    "remove":   (cmd_remove, "<mod>", "Uninstall a mod", "MODS"),
    "info":     (cmd_info, "<mod>", "Mod details and dependency tree", "MODS"),
    "updates":  (cmd_updates, "", "Update your mods, and Beastfly itself", "MODS",
                 ["/updates --refresh   re-download the Thunderstore index first"]),
    "missing":  (cmd_missing, "", "Find and fix unmet dependencies", "MODS"),

    "profiles": (cmd_profiles, "", "Switch, create, rename, delete profiles",
                 "PROFILES",
                 ["Arrow keys; n new, r rename, s save, d delete.",
                  "/profiles <name> switches straight to one."]),

    "launch":   (cmd_launch, "", "Launch Silksong with mods", "GAME"),
    "doctor":   (cmd_doctor, "", "Find out why mods aren't loading", "GAME",
                 ["Checks the loader, Wine, Rosetta, signatures, the last",
                  "run's log and dependencies, and offers to fix what it can."]),
    "backup":   (cmd_backup, "", "Snapshot your save files", "GAME",
                 ["/backup           choose which slots to back up",
                  "/backup all       the whole save folder",
                  "/backup list      show what you have",
                  "/backup restore   put one back (experimental)"]),
    "logs":     (cmd_logs, "", "Show the BepInEx log", "GAME",
                 ["/logs 100        last 100 lines",
                  "/logs --errors   errors and warnings only",
                  "/logs summary    which plugins loaded last run",
                  "/logs player     Unity's own Player.log"]),
    "setup":    (cmd_setup, "", "Find the game, install BepInEx", "GAME"),

    "settings": (cmd_settings, "", "Everything toggleable", "OTHER"),
    "open":     (cmd_open, "", "Open the mods, saves or game folder", "OTHER",
                 ["/open [mods|game|saves|config|backups|downloads|beastfly]"]),
    "help":     (cmd_help, "", "Show this help", "OTHER"),
    "clear":    (cmd_clear, "", "Clear the terminal", "OTHER"),
    "exit":     (cmd_exit, "", "Exit Beastfly", "OTHER"),
}

# Real commands kept out of /help: scripts and muscle memory still want them,
# but the visible list stays short. /enable and /disable are deliberately not
# aliases of /toggle - they set an absolute state, which is what a script needs.
HIDDEN = {
    "ls":       (cmd_ls, "", "List installed mods as text", "MODS",
                 ["--enabled / --disabled to filter"]),
    "enable":   (cmd_enable, "<mod>", "Enable a mod by name", "MODS"),
    "disable":  (cmd_disable, "<mod>", "Disable a mod by name", "MODS"),
    "path":     (cmd_path, "", "Show configured paths", "GAME"),
}
COMMANDS.update(HIDDEN)

ALIASES = {
    "list": "ls", "quit": "exit", "q": "exit", "install": "add",
    "uninstall": "remove", "rm": "remove", "find": "search", "?": "help",
    "fix": "missing", "deps-check": "missing", "mods": "toggle", "m": "toggle",
    "t": "toggle", "switch": "profiles", "sw": "profiles",
    "profile": "profiles", "deps": "info", "update": "updates",
    "browse": "search", "s": "search", "check": "doctor", "paths": "path",
    "upgrade": "updates", "play": "launch", "run": "launch", "log": "logs",
    "config": "settings",
}
for alias, target in ALIASES.items():
    COMMANDS[alias] = COMMANDS[target]


def _label_for(installed):
    """Shortest string per mod that find() will resolve back to that same mod."""
    counts = {}
    for mod in installed:
        key = (mod.name or mod.id).lower()
        counts[key] = counts.get(key, 0) + 1
    labels = {}
    for mod in installed:
        name = mod.name or mod.id
        labels[mod.id] = name if counts[name.lower()] == 1 else mod.id
    return labels


def _installable_downloads(app):
    """Things in the Downloads folder that actually contain mod assemblies.

    A Downloads folder is full of unrelated archives, so a .zip extension is
    not enough - each candidate is opened and must hold a .dll or a
    manifest.json to be offered. Returns [(path, description)], newest first.
    """
    folder = app.conf.downloads
    if not folder.is_dir():
        return []
    try:
        entries = list(folder.iterdir())
    except OSError:
        return []

    # Never offer the game itself, or the wrapper it lives inside.
    excluded = set()
    for candidate in (app.conf.game, app.conf.wrapper, app.conf.bepinex):
        if candidate:
            excluded.add(candidate.resolve())
            excluded.update(parent.resolve() for parent in candidate.parents)

    items = []
    for path in entries:
        try:
            if path.resolve() in excluded:
                continue
        except OSError:
            continue
        description = mods_mod.describe_archive(path)
        if description is None:
            continue
        try:
            items.append((path, description, path.stat().st_mtime))
        except OSError:
            continue
    items.sort(key=lambda row: -row[2])
    return [(path, description) for path, description, _ in items[:60]]


def arg_provider(app):
    """Completion for a command's argument: mod names, profiles, downloads.

    Runs on every keystroke, so it never makes a network call - Thunderstore is
    consulted only if its listing is already cached.
    """
    downloads_cache = {"stamp": 0.0, "items": []}

    def mod_rows(command, partial):
        installed = app.mods()
        found = mods_mod.find(installed, partial) if partial.strip() else installed
        labels = _label_for(installed)
        rows = []
        for mod in found[:20]:
            meta = " ".join(x for x in (mod.version, mod.source) if x)
            rows.append(prompt_mod.Entry(
                "%s %s" % (ui.ON if mod.enabled else ui.OFF, labels[mod.id]),
                meta,
                insert="/%s %s" % (command, labels[mod.id])))
        return rows

    def profile_rows(command, partial):
        folded = partial.strip().lower()
        rows = []
        for name in app.profiles.names:
            if folded and folded not in name.lower():
                continue
            active = " (active)" if name == app.profiles.active else ""
            rows.append(prompt_mod.Entry(
                name, "profile" + active, insert="/%s %s" % (command, name)))
        return rows

    def download_rows(command, partial):
        now = time.time()
        if now - downloads_cache["stamp"] > 5:
            downloads_cache["items"] = _installable_downloads(app)
            downloads_cache["stamp"] = now
        folded = mods_mod._norm(partial)
        rows = []
        for path, description in downloads_cache["items"]:
            if folded and folded not in mods_mod._norm(path.name):
                continue
            rows.append(prompt_mod.Entry(
                ui.truncate(path.name, 30), "Downloads · " + description,
                insert="/%s %s" % (command, path.name)))
            if len(rows) >= 12:
                break
        if folded and len(folded) >= 2:
            for package in thunderstore.cached(app.conf):
                if len(rows) >= 20:
                    break
                if folded in mods_mod._norm(package.get("name", "")):
                    rows.append(prompt_mod.Entry(
                        package["name"],
                        "Thunderstore " + thunderstore.version_of(package),
                        insert="/%s %s" % (command, package["name"])))
        return rows

    def provide(command, partial):
        entry = COMMANDS.get(command.lower())
        if entry is None:
            return []
        canonical = ALIASES.get(command.lower(), command.lower())
        if canonical == "add":
            return download_rows(command, partial)
        if canonical == "open":
            return [prompt_mod.Entry(name, "folder", insert="/%s %s" % (command, name))
                    for name in ("mods", "game", "saves", "config", "backups",
                                 "downloads", "beastfly") if name.startswith(partial.strip())]
        if canonical == "logs":
            return [prompt_mod.Entry(name, text, insert="/%s %s" % (command, name))
                    for name, text in (("summary", "which plugins loaded"),
                                       ("--errors", "errors and warnings only"),
                                       ("player", "Unity's Player.log"), ("100", "last 100 lines"))
                    if name.startswith(partial.strip())]
        if canonical == "profiles":
            return profile_rows(command, partial)
        if canonical == "toggle" or "<mod>" in entry[1]:
            return mod_rows(command, partial)
        return []

    return provide


def menu_entries():
    """Rows for the slash menu: the visible commands, plus listed subcommands."""
    entries = []
    for name, entry in COMMANDS.items():
        if name in ALIASES or name in HIDDEN:
            continue
        entries.append(prompt_mod.Entry.command(name, entry[1], entry[2]))
    for subs in SUBCOMMANDS.values():
        for invocation, description in subs:
            words = invocation.lstrip("/").split()
            if len(words) < 2 or words[1].startswith("<"):
                continue
            entries.append(prompt_mod.Entry.command(
                " ".join(words[:2]), " ".join(words[2:]), description))
    entries.sort(key=lambda e: e.key)
    return entries


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    app = App()

    if argv and argv[0] in ("-h", "--help"):
        cmd_help(app, [])
        return 0
    if argv and argv[0] in ("-v", "--version", "about"):
        print()
        print("  " + ui.bold(ui.accent("beastfly")) + ui.grey(" " + ui.VERSION))
        print("  " + ui.grey("A CLI mod manager for Hollow Knight: Silksong."))
        print("  " + ui.grey("Windows, macOS and Linux; Steam, GOG, Xbox and"))
        print("  " + ui.grey("Epic; native, or the Windows build under Porting"))
        print("  " + ui.grey("Kit, Whisky, CrossOver, Wine or Proton."))
        print()
        print(ui.field("Python", "%d.%d.%d" % sys.version_info[:3], 10))
        host = plat.HOST_LABEL
        if plat.HOST == plat.MACOS:
            host += " · Apple Silicon" if plat.apple_silicon() else " · Intel"
        print(ui.field("Host", host, 10))
        print(ui.field("State", str(cfg.STATE_DIR), 10))
        print(ui.field("Game", app.conf["game_path"] or "not configured", 10))
        print()
        print("  " + ui.grey("MIT licensed. Named after the little grub-fly"))
        print("  " + ui.grey("that will not stop bothering you in Bone Bottom."))
        print()
        return 0

    if argv:
        # One-shot mode: beastfly ls, beastfly launch, ...
        app.dispatch(" ".join(argv))
        return 0

    if not app.conf.configured and app.conf["game_path"] and sys.stdin.isatty():
        print()
        print(ui.title())
        print()
        relocate(app)
        app.repl()
        return 0

    if not app.conf.configured:
        print()
        print(ui.title())
        print()
        ui.note("No Silksong install configured yet - let's find it.")
        if sys.stdin.isatty():
            cmd_setup(app, [])
        app.repl()
        return 0

    app.repl()
    return 0
