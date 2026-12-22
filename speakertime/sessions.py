"""The sessions every page shares, and the rules for who hosts them.

One process serves every visitor (Streamlit Community Cloud runs one per
app), each page in a thread of its own, so a table in this module behind one
lock is what the host's page and every viewer's page see. The sessions
themselves are not written to disk: a restart of the app (a reboot, a push,
a sleep after 12 hours without visitors) ends every session. Their settings
are kept, so a session started again under its ID starts from them (Terry,
2026-11-01, item 11; ``Settings``): in a file beside the program
(``REMEMBER_FILE``), which lasts only as long as the machine (on Community
Cloud a Reboot starts a new one: measured 2026-11-03), and, when the app has
a token for one, in a gist as well, which outlasts it (``store``, v1.9).

Nothing here imports Streamlit. A page is named by an id the caller gives
(the page's Streamlit session id), and the caller passes in a way to ask
whether a page is still connected; tests pass a clock they step by hand.

The rules (Terry, 2026-10-30):
- Create New Session with an ID whose session has a host connected is
  refused ("choose another"). Otherwise the ID becomes the creator's.
- A session goes on running when its host leaves (the window closed, the
  connection lost). Anyone connected to it is then offered the host's role
  ("Assume Host Role?"), an offer that stays up until a host connects, even
  after a No.
- A host who comes back (a reload, the window opened again) is the host again
  without typing anything, by a token kept in a cookie in their browser
  (``web``), unless someone else has taken the host's role meanwhile.
- (2026-11-01) The host sets the size of each timer's figures for everyone
  (``set_size``). Each panel chooses its own way of showing the times; the
  host's is the default of a page as it opens, and of every page again each
  time a host connects (``host_mode``, ``host_epoch``).
- (Terry, 2026-11-01, item 3) A host and a viewer may be two tabs of one
  browser. Every tab of a browser holds the host's token (the cookie is the
  browser's), so a page already showing the session takes the host's role
  by the token only if it is the host's own tab (a reload of it: ``host_tab``);
  another tab is a viewer like any other, offered the role after the grace.
  Measured 2026-11-03: before this, the host's tab reloaded while a viewer's
  tab of the same browser was open, and the viewer's tab became the host.
- (Terry, 2026-11-01, items 4, 9 and 10) The host sets each timer's colour
  and the Time Left Warning, with its colour, for everyone (``set_colour``,
  ``control("warning")``, ``set_warning_colour``; the rules in ``colours``).
- (Terry, 2026-11-01, item 11) Once everyone has left a session and it has
  gone, its latest settings are remembered: Create New Session under its ID
  starts from them (``Settings``).
- (Terry, 2026-11-03) The host alone has a Buzzer: while it is held, every
  page shows it (``buzz``). It is no setting, so it is never remembered.
"""

from __future__ import annotations

import json
import math
import os
import secrets
import sys
import threading
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path

from . import ids
from .colours import (
    AUTO, CLOCK_COLOURS, DARK, DEFAULT_COLOUR, LIGHT, WARNING_CANDIDATES, choose, warning_choices, warning_colour,
)
from .store import GistStore, StoreError
from .timer import CLOCK, MODES, Timer, limit_minutes, limit_seconds

HOST_GRACE_S = 10.0
"""A host's page that has closed still counts as the host for this long after it last checked in.

A dropped connection that comes back within it (Streamlit reconnects a page
by itself) never offers the host's role to anyone. Its page checks in once a
second while shown (``web.CHECK_IN_S``).
"""

HOST_AWAY_S = 120.0
"""For this long instead, where the page has said that it is hidden (``Registry.away``).

A phone pauses its browser, and the connection closes, as soon as another app
is opened or the screen locks, so a host who looked at a message lost the role
to whoever answered first (Terry, 2026-12-22). Every other loss keeps the 10 s.
"""

COMMANDS = ("start", "stop", "reset", "limit", "warning")
"""What the host's buttons and boxes ask for (``Registry.control``, ``Registry.commands``)."""

COMMANDS_MOST = 500
"""The most commands taken from a page at once."""

QUEUES_MOST = 8
"""How many pages' last commands applied a session remembers (``Session.applied``)."""

FORGET_PAGE_S = 120.0
"""A viewer's page that is neither connected nor heard from for this long is taken off the session's list."""

EXPIRE_AFTER_S = 6 * 3600.0
"""A session nobody has had open for this long is removed, and its ID is free again.

Long enough for a day's programme with a long break (a session is a few
numbers, so keeping it costs nothing); Community Cloud's app sleeps after
12 hours without visitors anyway, which ends every session.
"""

TOKEN_BYTES = 16
"""The host's token: 128 random bits, sent as 22 URL-safe characters (``secrets.token_urlsafe``)."""

HOST = "host"
VIEWER = "viewer"

SIZED = ("elapsed", "remaining")
"""The timers whose size the host sets (the Time Limit's figures keep theirs)."""

