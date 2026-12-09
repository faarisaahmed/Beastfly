"""Arrow-key pickers.

A checklist for turning things on and off, a single-choice list, and a list
with extra action keys (profiles, settings). All of them redraw in place,
scroll when the list is taller than the terminal, show a detail line for the
highlighted row, and filter as you type after pressing `/`.

None of this works without an interactive terminal, so callers must check
`available()` and keep a typed fallback.
"""

import os
import sys

from . import keys
from . import ui

RAW_AVAILABLE = keys.RAW_AVAILABLE

CTRL_C, CTRL_U, ENTER, ESC, SPACE, TAB = 3, 21, 13, 27, 32, 9
BACKSPACE = (8, 127)


def available():
    return keys.available()


class Row:
    """One line in a picker.

    `label` and `meta` are what's shown; `detail` is a longer line printed
    under the list while this row is highlighted. A `heading` row is a
    section title the cursor skips over.
    """

    def __init__(self, label, meta="", checked=False, payload=None, detail="",
                 heading=False, badge=""):
        self.label = label
        self.meta = meta
        self.checked = checked
        self.payload = payload
        self.detail = detail
        self.heading = heading
        self.badge = badge

    @classmethod
    def section(cls, title):
        return cls(title, heading=True)


class _Picker:
    def __init__(self, header, rows, multi, footer="", actions=None, start=0,
                 boxes=True):
        self.header = header
        self.rows = rows
        self.multi = multi
        self.footer = footer
        self.boxes = boxes
        # Extra single-key actions, e.g. {"d": "delete"}. Returned to the caller
        # so it can prompt in cooked mode and then reopen the list.
        self.actions = actions or {}
        self.query = ""
        self.filtering = False
        self.visible = list(range(len(rows)))
        self.cursor = 0
        self.offset = 0
        self.drawn = 0
        self._place(start)

    # ---------------------------------------------------------- rows

    def _selectable(self, index):
        return not self.rows[self.visible[index]].heading

    def _place(self, row_index):
        """Put the cursor on rows[row_index] if visible, else the first real row."""
        if row_index in self.visible:
            self.cursor = self.visible.index(row_index)
        else:
            self.cursor = 0
        if self.visible and not self._selectable(self.cursor):
            self.move(1)

    def move(self, delta):
        if not self.visible or not any(self._selectable(i) for i in range(len(self.visible))):
            return
        step = 1 if delta > 0 else -1
        for _ in range(abs(delta)):
            index = self.cursor
            for _ in range(len(self.visible)):
                index = (index + step) % len(self.visible)
                if self._selectable(index):
                    break
            self.cursor = index

    def jump(self, index):
        """Move to an absolute position, then onto the nearest real row."""
        if not self.visible:
            return
        self.cursor = max(0, min(len(self.visible) - 1, index))
        if not self._selectable(self.cursor):
            self.move(1 if index == 0 or self.cursor < len(self.visible) - 1 else -1)

    def current(self):
        if not self.visible:
            return None
        return self.visible[self.cursor]

    def refilter(self):
        """Recompute which rows match the query, keeping the cursor if possible."""
        keep = self.current()
        folded = "".join(self.query.lower().split())
        if not folded:
            self.visible = list(range(len(self.rows)))
        else:
            matched = []
            for index, row in enumerate(self.rows):
                if row.heading:
                    continue
                haystack = "".join((ui.strip_ansi(row.label) + " "
                                    + ui.strip_ansi(row.meta)).lower().split())
                if folded in haystack or _subsequence(folded, haystack):
                    matched.append(index)
            self.visible = matched
        self._place(keep if keep is not None else 0)

    # ---------------------------------------------------------- layout

    def viewport(self):
        try:
            lines = os.get_terminal_size().lines
        except OSError:
            lines = 24
        # header, blank, detail, blank, footer, filter line, breathing room
        return max(3, min(len(self.visible) or 1, lines - 8))

    def scroll(self):
        span = self.viewport()
        if self.cursor < self.offset:
            self.offset = self.cursor
        elif self.cursor >= self.offset + span:
            self.offset = self.cursor - span + 1
        self.offset = max(0, min(self.offset, max(0, len(self.visible) - span)))

    def label_width(self, columns):
        longest = max([ui.visible_len(r.label) for r in self.rows if not r.heading] or [10])
        return max(12, min(longest, int(columns * 0.45)))

    def lines(self):
        self.scroll()
        span = self.viewport()
        columns = ui.width()
        width = self.label_width(columns)
        out = ["  " + self.header, ""]

        if not self.visible:
            out.append(ui.grey("    nothing matches “%s”" % self.query))
        if self.offset:
            out.append(ui.grey("    ↑ %d more" % self.offset))
        for position in range(self.offset, min(len(self.visible), self.offset + span)):
            row = self.rows[self.visible[position]]
            if row.heading:
                out.append("   " + ui.grey(row.label))
                continue
            here = position == self.cursor
            marker = ui.accent("❯") if here else " "
            if not self.boxes:
                box = ""
            elif self.multi:
                box = (ui.ok("[" + ui.ON + "]") if row.checked
                       else ui.grey("[ ]")) + " "
            else:
                box = (ui.ok("●") if row.checked else ui.grey("○")) + " "
            label = ui.truncate_visible(row.label, width)
            label = ui.bold(ui.white(label)) if here else ui.white(label)
            badge = (" " + row.badge) if row.badge else ""
            text = " %s %s%s%s  %s" % (marker, box, ui.pad(label, width), badge,
                                      ui.grey(row.meta))
            out.append(ui.truncate_visible(text, columns - 1))
        remaining = len(self.visible) - (self.offset + span)
        if remaining > 0:
            out.append(ui.grey("    ↓ %d more" % remaining))

        out.append("")
        row = self.rows[self.current()] if self.current() is not None else None
        detail = row.detail if row is not None else ""
        out.append(ui.truncate_visible(ui.grey("  " + detail), columns - 1) if detail else "")
        if self.filtering or self.query:
            cursor = "█" if self.filtering else ""
            out.append("  " + ui.accent("/") + " " + ui.white(self.query) + ui.grey(cursor)
                       + ui.grey("   %d of %d" % (len(self.visible),
                                                  sum(1 for r in self.rows if not r.heading))))
        out.append(ui.truncate_visible(ui.grey("  " + self.footer), columns - 1))
        return out

    def render(self):
        out = sys.stdout
        if self.drawn:
            out.write("\033[%dA" % self.drawn)
        out.write("\r\033[J")
        lines = self.lines()
        for line in lines:
            out.write(line + "\r\n")
        out.flush()
        self.drawn = len(lines)

    def clear(self):
        """Wipe the picker so the caller can print its own result."""
        out = sys.stdout
        if self.drawn:
            out.write("\033[%dA" % self.drawn)
        out.write("\r\033[J")
        out.flush()
        self.drawn = 0

    # ---------------------------------------------------------- loop

    def run(self):
        fd = sys.stdin.fileno()
        sys.stdout.write("\033[?25l")                 # hide the cursor
        try:
            with keys.raw(fd):
                self.render()
                while True:
                    byte = keys.read(fd)
                    if byte is None:
                        return None
                    result = self.handle(fd, byte)
                    if result is not None:
                        return None if result == "cancel" else result
                    self.render()
        finally:
            sys.stdout.write("\033[?25h")
            sys.stdout.flush()

    def handle(self, fd, byte):
        """Act on one key. Returns a result tuple, "cancel", or None to continue."""
        if byte == CTRL_C:
            return "cancel"

        if self.filtering:
            if byte in (ENTER, 10, TAB):
                self.filtering = False
                return None
            if byte in BACKSPACE:
                if self.query:
                    self.query = self.query[:-1]
                    self.refilter()
                else:
                    self.filtering = False
                return None
            if byte == CTRL_U:
                self.query = ""
                self.refilter()
                return None
            if byte == ESC:
                action = _escape(fd)
                if action is None:
                    self.filtering = False
                    self.query = ""
                    self.refilter()
                else:
                    self.navigate(action)
                return None
            if 32 <= byte < 127:
                self.query += chr(byte)
                self.refilter()
            return None

        if byte in (ord("q"), ord("Q")):
            return "cancel"
        if byte in (ENTER, 10):
            if self.current() is None:
                return None
            return ("select", self.current())
        if byte == ord("/"):
            self.filtering = True
            return None
        character = chr(byte) if 32 <= byte < 127 else ""
        if character and character in self.actions and self.current() is not None:
            return ("action", character, self.current())
        if byte == SPACE and self.multi and self.current() is not None:
            row = self.rows[self.current()]
            row.checked = not row.checked
        elif byte == SPACE and not self.multi and self.current() is not None:
            return ("select", self.current())
        elif byte == ord("j"):
            self.move(1)
        elif byte == ord("k"):
            self.move(-1)
        elif byte == ord("a") and self.multi:
            for index in self.visible:
                if not self.rows[index].heading:
                    self.rows[index].checked = True
        elif byte == ord("n") and self.multi:
            for index in self.visible:
                if not self.rows[index].heading:
                    self.rows[index].checked = False
        elif byte == ord("i") and self.multi:
            for index in self.visible:
                if not self.rows[index].heading:
                    self.rows[index].checked = not self.rows[index].checked
        elif byte == ESC:
            action = _escape(fd)
            if action is None:
                if self.query:
                    self.query = ""
                    self.refilter()
                    return None
                return "cancel"                     # bare Esc cancels
            self.navigate(action)
        return None

    def navigate(self, action):
        if action == "up":
            self.move(-1)
        elif action == "down":
            self.move(1)
        elif action == "home":
            self.jump(0)
        elif action == "end":
            self.jump(len(self.visible) - 1)
        elif action == "pageup":
            self.jump(self.cursor - self.viewport())
        elif action == "pagedown":
            self.jump(self.cursor + self.viewport())


