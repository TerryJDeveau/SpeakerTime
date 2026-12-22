"""Checks a page whose connection to the server is cut: the host's commands are kept and applied as of the press, and nobody sees Streamlit's own notices.

Terry, 2026-12-22, after a venue's WiFi failed: the host's Start, Stop, Reset,
Time Limit and Time Left Warning go on working while the host is cut off, and
every clock ends where it would have been with a good connection.

Each page reaches the server through a relay of its own (Relay), which cuts it
in either of two ways: "off", every connection closed and new ones refused, as
when WiFi is switched off; "stall", nothing closed and nothing carried, as on
an overloaded network, where a page does not know that it is cut off.

    python tools/verify_connection.py --chrome [--only short,stall]

Every case has a process, a server and a browser of its own, and they run side
by side, so all of them take about as long as the longest one.
"""

from __future__ import annotations

import argparse
import os
import re
import select
import socket
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

from playwright.sync_api import Error, Page, sync_playwright

from verify_browser import FAILURES, ROOT, button, clock, free_port, id_box, limit_box, mode_of, ok

FORGOTTEN_S = 5
"""How long the checks' server remembers a page that has dropped (Streamlit's own is 120 s): a longer cut loses the page's state there."""

LINE_AFTER_S = 10
"""How long the host is cut off before its page says so."""

RETURN_S = 30
"""The longest a page may take to come back: Streamlit's own wait before it tries again, up to 4 s, and the page laid out afresh, on a busy machine."""

NOT_CONNECTED = "Not connected. Your changes will be sent when the connection returns."


class Relay:
    """A port of its own that carries bytes to the server and back, until told not to."""

    def __init__(self, server_port: int) -> None:
        self.server_port = server_port
        self.mode = "open"
        self.port = free_port()
        self.pairs: list[tuple[socket.socket, socket.socket]] = []
        self.lock = threading.Lock()
        self.closed = False
        self._listen()
        threading.Thread(target=self._accept, daemon=True).start()

    @property
    def url(self) -> str:
        return f"http://localhost:{self.port}/"

    def _listen(self) -> None:
        listener = socket.socket()
        listener.bind(("127.0.0.1", self.port))
        listener.listen(64)
        listener.settimeout(0.2)
        self.listener = listener

    def _accept(self) -> None:
        while not self.closed:
            if self.mode == "off":
                time.sleep(0.05)
                continue
            try:
                near, _ = self.listener.accept()
                far = socket.create_connection(("127.0.0.1", self.server_port), timeout=5)
            except OSError:
                time.sleep(0.02)
                continue
            near.settimeout(None)
            far.settimeout(None)
            with self.lock:
                self.pairs.append((near, far))
            threading.Thread(target=self._carry, args=(near, far), daemon=True).start()

    def _carry(self, near: socket.socket, far: socket.socket) -> None:
        try:
            while True:
                if self.mode == "stall":
                    time.sleep(0.05)
                    continue
                for ready in select.select([near, far], [], [], 0.2)[0]:
                    if self.mode == "stall":
                        break
                    data = ready.recv(65536)
                    if not data:
                        return
                    (far if ready is near else near).sendall(data)
        except (OSError, ValueError):
            return
        finally:
            near.close()
            far.close()

    def cut(self, how: str) -> None:
        self.mode = how
        if how == "off":
            self.listener.close()
            with self.lock:
                pairs, self.pairs = self.pairs, []
            for pair in pairs:
                for end in pair:
                    try:
                        end.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass

    def restore(self) -> None:
        if self.mode == "off":
            self._listen()
        self.mode = "open"

    def close(self) -> None:
        self.closed = True
        self.cut("off")


def start_server() -> tuple[subprocess.Popen, int]:
    port = free_port()
    env = dict(os.environ, SPEAKERTIME_REMEMBER=str(Path(tempfile.mkdtemp()) / "remembered.json"))
    server = subprocess.Popen(
        [sys.executable, "-m", "streamlit", "run", "streamlit_app.py", "--server.port", str(port), "--server.headless", "true",
         "--server.disconnectedSessionTTL", str(FORGOTTEN_S)],
        cwd=ROOT, env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
    )
    for _ in range(120):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                break
        except OSError:
            time.sleep(0.25)
    return server, port


