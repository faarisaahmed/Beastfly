"""Terminal presentation: colour, symbols, the beastfly mark, small layout helpers."""

import os
import re
import shutil
import sys
import threading
import unicodedata
from contextlib import contextmanager

VERSION = "0.2.2"


def _prepare_windows_console():
    """Make the Windows console speak UTF-8 before anything is printed.

    The menus and headers are built from ✓, · and box-drawing characters. A
    console left on a legacy code page, or a redirected stdout that inherited
    cp1252, raises UnicodeEncodeError on the first one of those.
    """
    try:
        import ctypes
        ctypes.windll.kernel32.SetConsoleOutputCP(65001)
    except Exception:
        pass
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError, OSError):
            pass


def _enable_windows_colour():
    """Turn on ANSI handling in the Windows console.

    Windows Terminal and PowerShell understand escape codes, but only once a
    process asks for them. Without this, colour would have to be switched off
    on Windows entirely - TERM is never set there, so the check below would
    already have decided that.
    """
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32
        # -11 is STD_OUTPUT_HANDLE, 0x4 is ENABLE_VIRTUAL_TERMINAL_PROCESSING.
        handle = kernel32.GetStdHandle(-11)
        mode = ctypes.c_uint32()
        if not kernel32.GetConsoleMode(handle, ctypes.byref(mode)):
            return False
        return bool(kernel32.SetConsoleMode(handle, mode.value | 0x4))
    except Exception:
        return False


_WINDOWS = os.name == "nt"
if _WINDOWS:
    _prepare_windows_console()

_COLOR = (
    sys.stdout.isatty()
    and os.environ.get("NO_COLOR") is None
    and (_enable_windows_colour() if _WINDOWS
         else os.environ.get("TERM") not in (None, "", "dumb"))
)

# ✓ and ✗ carry meaning - enabled or not - so on a console that can't encode
# them they fall back to ASCII rather than printing as a replacement character.
# Decoration elsewhere (rules, arrows) is allowed to degrade.
try:
    "✓ ● ═".encode(sys.stdout.encoding or "utf-8")
    _UNICODE = True
except (UnicodeEncodeError, LookupError):
    _UNICODE = False


def _sgr(code):
    def wrap(text):
        if not _COLOR:
            return str(text)
        return "\033[%sm%s\033[0m" % (code, text)
    return wrap


bold = _sgr("1")
dim = _sgr("2")
accent = _sgr("38;5;168")   # Hornet crimson
ok = _sgr("38;5;114")       # enabled / present
bad = _sgr("38;5;167")      # disabled / missing
warn = _sgr("38;5;179")     # update available
grey = _sgr("38;5;245")
white = _sgr("38;5;253")

ON = "✓" if _UNICODE else "+"
OFF = "✗" if _UNICODE else "-"
ACTIVE = "●" if _UNICODE else "*"
UPDATE = "↑" if _UNICODE else "^"


def title():
    """One-line header. No ASCII art - it never read well at terminal size."""
    return (bold(accent("beastfly")) + grey(" " + VERSION)
            + grey("  ·  Silksong mod manager"))


_ANSI = re.compile(r"\033\[[0-9;]*m")


def strip_ansi(text):
    return _ANSI.sub("", str(text))


def _cells(char):
    """Terminal columns a character takes: 2 for CJK and other wide glyphs."""
    if ord(char) < 0x1100:
        return 1
    if unicodedata.combining(char):
        return 0
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1


def visible_len(text):
    """Width as the terminal sees it, ignoring colour escapes."""
    plain = _ANSI.sub("", str(text))
    if plain.isascii() if hasattr(plain, "isascii") else all(ord(c) < 128 for c in plain):
        return len(plain)
    return sum(_cells(c) for c in plain)


def pad(text, columns):
    """ljust that stays correct once colour has been applied."""
    return str(text) + " " * max(0, columns - visible_len(text))


def truncate_visible(text, limit):
    """Truncate to `limit` visible columns, keeping colour escapes intact."""
    text = str(text)
    if visible_len(text) <= limit:
        return text
    out, shown, index = [], 0, 0
    keep = max(0, limit - 1)
    while index < len(text):
        if text[index] == "\033":
            end = text.find("m", index)
            if end == -1:
                break
            out.append(text[index:end + 1])
            index = end + 1
            continue
        cells = _cells(text[index])
        if shown + cells > keep:
            break
        out.append(text[index])
        shown += cells
        index += 1
    tail = "…" if limit > 0 else ""
    if "\033" in text:
        return "".join(out) + tail + "\033[0m"
    return "".join(out) + tail


def width(default=80):
    return max(40, min(shutil.get_terminal_size((default, 24)).columns, 100))


def header(text, rule="─"):
    """A title with a rule under it, as wide as the terminal allows."""
    return "  " + bold(white(text)) + "\n" + grey("  " + rule * (width() - 4))


def rule():
    return grey("  " + "─" * (width() - 4))


def section(text):
    return grey(text.upper())


def field(label, value, pad=30):
    return "  " + white(str(label).ljust(pad)) + grey(str(value))


def state(enabled):
    return ok(ON) if enabled else bad(OFF)


def plural(n, one, many=None):
    return "%d %s" % (n, one if n == 1 else (many or one + "s"))


def truncate(text, limit):
    return truncate_visible(text, limit)


def info(msg):
    print(grey("  " + msg))


def good(msg):
    print("  " + ok(ON) + " " + msg)


def fail(msg):
    print("  " + bad(OFF) + " " + msg)


def note(msg):
    print("  " + warn("!") + " " + msg)