SIZE_MIN, SIZE_MAX, SIZE_STEP, SIZE_DEFAULT = 25, 800, 5, 200
"""A timer's size, in percent of the figures' size at 100 (``web``): SIZE_MAX is the largest.

v1.3 (Terry, 2026-11-03: in v1.2 the figures stopped growing part way up
the slider): 400 was the largest, at which five characters ("12:34") just
fill a panel of the page's centred column, about 700 px. v1.6 (Terry, the
same day: the slider's maximum "about double the actual largest clock size
that is available at present"): the panel spans the browser window, and
800 draws figures twice as large where the panel is wide enough (a little
over 1,400 px for five characters); on a narrower one they stop at its
width. The pop-out stops at 400's size: there its figures already fill
the window's width at 400 (or half its height, in a wide, low one), and
Chrome sets the pop-out's size, not the page (measured). The default is
200, figures the size v1.3 drew at it.
"""
_V12_LARGEST = 400
"""The largest size v1.2's figures reached, on this scale: its sizes, read at twice their number, stop here."""


REMEMBER_KEPT = 500
"""The most sessions whose settings are remembered, the most recently changed."""

STORE_FORMAT = 2
"""The remembered settings' file: {"format": 2, "sessions": {ID: settings}} from v1.3; v1.2's held the table of sessions alone."""

_REPLACE_PAUSES = (0.05, 0.1, 0.2, None)
"""Pauses (seconds) between tries of putting the written file in place; None: the last try."""

REMEMBER_FILE = Path(os.environ.get("SPEAKERTIME_REMEMBER") or Path(__file__).resolve().parents[1] / "remembered_sessions.json")
"""Where the settings are kept between runs of the app: beside the program (left out of git), or the file named by SPEAKERTIME_REMEMBER (the checks use their own)."""

REMOTE_RETRY_S = 60.0
"""After the gist could not be read, the soonest ``Registry.use_remote`` tries it again."""

BUZZ_HOLD_S = 8.0
"""A Buzzer held stops by itself this long after the host's page last said it was held (Terry, 2026-11-03: 8 s, 15 until then).

So a page that closes or loses its connection with the button down cannot
leave it sounding. While the button is held the page says so again every
third of this (``web._BUZZ_RESEND_MS``), so a hold of any length goes on.
"""


class Refused(Exception):
    """An action not done, with the reason to show the person (the message is shown as it is)."""


@dataclass
class Settings:
    """What the host has set in a session: what a session started again under its ID starts from (item 11)."""

    limit: float | None = None
    """The Time Limit, minutes to a tenth."""
    warning: float | None = None
    """The Time Left Warning, minutes to a tenth; None (blank), 0 or less mean none."""
    warning_colour: str = AUTO
    """The warning's colour: AUTO (Terry's rule) or a name of ``colours.WARNING_CANDIDATES``."""
    sizes: dict[str, int] = field(default_factory=lambda: dict.fromkeys(SIZED, SIZE_DEFAULT))
    """Each timer's size in percent (SIZED)."""
    colours: dict[str, str] = field(default_factory=lambda: dict.fromkeys(SIZED, DEFAULT_COLOUR))
    """Each timer's figures' colour, a name of ``colours.CLOCK_COLOURS``."""
    theme: str = DARK
    """The panel's theme, as the last choice of black or white left it."""
    host_mode: str = CLOCK
    """The host's way of showing the times."""

    @classmethod
    def read(cls, kept: object, size_factor: int = 1) -> Settings:
        """Settings from what was kept (the file), each one checked: anything spoilt or unknown is left at its default.

        ``size_factor`` takes sizes kept on an older scale to this one (2 for
        v1.2's file, ``Registry._load``), within SIZE_MIN to SIZE_MAX.
        """
        settings = cls()
        if not isinstance(kept, dict):
            return settings
        settings.limit = limit_minutes(kept.get("limit")) if isinstance(kept.get("limit"), (int, float)) else None
        settings.warning = limit_minutes(kept.get("warning")) if isinstance(kept.get("warning"), (int, float)) else None
        if kept.get("warning_colour") == AUTO or kept.get("warning_colour") in WARNING_CANDIDATES:
            settings.warning_colour = kept["warning_colour"]
        for timer in SIZED:
            size = (kept.get("sizes") or {}).get(timer) if isinstance(kept.get("sizes"), dict) else None
            if isinstance(size, int) and SIZE_MIN <= size <= SIZE_MAX:
                settings.sizes[timer] = min(SIZE_MAX if size_factor == 1 else _V12_LARGEST, size * size_factor)
            colour = (kept.get("colours") or {}).get(timer) if isinstance(kept.get("colours"), dict) else None
            if colour in CLOCK_COLOURS:
                settings.colours[timer] = colour
        if kept.get("theme") in (DARK, LIGHT):
            settings.theme = kept["theme"]
        if kept.get("host_mode") in MODES:
            settings.host_mode = kept["host_mode"]
        return settings