class Case:
    """A browser, and pages each with a relay of its own."""

    def __init__(self, playwright, launch: dict, server_port: int) -> None:
        self.port = server_port
        self.browser = playwright.chromium.launch(**launch)
        self.relays: list[Relay] = []
        self.errors: list[str] = []

    def page(self, sid: str, create: bool) -> tuple[Page, Relay]:
        relay = Relay(self.port)
        self.relays.append(relay)
        page = self.browser.new_context(viewport={"width": 800, "height": 1300}).new_page()
        page.on("pageerror", lambda error: self.errors.append(str(error)))
        page.goto(relay.url)
        id_box(page).wait_for(timeout=30000)
        page.wait_for_timeout(1000)
        id_box(page).fill(sid)
        button(page, "Create New Session" if create else "Connect to Session").click()
        page.get_by_text("You are the host." if create else "You are viewing it.").wait_for(timeout=15000)
        page.wait_for_timeout(1000)
        return page, relay

    def close(self) -> None:
        self.browser.close()
        for relay in self.relays:
            relay.close()


def seconds(text: str) -> int:
    total = 0
    for part in text.replace("\u2212", "-").split(":"):
        total = total * 60 + int(part)
    return total


def figures(page: Page) -> dict:
    """The clock's texts, waited for where the page is just being laid out again."""
    end = time.monotonic() + 10
    while True:
        found = clock(page)
        if found is not None or time.monotonic() > end:
            return found or {"elapsed": "0", "remaining": "0", "limit": "no clock on the page"}
        page.wait_for_timeout(100)


def elapsed(page: Page) -> int:
    return seconds(figures(page)["elapsed"])


def press(page: Page, name: str) -> bool:
    """A click, or False where the button will not take one (greyed)."""
    try:
        button(page, name).click(timeout=1200)
        return True
    except Error:
        return False


def enter_limit(page: Page, text: str) -> bool:
    try:
        limit_box(page).fill(text, timeout=1200)
        limit_box(page).press("Enter", timeout=1200)
        return True
    except Error:
        return False


def running(page: Page) -> bool:
    first = elapsed(page)
    page.wait_for_timeout(1300)
    return elapsed(page) != first


def notices(page: Page) -> list[str]:
    """Streamlit's own signs of a lost connection that can be seen on the page."""
    seen = []
    for name in ("stConnectionStatus", "stDialog"):
        found = page.locator(f'[data-testid="{name}"]')
        if any(found.nth(i).is_visible() for i in range(found.count())):
            seen.append(name)
    if page.get_by_text("Connection error").filter(visible=True).count():
        seen.append("Connection error")
    return seen


def greyed(page: Page) -> list[str]:
    """What looks greyed on the page, among what a lost connection greys: the boxes' labels, by their colour."""
    return page.evaluate("""() => [...document.querySelectorAll('.st-key-limit_box, .st-key-warn_box')]
      .flatMap((box) => [...box.querySelectorAll('label, label p')].map((e) => getComputedStyle(e).color + ' ' + e.textContent.trim()))
      .filter((text) => /rgba\\(.*0\\.\\d+\\)/.test(text))""")


def line(page: Page) -> str:
    """The line that tells who is connected."""
    text = page.locator('[data-testid="stMain"]').inner_text()
    found = re.search(r"^(\d+ viewers? connected\.|The host .*connected\.|Not connected\..*|This session has no host connected\..*)$", text, re.M)
    return found.group(1) if found else ""


def until(read, wanted, limit_s: float) -> bool:
    end = time.monotonic() + limit_s
    while time.monotonic() < end:
        try:
            if wanted(read()):
                return True
        except (Error, TypeError):  # TypeError: the clock not on the page for a moment
            pass
        time.sleep(0.1)
    return False


def started(case: Case, sid: str) -> tuple[Page, Relay, Page]:
    """A host and a watching viewer, the limit 40 and the clock running."""
    host, relay = case.page(sid, True)
    watcher, _ = case.page(sid, False)
    enter_limit(host, "40")
    host.wait_for_timeout(1000)
    press(host, "Start")
    host.wait_for_timeout(2500)
    return host, relay, watcher