def _subsequence(needle, haystack):
    position = 0
    for char in needle:
        position = haystack.find(char, position) + 1
        if position == 0:
            return False
    return len(needle) >= 3


def _escape(fd):
    sequence = ""
    while len(sequence) < 6:
        byte = keys.read_within(fd, 0.03)
        if byte is None:
            break
        sequence += chr(byte)
        if sequence[-1].isalpha() or sequence[-1] == "~":
            break
    return {
        "[A": "up", "OA": "up", "[B": "down", "OB": "down",
        "[H": "home", "OH": "home", "[1~": "home",
        "[F": "end", "OF": "end", "[4~": "end",
        "[5~": "pageup", "[6~": "pagedown",
    }.get(sequence, None if not sequence else "ignore")


CHECKLIST_FOOTER = ("↑↓ move   space toggle   a all   n none   i invert   "
                    "/ filter   enter confirm   q cancel")
CHOOSE_FOOTER = "↑↓ move   / filter   enter select   q cancel"


def checklist(header, rows, footer=None):
    """Toggle many. Returns the rows with .checked updated, or None if cancelled."""
    if not any(not r.heading for r in rows):
        return None
    view = _Picker(header, rows, multi=True, footer=footer or CHECKLIST_FOOTER)
    result = view.run()
    view.clear()
    return rows if result and result[0] == "select" else None