@dataclass
class Session:
    sid: str
    token: str
    """The host's token: a page that holds it may host without being asked (``Registry.join``, ``check_in``)."""
    timer: Timer = field(default_factory=Timer)
    host: str | None = None
    """The hosting page's id; None once the host has left by Leave Session."""
    host_tab: str | None = None
    """The hosting page's tab (a random id the tab keeps through its reloads, ``web``); None where the page could not say."""
    host_seen: float = 0.0
    """When the host's page last checked in (the monotonic clock)."""
    host_away: bool = False
    """The host's page has said that it is hidden, on a phone in another app (``Registry.away``): HOST_AWAY_S for HOST_GRACE_S."""
    viewers: dict[str, float] = field(default_factory=dict)
    """Each viewer's page id and when it last checked in."""
    attended: float = 0.0
    """When any page last had the session open: it is removed EXPIRE_AFTER_S after."""
    version: int = 0
    """Raised by every change a page shows: the timer, the Time Limit, the host, the sizes."""
    sizes: dict[str, int] = field(default_factory=lambda: dict.fromkeys(SIZED, SIZE_DEFAULT))
    """Each timer's size in percent (SIZED), as the host set it."""
    host_mode: str = CLOCK
    """The host's way of showing the times: the default of a page as it opens, and of every page when a host connects."""
    host_epoch: int = 0
    """Raised each time a page becomes the host: every other page then takes ``host_mode`` again."""
    browsers: dict[str, str] = field(default_factory=dict)
    """Each page's browser (a random id its cookie keeps), so that a browser's own pages can be told (``Registry.candidates``)."""
    colours: dict[str, str] = field(default_factory=lambda: dict.fromkeys(SIZED, DEFAULT_COLOUR))
    """Each timer's figures' colour (a name of ``colours.CLOCK_COLOURS``), as the host set it."""
    theme: str = DARK
    """The panel's theme (``colours.DARK`` or ``LIGHT``), as the host's last choice of black or white left it."""
    warning: float | None = None
    """The Time Left Warning in minutes, to a tenth; None (blank), 0 or less mean none."""
    warning_colour: str = AUTO
    """The warning's colour: AUTO (Terry's rule) or a name of ``colours.WARNING_CANDIDATES``."""
    buzz_until: float = 0.0
    """While the clock is before this, the host's Buzzer is held (``Registry.buzz``)."""
    reign: str = field(default_factory=lambda: _new_reign())
    """Differs for each holder of the host's role (it changes with the token): a page's kept commands are for the reign they were given in."""
    commanded: float = 0.0
    """When the timer's last command took effect, or the reign began: a command given earlier, arriving late, counts from here."""
    applied: dict[str, int] = field(default_factory=dict)
    """The number of the last command applied from each page's queue (``Registry.commands``)."""

    def settings(self) -> Settings:
        """What the host has set, as remembered (``Settings``)."""
        return Settings(limit=self.timer.limit, warning=self.warning, warning_colour=self.warning_colour,
                        sizes=dict(self.sizes), colours=dict(self.colours), theme=self.theme, host_mode=self.host_mode)

    def apply(self, settings: Settings) -> None:
        """Start from remembered settings (a session started again under its ID)."""
        self.timer.limit = settings.limit
        self.warning = settings.warning
        self.warning_colour = settings.warning_colour
        self.sizes = dict(settings.sizes)
        self.colours = dict(settings.colours)
        self.theme = settings.theme
        self.host_mode = settings.host_mode


@dataclass(frozen=True)
class Shown:
    """What a page shows of a session at one moment."""

    elapsed: float
    running: bool
    limit: float | None
    version: int
    hosted: bool
    """True while a host's page is connected (or was, within HOST_GRACE_S, or HOST_AWAY_S if it had gone to another app)."""
    viewers: int
    """How many viewers' pages are connected."""
    sizes: dict[str, int]
    """Each timer's size in percent, as the host set it."""
    host_mode: str
    """The host's way of showing the times."""
    host_epoch: int
    """How many times a page has become the host."""
    colours: dict[str, str]
    """Each timer's figures' colour, a name of ``colours.CLOCK_COLOURS``."""
    theme: str
    """The panel's theme."""
    warning: float | None
    """The Time Left Warning in minutes; None for none."""
    warning_colour: str
    """The warning's colour as chosen: AUTO or a name of ``colours.WARNING_CANDIDATES``."""
    buzzing: bool
    """Whether the host's Buzzer is held."""
    away: bool
    """``Session.host_away``: the host's page says it again if this is not so."""
    now: float
    """The server's clock at this moment, from which a page reckons when a command was given."""
    reign: str
    """``Session.reign``."""
    applied: dict[str, int]
    """``Session.applied``: a page drops the commands it keeps once they are here."""

    def for_script(self) -> dict[str, object]:
        """What the page's script needs to run the clock (``web._HUB_JS``): the limit and the warning in whole seconds (None for none), and the colours as drawn."""
        return {
            "elapsed": self.elapsed,
            "running": self.running,
            "limit": limit_seconds(self.limit),
            "warning": limit_seconds(self.warning),
            "version": self.version,
            "buzz": self.buzzing,
            "away": self.away,
            "now": self.now,
            "reign": self.reign,
            "applied": dict(self.applied),
            "sizes": dict(self.sizes),
            "look": {
                "theme": self.theme,
                "names": dict(self.colours),
                "elapsed": CLOCK_COLOURS[self.colours["elapsed"]],
                "remaining": CLOCK_COLOURS[self.colours["remaining"]],
                "warning": warning_colour(self.warning_colour, self.colours),
            },
        }

    def warning_buttons(self) -> tuple[list[tuple[str, str]], str]:
        """The warning's colour buttons for the host: (name, hex) for AUTO and the four others, and the one chosen (AUTO where the choice is not among them)."""
        choices = warning_choices(self.colours)
        buttons = [(AUTO, warning_colour(AUTO, self.colours))] + choices
        chosen = self.warning_colour if any(name == self.warning_colour for name, _ in choices) else AUTO
        return buttons, chosen