def short(case: Case) -> None:
    """WiFi off on the host: Stop and a new Time Limit kept, the red line after 10 s, all of it applied on the return."""
    host, relay, watcher = started(case, "SHORT")
    ok("short: the clock runs on both pages", running(host) and running(watcher))
    relay.cut("off")
    cut_at = time.monotonic()
    host.wait_for_timeout(2500)
    ok("short: cut off, Stop is not greyed", button(host, "Stop").is_enabled())
    at_press = elapsed(host)
    took = press(host, "Stop")
    ok("short: Stop can be pressed", took)
    host.wait_for_timeout(300)
    ok("short: the host's own clock stops at once", not running(host))
    ok("short: Restart can now be pressed and Stop is greyed", button(host, "Restart").is_enabled() and not button(host, "Stop").is_enabled())
    ok("short: the Time Limit box takes 41, shown at once", enter_limit(host, "41") and until(lambda: figures(host)["limit"], lambda v: v == "41:00", 1), figures(host)["limit"])
    ok("short: before 10 s, no red line", NOT_CONNECTED not in line(host), line(host))
    seen: set[str] = set()
    while time.monotonic() - cut_at < LINE_AFTER_S + 4:
        seen.update(notices(host))
        host.wait_for_timeout(200)
    ok("short: none of Streamlit's own notices", not seen, sorted(seen))
    ok("short: the red line after about 10 s", line(host) == NOT_CONNECTED, line(host))
    if line(host) == NOT_CONNECTED:
        look = host.get_by_text(NOT_CONNECTED).evaluate("(e) => { const s = getComputedStyle(e); return [s.color, s.fontWeight]; }")
        faint = host.get_by_text(NOT_CONNECTED).evaluate("(e) => { let o = 1; for (; e; e = e.parentElement) o *= Number(getComputedStyle(e).opacity); return o; }")
        ok("short: it is bold and bright red, not faded", look[0] == "rgb(255, 0, 0)" and int(look[1]) >= 700 and faint == 1, look + [faint])
    ok("short: the boxes' labels are not greyed", not greyed(host), greyed(host))
    ok("short: the viewer's clock runs on meanwhile", running(watcher))
    relay.restore()
    back = until(lambda: line(host), lambda v: v == "1 viewer connected.", RETURN_S)
    ok("short: the line goes back by itself", back, line(host))
    ok("short: the new Time Limit reached the viewer", until(lambda: figures(watcher)["limit"], lambda v: v == "41:00", 5), figures(watcher)["limit"])
    watcher.wait_for_timeout(1500)
    ok("short: the Stop reached the viewer", not running(watcher))
    ok("short: every clock stands where Stop was pressed", abs(elapsed(watcher) - at_press) <= 1 and elapsed(host) == elapsed(watcher),
       [at_press, elapsed(host), elapsed(watcher)])
    press(host, "Restart")
    ok("short: Restart works as before afterwards", until(lambda: running(watcher), bool, 5))


def stall(case: Case) -> None:
    """A network that carries nothing, without a word: Stop, then Restart 3 s later, both as of their presses."""
    host, relay, watcher = started(case, "STALL")
    relay.cut("stall")
    host.wait_for_timeout(800)
    stopped = press(host, "Stop")
    at_stop, stop_at = elapsed(host), time.monotonic()
    host.wait_for_timeout(400)
    ok("stall: Stop acts on the host's clock at once", stopped and not running(host))
    while time.monotonic() - stop_at < 3:
        host.wait_for_timeout(50)
    restarted = press(host, "Restart")
    start_at = time.monotonic()
    host.wait_for_timeout(500)
    ok("stall: and so does Restart", restarted and running(host))
    host.wait_for_timeout(8000)
    ok("stall: the red line, though the page was told nothing", line(host) == NOT_CONNECTED, line(host))
    ok("stall: none of Streamlit's own notices", not notices(host), notices(host))
    relay.restore()
    until(lambda: line(host), lambda v: v == "1 viewer connected.", RETURN_S)
    watcher.wait_for_timeout(2500)
    want = at_stop + (time.monotonic() - start_at)
    got = elapsed(watcher)
    ok("stall: the viewer's clock left out the time stopped, and only that", abs(got - want) <= 1.6 and running(watcher), [round(want, 1), got])
    ok("stall: the host's agrees", abs(elapsed(host) - elapsed(watcher)) <= 1, [elapsed(host), elapsed(watcher)])