def confirm(question, default=False):
    """Ask a yes/no question. Returns default on EOF so scripted runs don't hang."""
    hint = "Y/n" if default else "y/N"
    try:
        answer = input("  " + question + " " + grey("[" + hint + "]") + " ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return default
    if not answer:
        return default
    return answer in ("y", "yes")


def ask(question, current=""):
    suffix = grey(" [" + truncate(current, 40) + "]") if current else ""
    try:
        answer = input("  " + question + suffix + "\n  > ").strip()
    except (EOFError, KeyboardInterrupt):
        print()
        return None
    return answer or None


def choose(prompt, options, render=str, always=False):
    """Pick one of `options`. Returns the chosen item, or None if cancelled.

    Arrow keys when there's a terminal, a numbered list when there isn't.
    `render` returns a label, or a (label, meta) pair. A single option is
    taken without asking unless `always` is set.
    """
    if not options:
        return None
    if len(options) == 1 and not always:
        return options[0]
    from . import picker
    if picker.available():
        rows = []
        for option in options:
            shown = render(option)
            label, meta = shown if isinstance(shown, tuple) else (shown, "")
            rows.append(picker.Row(label, meta, payload=option))
        chosen = picker.choose(bold(white(prompt)), rows, boxes=False)
        return chosen.payload if chosen else None
    print()
    for i, option in enumerate(options, 1):
        shown = render(option)
        if isinstance(shown, tuple):
            shown = shown[0] + "  " + grey(shown[1])
        print("  " + accent("[%d]" % i) + " " + shown)
    print()
    raw = ask(prompt + " (number, or blank to cancel)")
    if not raw or not raw.isdigit():
        return None
    index = int(raw)
    if 1 <= index <= len(options):
        return options[index - 1]
    return None


def progress(label, done, total):
    """Single-line download meter, redrawn in place."""
    if not _COLOR:
        return
    if not total:
        # No Content-Length: show bytes so far rather than nothing at all.
        sys.stdout.write("\r\033[K  %s %s" % (truncate(label, 24).ljust(24),
                                               grey(size(done))))
        sys.stdout.flush()
        return
    span = 24
    filled = min(span, int(span * done / total))
    bar = accent("━" * filled) + grey("─" * (span - filled))
    pct = min(100, 100 * done / total)
    sys.stdout.write("\r\033[K  %s %s %3.0f%%  %s" % (
        truncate(label, 24).ljust(24), bar, pct, grey(size(total))))
    sys.stdout.flush()


def progress_done():
    if _COLOR:
        sys.stdout.write("\r\033[K")
        sys.stdout.flush()


_FRAMES = "⠋⠙⠹⠸⠼⠴⠦⠧⠇⠏" if _UNICODE else "|/-\\"


@contextmanager
def spinner(message):
    """Show `message` with a spinner while a slow, silent call runs.

    Network calls are the only slow thing Beastfly does, and a prompt that
    just sits there reads as a hang. Without a colour terminal this prints the
    message once and gets out of the way.
    """
    if not _COLOR:
        info(message)
        yield
        return
    stop = threading.Event()

    def spin():
        index = 0
        while not stop.wait(0.08):
            sys.stdout.write("\r\033[K  %s %s" % (accent(_FRAMES[index % len(_FRAMES)]),
                                                   grey(message)))
            sys.stdout.flush()
            index += 1

    worker = threading.Thread(target=spin, daemon=True)
    worker.start()
    try:
        yield
    finally:
        stop.set()
        worker.join()
        sys.stdout.write("\r\033[K")
        sys.stdout.flush()


def size(count):
    count = float(count or 0)
    for unit in ("B", "KB", "MB", "GB"):
        if count < 1024:
            return ("%.0f %s" if unit in ("B", "KB") else "%.1f %s") % (count, unit)
        count /= 1024.0
    return "%.1f TB" % count


def ago(seconds):
    seconds = max(0, int(seconds))
    if seconds < 60:
        return "just now" if seconds < 5 else "%ds ago" % seconds
    if seconds < 3600:
        return "%dm ago" % (seconds // 60)
    if seconds < 86400:
        return "%dh ago" % (seconds // 3600)
    if seconds < 86400 * 60:
        return "%dd ago" % (seconds // 86400)
    return "%dmo ago" % (seconds // (86400 * 30))


def table(rows, indent=2, gap=2, widths=None):
    """Lay out rows of cells in columns sized to their content.

    Cells may carry colour. The last column is never padded, and the first
    column gives way first when the terminal is too narrow.
    """
    rows = [list(r) for r in rows]
    if not rows:
        return []
    columns = max(len(r) for r in rows)
    for r in rows:
        r.extend([""] * (columns - len(r)))
    if widths is None:
        widths = [max(visible_len(r[c]) for r in rows) for c in range(columns)]
    else:
        widths = list(widths)
    available = width() - indent - gap * (columns - 1)
    # The last column is the free-text one (descriptions): it takes whatever
    # room is left. Only if that leaves it too narrow does the first give way.
    fixed = sum(widths[:-1])
    widths[-1] = min(widths[-1], max(0, available - fixed))
    if widths[-1] < 12 and columns > 1:
        squeeze = min(widths[0] - 10, 12 - widths[-1])
        if squeeze > 0:
            widths[0] -= squeeze
            widths[-1] += squeeze
    out = []
    for r in rows:
        cells = []
        for c, cell in enumerate(r):
            cell = truncate_visible(cell, widths[c])
            cells.append(cell if c == columns - 1 else pad(cell, widths[c]))
        out.append(" " * indent + (" " * gap).join(cells).rstrip())
    return out


def wrap(text, limit, lines=6):
    words, out, current = str(text).split(), [], ""
    for word in words:
        if current and len(current) + len(word) + 1 > limit:
            out.append(current)
            current = word
        else:
            current = (current + " " + word).strip()
    if current:
        out.append(current)
    return out[:lines]