def choose(header, rows, footer=None, boxes=True, start=None):
    """Pick one. Returns the chosen Row, or None if cancelled."""
    if not any(not r.heading for r in rows):
        return None
    if start is None:
        start = next((i for i, r in enumerate(rows) if r.checked and not r.heading), 0)
    view = _Picker(header, rows, multi=False, footer=footer or CHOOSE_FOOTER,
                   start=start, boxes=boxes)
    result = view.run()
    view.clear()
    if result is None or result[0] != "select":
        return None
    return rows[result[1]]


def manage(header, rows, actions, footer=None, start=None, boxes=True):
    """Single-select list with extra action keys.

    Returns ("select", Row), ("action", key, Row), or None if cancelled. The
    caller handles the action - typically by prompting for text and reopening,
    passing `start` so the cursor comes back where it was.
    """
    if not any(not r.heading for r in rows):
        return None
    if start is None:
        start = next((i for i, r in enumerate(rows) if r.checked and not r.heading), 0)
    view = _Picker(header, rows, multi=False, footer=footer or CHOOSE_FOOTER,
                   actions=actions, start=start, boxes=boxes)
    result = view.run()
    view.clear()
    if result is None:
        return None
    if result[0] == "select":
        return ("select", rows[result[1]])
    return ("action", result[1], rows[result[2]])


def index_of(rows, row):
    """Position of `row` in `rows`, for reopening a list where it was left."""
    for index, candidate in enumerate(rows):
        if candidate is row:
            return index
    return 0