def forgotten(case: Case) -> None:
    """Cut off for longer than the server remembers the page: host again by itself, and the kept commands still applied."""
    host, relay, watcher = started(case, "FORGOT")
    relay.cut("off")
    host.wait_for_timeout(1500)
    at_press = elapsed(host)
    press(host, "Stop")
    enter_limit(host, "41")
    host.locator('.st-key-limit_box [data-testid="stNumberInputStepUp"]').click(timeout=1200)
    ok("forgotten: the box's + works while cut off", figures(host)["limit"] == "42:00", figures(host)["limit"])
    host.wait_for_timeout((LINE_AFTER_S + FORGOTTEN_S + 3) * 1000)
    offered = line(watcher)
    ok("forgotten: the viewer is offered the role after 10 s, as before", offered.startswith("This session has no host connected."), offered)
    relay.restore()
    ok("forgotten: the host again by itself", until(lambda: line(host), lambda v: v == "1 viewer connected.", RETURN_S), line(host))
    host.wait_for_timeout(3500)
    ok("forgotten: nothing said of it", host.locator('[data-testid="stAlert"]').count() == 0)
    ok("forgotten: the Stop as of its press", abs(elapsed(watcher) - at_press) <= 1 and not running(watcher), [at_press, elapsed(watcher)])
    ok("forgotten: the Time Limit too, in the box as well",
       (figures(watcher)["limit"], limit_box(host).input_value()) == ("42:00", "42.0"), [figures(watcher)["limit"], limit_box(host).input_value()])


def speaker(case: Case) -> None:
    """The speaker's page cut off: nothing of it to be seen, and the host's commands taken on the return."""
    host, _, watcher = started(case, "SPEAKER")
    podium, relay = case.page("SPEAKER", False)
    for page in (podium, watcher):
        page.get_by_role("button", name="MMM.M").click()
    relay.cut("off")
    press(host, "Stop")
    seen: set[str] = set()
    grey = False
    end = time.monotonic() + 12
    while time.monotonic() < end:
        seen.update(notices(podium))
        grey = grey or not button(podium, "Leave Session").is_enabled()
        podium.wait_for_timeout(200)
    ok("speaker: none of Streamlit's own notices", not seen, sorted(seen))
    ok("speaker: no button greyed", not grey)
    ok("speaker: no red line, which is the host's alone", NOT_CONNECTED not in podium.locator('[data-testid="stMain"]').inner_text())
    relay.restore()
    runs = "() => window.speakerTime.base.running"
    ok("speaker: the Stop taken on the return", until(lambda: podium.evaluate(runs), lambda v: v is False, RETURN_S), [podium.evaluate(runs), watcher.evaluate(runs)])
    podium.wait_for_timeout(1500)
    ok("speaker: the same figures as the other viewer's", figures(podium)["elapsed"] == figures(watcher)["elapsed"], [figures(podium)["elapsed"], figures(watcher)["elapsed"]])
    ok("speaker: its own MMM.M kept, and nothing said", mode_of(podium) == "minutes" and podium.locator('[data-testid="stAlert"]').count() == 0, mode_of(podium))


def viewers(case: Case) -> None:
    """How many others are connected, on each viewer's page (Terry, 2026-12-22); and a viewer who leaves while cut off."""
    _, _, watcher = started(case, "VIEWERS")
    ok("viewers: the only viewer reads as before", line(watcher) == "The host is connected.", line(watcher))
    podium, relay = case.page("VIEWERS", False)
    third, _ = case.page("VIEWERS", False)
    ok("viewers: with 2 others, the count on each viewer's page",
       until(lambda: {line(p) for p in (watcher, podium, third)}, lambda v: v == {"The host and 2 other viewers are connected."}, 5), line(watcher))
    third.context.close()
    ok("viewers: one gone, the count follows", until(lambda: line(watcher), lambda v: v == "The host and 1 other viewer are connected.", 15), line(watcher))
    relay.cut("off")
    podium.wait_for_timeout(1500)
    press(podium, "Leave Session")
    relay.restore()
    ok("viewers: Leave Session pressed while cut off: left on the return",
       until(lambda: button(podium, "Connect to Session").count(), lambda v: v == 1, RETURN_S))