@dataclass(frozen=True)
class Checked:
    """A page's check-in: its role now, and what it shows."""

    role: str
    """HOST or VIEWER."""
    shown: Shown
    token: str | None
    """The session's token, given to the page that became its host in this check-in (its own token was the session's and the host had gone); None otherwise."""


def _new_reign() -> str:
    return secrets.token_hex(6)


def _new_token() -> str:
    return secrets.token_urlsafe(TOKEN_BYTES)


class Registry:
    """Every session, behind one lock. One instance, ``REGISTRY``, serves the app; tests make their own."""

    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        connected: Callable[[str], bool | None] | None = None,
        store: Path | None = None,
    ) -> None:
        """``connected(page)`` says whether a page's connection is open: True, False, or None where it cannot tell.

        Where it cannot tell, a page counts only while it checks in (HOST_GRACE_S).
        ``store`` is the file the sessions' settings are kept in between runs
        (None: kept for this run only).
        """
        self._lock = threading.Lock()
        self._sessions: dict[str, Session] = {}
        self._clock = clock
        self._connected = connected or (lambda _page: None)
        self._store = store
        self._written = 0.0
        """When the table of settings was last written (the wall clock: it is compared across machines)."""
        self._remote: GistStore | None = None
        self._remote_next = 0.0
        """When ``use_remote`` may try the gist again after it could not be read (this registry's clock)."""
        self._remembered: dict[str, Settings] = self._load()

    def set_connected(self, connected: Callable[[str], bool | None]) -> None:
        """Give the way to ask whether a page is connected: the page has it only once Streamlit runs."""
        self._connected = connected

    # -- the settings remembered (item 11) ------------------------------------

    def _load(self) -> dict[str, Settings]:
        """The settings kept in the store, each checked (``Settings.read``); none if there is no store or no file yet."""
        if self._store is None or not self._store.is_file():
            return {}
        try:
            text = self._store.read_text(encoding="utf-8")
        except OSError as problem:
            print(f"Warning: the remembered settings in {self._store} could not be read ({problem}); starting without them.",
                  file=sys.stderr)
            return {}
        table = self._parse(text, str(self._store))
        if table is None:
            return {}
        self._written = table[0]
        return table[1]

    @staticmethod
    def _parse(text: str, where: str) -> tuple[float, dict[str, Settings]] | None:
        """A table of settings as written (``_table_text``): when it was written, and each session's, checked; None, said so, if spoilt."""
        try:
            kept = json.loads(text)
            if not isinstance(kept, dict):
                raise ValueError("not a table of sessions")
            # v1.2 wrote the table of sessions itself, its sizes on a scale half
            # as fine (SIZE_DEFAULT was 100); from v1.3 it is under "sessions".
            factor = 1 if kept.get("format") == STORE_FORMAT else 2
            sessions = kept.get("sessions") if factor == 1 else kept
            if not isinstance(sessions, dict):
                raise ValueError("no table of sessions")
        except ValueError as problem:
            print(f"Warning: the remembered settings in {where} could not be read ({problem}); starting without them.",
                  file=sys.stderr)
            return None
        written = kept.get("written") if factor == 1 else None
        return (float(written) if isinstance(written, (int, float)) else 0.0,
                {sid: Settings.read(settings, factor) for sid, settings in sessions.items()
                 if isinstance(sid, str) and ids.normalized(sid) == sid and not ids.problem(sid)})

    def _table_text(self) -> str:
        return json.dumps({"format": STORE_FORMAT, "written": self._written,
                           "sessions": {sid: asdict(s) for sid, s in self._remembered.items()}}, indent=1)

    def has_remote(self) -> bool:
        """Whether the settings are kept in a gist as well (``use_remote``)."""
        return self._remote is not None

    def remote_written(self, timeout: float) -> bool:
        """Wait up to ``timeout`` seconds for the gist to hold the latest table; whether it does (for the checks)."""
        return self._remote is None or self._remote.flush(timeout)

    def use_remote(self, remote: GistStore) -> None:
        """Keep the settings in ``remote`` as well (v1.9), starting from its table and the file's together.

        Read once; where it cannot be read, nothing is written to it either
        (that would put this machine's table, perhaps empty after a Reboot,
        in place of the one kept there), and the next call at least
        REMOTE_RETRY_S later tries again. The two tables are merged: a
        session in both takes the newer table's settings (a write to the
        gist may still have been waiting when the app restarted on the same
        machine), a session already running keeps its own, and no session
        in either is dropped. Whichever of the two lacks the result is
        brought up to it.
        """
        with self._lock:
            if self._remote is not None or self._clock() < self._remote_next:
                return
            self._remote_next = self._clock() + REMOTE_RETRY_S
        try:
            text = remote.load()
        except StoreError as problem:
            print(f"Warning: the remembered settings could not be read from the gist ({problem}); "
                  f"trying again in {REMOTE_RETRY_S:.0f} s.", file=sys.stderr)
            return
        table = None if text is None else self._parse(text, "the gist")
        with self._lock:
            if self._remote is not None:
                return
            self._remote = remote
            kept = table[1] if table is not None else {}
            if table is not None and table[0] >= self._written:
                newer, older = kept, self._remembered
            else:
                newer, older = self._remembered, kept
            merged = {sid: settings for sid, settings in older.items() if sid not in newer}
            merged.update(newer)
            for sid in self._sessions:  # a session already running keeps its own, as the latest
                if sid in self._remembered:
                    merged.pop(sid, None)
                    merged[sid] = self._remembered[sid]
            while len(merged) > REMEMBER_KEPT:
                del merged[next(iter(merged))]
            file_behind, gist_behind = merged != self._remembered, merged != kept
            self._remembered = merged
            if gist_behind:
                self._written = time.time()
                self._write_table()
            elif file_behind:
                self._written = table[0]
                self._write_file()

    def _remember(self, session: Session) -> None:
        """Keep ``session``'s settings as its latest (and write them to the store): called under the lock at every change of them."""
        self._remembered.pop(session.sid, None)
        self._remembered[session.sid] = session.settings()
        while len(self._remembered) > REMEMBER_KEPT:
            del self._remembered[next(iter(self._remembered))]
        self._written = time.time()
        self._write_table()

    def _write_table(self) -> None:
        """The table to the file and to the gist (in the background), under the lock."""
        self._write_file()
        if self._remote is not None:
            self._remote.save(self._table_text())

    def _write_file(self) -> None:
        if self._store is None:
            return
        try:
            temporary = self._store.with_name(self._store.name + ".tmp")
            temporary.write_text(self._table_text(), encoding="utf-8")
            # On Windows a file written a moment before can refuse the replace for a few
            # milliseconds (its virus scan or indexer: measured with ratesplot, 2026-10-28,
            # and here, 2026-11-03): tried again after short pauses before giving up.
            for pause in _REPLACE_PAUSES:
                try:
                    os.replace(temporary, self._store)
                    break
                except PermissionError:
                    if pause is None:
                        raise
                    time.sleep(pause)
        except OSError as problem:
            print(f"Warning: the remembered settings could not be written to {self._store} ({problem}); "
                  "they are kept until the app restarts.", file=sys.stderr)

    def remembered(self, sid: str) -> Settings | None:
        """The latest settings of session ``sid`` (running or gone); None for an ID never used."""
        with self._lock:
            return self._remembered.get(sid)

    # -- the rules about pages -------------------------------------------

    def _live(self, page: str | None, seen: float, now: float, grace: float = HOST_GRACE_S) -> bool:
        """Whether a page counts as there: connected, or heard from within ``grace``."""
        if page is None:
            return False
        return now - seen < grace or self._connected(page) is True

    def _host_live(self, session: Session, now: float) -> bool:
        return self._live(session.host, session.host_seen, now, HOST_AWAY_S if session.host_away else HOST_GRACE_S)

    def _host_gone(self, session: Session, now: float) -> bool:
        """Whether the host's own page has closed, for the holder of the token, who need not wait out the grace.

        So a host's page that is reloaded is the host again at once, though its
        old page checked in a moment ago. Where connections cannot be told,
        the grace applies to the token's holder too.
        """
        if session.host is None:
            return True
        connected = self._connected(session.host)
        if connected is None:
            return now - session.host_seen >= HOST_GRACE_S
        return not connected

    def _viewers_live(self, session: Session, now: float) -> int:
        return sum(1 for page, seen in session.viewers.items() if self._live(page, seen, now))

    def _present(self, page: str, seen: float, now: float) -> bool:
        """Whether a page is open now: connected; heard from within HOST_GRACE_S only where connections cannot be told.

        Stricter than ``_live``: a page closed a moment ago (a reload) is not open.
        """
        connected = self._connected(page)
        return connected if connected is not None else now - seen < HOST_GRACE_S

    def _make_host(self, session: Session, page: str, now: float, token: str | None = None, mode: str | None = None,
                   tab: str | None = None) -> None:
        """``page`` (of tab ``tab``) hosts ``session`` from now; a new token unless the page brought the session's own.

        The page's way of showing the times (``mode``, None for a page that has
        none yet) becomes the host's, and every other page takes it at its next
        check-in (``host_epoch``): Terry, 2026-11-01, "when the host connects".
        """
        session.host = page
        session.host_tab = tab
        session.host_seen = now
        session.host_away = False
        if token is None:
            session.token = _new_token()
            session.reign = _new_reign()
            session.commanded = now
        else:
            session.token = token
        session.viewers.pop(page, None)
        session.buzz_until = 0.0  # a page that has just become the host holds no Buzzer
        if mode in MODES:
            session.host_mode = mode
        session.host_epoch += 1
        session.version += 1
        self._remember(session)

    def _expire(self, now: float) -> None:
        """Remove the sessions nobody has had open for EXPIRE_AFTER_S, and the viewers' pages long gone."""
        for sid, session in list(self._sessions.items()):
            for page, seen in list(session.viewers.items()):
                if now - seen > FORGET_PAGE_S and self._connected(page) is not True:
                    del session.viewers[page]
                    session.browsers.pop(page, None)
            attended = self._host_live(session, now) or self._viewers_live(session, now) > 0
            if not attended and now - session.attended > EXPIRE_AFTER_S:
                del self._sessions[sid]

    def _shown(self, session: Session, now: float) -> Shown:
        return Shown(
            elapsed=session.timer.elapsed(now),
            running=session.timer.running,
            limit=session.timer.limit,
            version=session.version,
            hosted=self._host_live(session, now),
            viewers=self._viewers_live(session, now),
            sizes=dict(session.sizes),
            host_mode=session.host_mode,
            host_epoch=session.host_epoch,
            colours=dict(session.colours),
            theme=session.theme,
            warning=session.warning,
            warning_colour=session.warning_colour,
            buzzing=now < session.buzz_until,
            away=session.host_away,
            now=now,
            reign=session.reign,
            applied=dict(session.applied),
        )

    # -- what pages do ------------------------------------------------------

    def exists(self, sid: str) -> bool:
        with self._lock:
            return sid in self._sessions

    def create(self, sid: str | None, page: str, browser: str | None = None, mode: str | None = None,
               tab: str | None = None) -> tuple[str, str, str | None]:
        """Create New Session: ``sid``, or a random ID for None. Returns the ID, the host's token and a notice (None for none).

        Refused when another page hosts a session of that ID. A session of the
        ID with no host connected is taken over as it is, its timers running
        on, so its viewers see nothing change (Terry's rule that a session
        survives its host's leaving); Reset starts it again. A session of an
        ID used before, gone since, starts from its latest settings (item 11),
        its way of showing the times included; a random ID is never one used
        before.
        """
        with self._lock:
            now = self._clock()
            self._expire(now)
            if sid is None:
                sid = ids.random_id(lambda candidate: candidate in self._sessions or candidate in self._remembered)
            session = self._sessions.get(sid)
            if session is None:
                session = Session(sid=sid, token=_new_token(), attended=now, commanded=now)
                before = self._remembered.get(sid)
                if before is not None:
                    session.apply(before)
                self._make_host(session, page, now, session.token, None if before is not None else mode, tab)
                self._sessions[sid] = session
                self._note_browser(session, page, browser)
                return sid, session.token, None if before is None else (
                    f"Session {sid} starts from its settings of last time: its Time Limit, Time Left Warning, "
                    "sizes, colours, and way of showing the times."
                )
            if session.host == page:
                return sid, session.token, None
            if self._host_live(session, now):
                raise Refused(f"Session {sid} already has a host. Please choose another session ID.")
            self._make_host(session, page, now, mode=mode, tab=tab)
            self._note_browser(session, page, browser)
            session.attended = now
            return sid, session.token, (
                f"Session {sid} was already running, without a host: you are now its host. "
                "Its timers are as they were; Reset starts them again."
            )

    @staticmethod
    def _note_browser(session: Session, page: str, browser: str | None) -> None:
        if browser:
            session.browsers[page] = browser

    def _attend(self, session: Session, page: str, token: str | None, now: float,
                browser: str | None, mode: str | None, tab: str | None, joining: bool) -> Checked:
        """``page`` has ``session`` open: its role, the host's if it brings the token and the host's page has closed.

        A page already showing the session (``joining`` False: a check-in) takes
        the role by the token only from its own tab's earlier page, or where
        the host's tab is not known (module docstring: two tabs of one browser).
        """
        session.attended = now
        self._note_browser(session, page, browser)
        if session.host == page:
            session.host_seen = now
            return Checked(HOST, self._shown(session, now), None)
        own_tab = joining or session.host_tab is None or tab == session.host_tab
        if token is not None and token == session.token and own_tab and self._host_gone(session, now):
            self._make_host(session, page, now, token, mode, tab)
            return Checked(HOST, self._shown(session, now), token)
        session.viewers[page] = now
        return Checked(VIEWER, self._shown(session, now), None)

    def join(self, sid: str, page: str, token: str | None, browser: str | None = None,
             mode: str | None = None, tab: str | None = None) -> Checked | None:
        """Connect to Session (or a window going back to one): None if there is no session ``sid`` (the page waits); otherwise this page's role.

        A page bringing the session's token hosts it, unless another page that
        is still connected hosts it; any other page views it.
        """
        with self._lock:
            now = self._clock()
            self._expire(now)
            session = self._sessions.get(sid)
            return None if session is None else self._attend(session, page, token, now, browser, mode, tab, True)

    def check_in(self, sid: str, page: str, token: str | None, browser: str | None = None,
                 mode: str | None = None, tab: str | None = None) -> Checked | None:
        """A page showing session ``sid`` checks in (once a second): its role now, and what it shows. None if the session is gone.

        A viewer of the host's own tab (the host's page reloaded) bringing the
        session's token becomes its host here once the host's old page has
        closed, as ``join`` would have made it: so the token's holder is never
        left waiting behind its own old page. A viewer of another tab is not.
        """
        with self._lock:
            now = self._clock()
            session = self._sessions.get(sid)
            return None if session is None else self._attend(session, page, token, now, browser, mode, tab, False)

    def candidates(self, sids: list[str], page: str, browser: str | None,
                   tokens: dict[str, str]) -> list[tuple[str, bool]]:
        """The sessions of ``sids`` (a browser's recent ones) that a new page of that browser could go back to, in their order.

        Each running session not open in another page of the same browser,
        with whether the page would host it (it brings the session's token, and
        the host's page has closed). ``web`` reconnects a new window by itself
        only where this leaves no doubt.
        """
        with self._lock:
            now = self._clock()
            self._expire(now)
            found = []
            for sid in sids:
                session = self._sessions.get(sid)
                if session is None:
                    continue
                pages = dict(session.viewers)
                if session.host is not None:
                    pages[session.host] = session.host_seen
                open_here = browser is not None and any(
                    other != page and session.browsers.get(other) == browser and self._present(other, seen, now)
                    for other, seen in pages.items()
                )
                if not open_here:
                    token = tokens.get(sid)
                    found.append((sid, token is not None and token == session.token and self._host_gone(session, now)))
            return found

    def assume_host(self, sid: str, page: str, mode: str | None = None, tab: str | None = None) -> str:
        """Yes to "Assume Host Role?": this page hosts ``sid`` from now, with a new token, which is returned.

        Refused if the session has gone, or if a host has connected meanwhile
        (two viewers who both say Yes: the first is the host).
        """
        with self._lock:
            now = self._clock()
            session = self._sessions.get(sid)
            if session is None:
                raise Refused(f"Session {sid} has ended.")
            if session.host == page:
                return session.token
            if self._host_live(session, now):
                raise Refused(f"Someone else is now the host of session {sid}.")
            self._make_host(session, page, now, mode=mode, tab=tab)
            session.attended = now
            return session.token

    def leave(self, sid: str, page: str) -> None:
        """Leave Session: the page is no longer the host or a viewer. A host's session runs on without one.

        A host who leaves gives up the role for good (Terry, 2026-12-18): the
        session gets a new token, so no copy of the old one, in a cookie or in
        another tab's memory, makes anyone its host by itself again. Coming
        back, the old host is a viewer offered Assume Host Role like any other.
        """
        with self._lock:
            session = self._sessions.get(sid)
            if session is None:
                return
            session.viewers.pop(page, None)
            session.browsers.pop(page, None)
            if session.host == page:
                session.host = None
                session.token = _new_token()
                session.reign = _new_reign()
                session.buzz_until = 0.0
                session.version += 1

    def control(self, sid: str, page: str, action: str, value: float | None = None) -> None:
        """The host's buttons, Time Limit and Time Left Warning: "start", "stop", "reset", "limit" or "warning" (the last two with ``value``).

        Refused for a page that does not host ``sid``. The warning is read as
        the limit is, minutes to a tenth (``timer.limit_minutes``).
        """
        with self._lock:
            now = self._clock()
            session = self._host_session(sid, page)
            self._act(session, action, value, now)
            session.host_seen = now
            session.attended = now

    def commands(self, sid: str, page: str, queue: object, kept: object) -> None:
        """The host's commands as its page keeps them until they are confirmed: each applied once, in order, as of when it was given.

        Terry, 2026-12-22: the host's controls go on working while its page is
        cut off, and a Stop counts from the moment it was pressed. The page
        numbers its commands from 1 in a ``queue`` of its own (a random id)
        and sends all it keeps, again and again, until ``Shown.applied`` says
        that they are done, so what comes twice is passed over. ``kept``: a
        list of {"n", "action", "value", "when"}, "when" by this registry's
        clock as the page reckons it (``Shown.now``). It is taken no later than
        now, and no earlier than the timer's last command, so that no timer is
        ever moved to before it was started.

        Refused for a page that does not host ``sid``; ValueError, with nothing
        applied, for anything malformed, since it comes from a browser.
        """
        if not isinstance(queue, str) or not 0 < len(queue) <= 64:
            raise ValueError("no queue named")
        commands = self._read_commands(kept)
        with self._lock:
            now = self._clock()
            session = self._host_session(sid, page)
            last = session.applied.pop(queue, 0)  # and put back as the latest
            for number, action, value, when in commands:
                if number > last:
                    last = number
                    self._act(session, action, value, min(now, max(when, session.commanded)))
            session.applied[queue] = last
            while len(session.applied) > QUEUES_MOST:
                del session.applied[next(iter(session.applied))]
            session.host_seen = now
            session.attended = now

    @staticmethod
    def _read_commands(kept: object) -> list[tuple[int, str, object, float]]:
        """What a page sent as its commands, checked, in the order of their numbers."""
        if not isinstance(kept, list) or len(kept) > COMMANDS_MOST:
            raise ValueError("not a list of commands")
        commands = []
        for one in kept:
            if not isinstance(one, dict) or one.get("action") not in COMMANDS:
                raise ValueError(f"not a command: {one!r}")
            try:
                number, when = int(one["n"]), float(one["when"])
            except (KeyError, TypeError, ValueError, OverflowError):
                raise ValueError(f"not a command: {one!r}") from None
            if not math.isfinite(when):
                raise ValueError(f"not a command: {one!r}")
            commands.append((number, one["action"], one.get("value"), when))
        return sorted(commands, key=lambda command: command[0])

    def _act(self, session: Session, action: str, value: object, at: float) -> None:
        """One of COMMANDS, taking effect at ``at``."""
        timer = session.timer
        if action == "start":
            changed = timer.start(at)
        elif action == "stop":
            changed = timer.stop(at)
        elif action == "reset":
            changed = timer.reset(at)
        elif action == "limit":
            changed = timer.set_limit(value)
        elif action == "warning":
            warning = limit_minutes(value)
            changed = warning != session.warning
            session.warning = warning
        else:
            raise ValueError(f"no such action: {action!r}")
        if action in ("start", "stop", "reset"):
            session.commanded = at
        if changed:
            session.version += 1
            if action in ("limit", "warning"):
                self._remember(session)

    def buzz(self, sid: str, page: str, on: bool) -> None:
        """The host's Buzzer held (``on``) or let go. Refused for a page that does not host ``sid``.

        Held, it stops by itself BUZZ_HOLD_S after the last word that it is
        held, which the host's page sends again while it is. Every page is told
        when it starts or stops (a new version); a stop by itself changes no
        version, so the pages take it from each check-in (``web``).
        """
        with self._lock:
            now = self._clock()
            session = self._host_session(sid, page)
            was = now < session.buzz_until
            session.buzz_until = now + BUZZ_HOLD_S if on else 0.0
            session.host_seen = now
            session.attended = now
            if was != bool(on):
                session.version += 1

    def away(self, sid: str, page: str, away: bool) -> None:
        """The host's page hidden (``away``), on a phone in another app, or shown again. Refused for a page that does not host ``sid``.

        Hidden, it counts as there for HOST_AWAY_S after its last word rather
        than HOST_GRACE_S. No page shows it, so it is no new version.
        """
        with self._lock:
            now = self._clock()
            session = self._host_session(sid, page)
            session.host_away = bool(away)
            session.host_seen = now
            session.attended = now

    def set_size(self, sid: str, page: str, timer: str, percent: object) -> None:
        """The host's slider beside a timer: its size for every page, in percent. Refused for a page that does not host ``sid``.

        What the browser sends is checked here: a timer of SIZED, and a number
        taken to the slider's step within SIZE_MIN to SIZE_MAX.
        """
        if timer not in SIZED:
            raise ValueError(f"no such timer: {timer!r}")
        try:
            number = float(percent)  # type: ignore[arg-type]
        except (TypeError, ValueError):
            raise ValueError(f"not a size: {percent!r}") from None
        if number != number or number in (float("inf"), float("-inf")):
            raise ValueError(f"not a size: {percent!r}")
        size = min(SIZE_MAX, max(SIZE_MIN, round(number / SIZE_STEP) * SIZE_STEP))
        with self._lock:
            session = self._host_session(sid, page)
            if session.sizes[timer] != size:
                session.sizes[timer] = size
                session.version += 1
                self._remember(session)

    def set_colour(self, sid: str, page: str, timer: str, colour: object) -> None:
        """A colour button beside the host's slider: ``timer``'s figures' colour for every page, by Terry's rule for black and white (``colours.choose``).

        Refused for a page that does not host ``sid``; ValueError for a timer
        or colour not known. A warning colour that the change rules out (now
        a timer's colour, or the default) goes back to AUTO.
        """
        if timer not in SIZED or not isinstance(colour, str):
            raise ValueError(f"not a timer's colour: {timer!r}, {colour!r}")
        with self._lock:
            session = self._host_session(sid, page)
            after, theme = choose(session.colours, session.theme, timer, colour)
            if (after, theme) == (session.colours, session.theme):
                return
            session.colours, session.theme = after, theme
            if session.warning_colour not in {name for name, _ in warning_choices(after)}:
                session.warning_colour = AUTO
            session.version += 1
            self._remember(session)

    def set_warning_colour(self, sid: str, page: str, choice: object) -> None:
        """A colour button beside the Time Left Warning: AUTO (Terry's rule) or one of the four others shown (``colours.warning_choices``).

        Refused for a page that does not host ``sid``; ValueError for a choice
        that is not one of them now.
        """
        with self._lock:
            session = self._host_session(sid, page)
            shown = {AUTO} | {name for name, _ in warning_choices(session.colours)}
            if choice not in shown or choice not in WARNING_CANDIDATES and choice != AUTO:
                raise ValueError(f"not a warning colour now: {choice!r}")
            if session.warning_colour != choice:
                session.warning_colour = choice
                session.version += 1
                self._remember(session)

    def set_host_mode(self, sid: str, page: str, mode: str) -> None:
        """The host's page has changed its way of showing the times: the default for pages that open from now on.

        Pages already open keep their own until a host next connects. Nothing
        is done for a page that does not host ``sid`` (it is only a viewer's
        own choice) or for a mode not in MODES.
        """
        with self._lock:
            session = self._sessions.get(sid)
            if session is not None and session.host == page and mode in MODES and session.host_mode != mode:
                session.host_mode = mode
                self._remember(session)

    def _host_session(self, sid: str, page: str) -> Session:
        session = self._sessions.get(sid)
        if session is None:
            raise Refused(f"Session {sid} has ended.")
        if session.host != page:
            raise Refused(f"You are no longer the host of session {sid}.")
        return session

    def shown(self, sid: str) -> Shown | None:
        """What session ``sid`` shows now; None if it has gone."""
        with self._lock:
            session = self._sessions.get(sid)
            return None if session is None else self._shown(session, self._clock())


REGISTRY = Registry(store=REMEMBER_FILE)
"""The app's sessions, their settings kept in REMEMBER_FILE. ``web`` gives it the way to ask whether a page is connected (``Registry.set_connected``)."""