def asleep(case: Case) -> None:
    """A host's phone that sleeps while cut off, its page's clock stopped (performance.now(), as on Android and iOS): right again on waking, and a Stop too."""
    host, relay, watcher = started(case, "ASLEEP")
    relay.cut("off")
    host.wait_for_timeout(1000)
    host.evaluate("""() => { const real = performance.now.bind(performance), at = real(); let slept = null;
      performance.now = () => (slept === null ? at : real() - slept); window.wake = () => { slept = real() - at; }; }""")
    host.wait_for_timeout(6000)
    host.evaluate("() => window.wake()")
    host.wait_for_timeout(300)
    ok("asleep: on waking, still cut off, the clock is right", abs(elapsed(host) - elapsed(watcher)) <= 1, [elapsed(host), elapsed(watcher)])
    at_press = elapsed(watcher)
    press(host, "Stop")
    host.wait_for_timeout(3000)
    relay.restore()
    ok("asleep: the Stop taken on the return", until(lambda: watcher.evaluate("() => window.speakerTime.base.running"), lambda v: v is False, RETURN_S))
    watcher.wait_for_timeout(1500)
    ok("asleep: as of its press", abs(elapsed(watcher) - at_press) <= 1 and elapsed(host) == elapsed(watcher), [at_press, elapsed(watcher), elapsed(host)])


def taken(case: Case) -> None:
    """Someone else takes the host's role during the cut: the old host's kept commands are dropped."""
    host, relay, watcher = started(case, "TAKEN")
    relay.cut("off")
    host.wait_for_timeout(1500)
    press(host, "Stop")
    button(watcher, "Yes").wait_for(timeout=30000)
    button(watcher, "Yes").click()
    watcher.get_by_text("You are the host.").wait_for(timeout=10000)
    relay.restore()
    host.get_by_text("You are viewing it.").wait_for(timeout=RETURN_S * 1000)
    host.wait_for_timeout(3000)
    ok("taken: the old host's Stop is dropped, the clock runs on", running(watcher) and running(host))
    ok("taken: both pages agree", abs(elapsed(host) - elapsed(watcher)) <= 1, [elapsed(host), elapsed(watcher)])


CASES = {"short": short, "stall": stall, "forgotten": forgotten, "speaker": speaker, "viewers": viewers, "asleep": asleep, "taken": taken}


def run_case(name: str, launch: dict, server_port: int) -> None:
    with sync_playwright() as playwright:
        case = Case(playwright, launch, server_port)
        try:
            CASES[name](case)
            ok(f"{name}: no script errors", not case.errors, case.errors[:3])
        except Exception as error:  # a case that stops is a failure of its own, and the others go on
            ok(f"{name}: ran to its end", False, f"{type(error).__name__}: {str(error)[:300]}")
        finally:
            case.close()


def main() -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--chrome", action="store_true", help="use the installed Google Chrome")
    parser.add_argument("--only", help="these cases alone, with commas: " + ", ".join(CASES))
    args = parser.parse_args()
    launch: dict = {"headless": True}
    if args.chrome:
        launch["channel"] = "chrome"
    names = args.only.split(",") if args.only else list(CASES)
    if len(names) > 1:
        # Each case in a process of its own: in one, the browsers' drivers and the relays wait for each other, and pages come late.
        passed = [sys.executable, "-u", __file__] + (["--chrome"] if args.chrome else [])
        cases = [subprocess.Popen(passed + ["--only", name], stdout=subprocess.PIPE, stderr=subprocess.STDOUT, encoding="utf-8", errors="replace") for name in names]
        for name, case in zip(names, cases):
            said = case.communicate()[0]
            print("".join(text + "\n" for text in said.splitlines() if not text.startswith(("All passed", "FAILED:"))), end="")
            if case.returncode != 0:
                FAILURES.append(name)
    else:
        server, port = start_server()
        try:
            run_case(names[0], launch, port)
        finally:
            server.terminate()
            server.wait(timeout=10)
    print(f"FAILED: {'; '.join(FAILURES)}" if FAILURES else "All passed.")
    return 1 if FAILURES else 0


if __name__ == "__main__":
    sys.exit(main())
