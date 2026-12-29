"""Playing a film or an episode on Stremio straight from its link, in seconds and with no model working the screen:
with the household's Stremio account (stremio.py), the title is found in its library, a copy that starts soon chosen
from its add-ons' streams while the TV comes on, and that copy played from the beginning, in the background. Without
the account, or for a title that isn't in the library, it's looked up on IMDb by name (IMDb's ids are what Stremio's
add-ons go by). With no list of streams, its page is opened by link and the first stream chosen. It's playing only once
the box's media session says so. Any other app, or without the account a title it can't find, goes to the agent.

A title that isn't in the library goes to IMDb's public search suggestions, with no key; nothing else is sent there."""

import difflib
import re
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from voice_assistant.androidtv import LABELS, OPEN_WAIT_S, TV_RULES, AndroidTV, TvAgent, TvDevice, wait_for
from voice_assistant.home import DO, OFF, ON, OPEN, PLAY, PRESS, HomeError, Request

from .channels import ASK_WHICH, KAN, KESHET, RULES, Tuner, channel, only_news
from .film import PuttingOn
from .screen import ON as ON_STATE
from .screen import Screen
from .stremio import Item, Stream, Stremio, matches, player_link, ranked

STREMIO = "stremio"
SOUNDS_LIKE_IT = 0.75  # how alike an app's name as heard ("Streamio") and "stremio" have to be
IMDB_SUGGEST = "https://v3.sg.media-imdb.com/suggestion/{first}/{query}.json"
LOOKUP_TIMEOUT_S = 5.0
MOVIES, SERIES = ("movie", "tvMovie"), ("tvSeries", "tvMiniSeries")
LINK_SOUND_WAIT_S = 12.0  # a link's video starting, or being stopped at YouTube's "who's watching"
PROFILE_WAIT_S = 5.0  # YouTube settling once a profile is chosen
SMARTTUBE = "smarttube"  # a YouTube app for TVs, from its own releases: no ads, and no "who's watching"
SMARTTUBE_SOUND_WAIT_S = 45.0  # its first video, from cold: 25 to 37 s on a Fire TV Stick
SMARTTUBE_LIST_WAIT_S = 14.0  # a playlist's list coming up, its first video with the focus
STREAMS_WAIT_S = 2.5  # Stremio's stream list filling in once its page is up
PLAY_WAIT_S = 20.0  # the first stream starting to play
COPY_WAIT_S = 20.0  # a chosen copy starting to play: 4 to 5 s on a Fire TV Stick
READY_S = 2.0  # Stremio, in front, being ready for a link to a copy: it crashes on one that starts it
SETTLE_S = 3.0  # the app going to where it left off, if it does, once it plays
FROM_START_S = 30.0  # further in than this, it isn't playing from the beginning
PREPARE_WAIT_S = 20.0  # the add-ons listing their copies, and Stremio opening
WAKE_S = 2.0
SYNC_WAIT_S = 6.0  # the same, with more time to read from the account that the place was cleared
POSITION = re.compile(r"state=PlaybackState \{state=\d+, position=(\d+)")
EPISODE = re.compile(r"\s+s(\d+)\s*e(\d+)\s*$", re.IGNORECASE)
YEAR = re.compile(r"\s*\((\d{4})\)\s*$")
IMDB_ID = re.compile(r"tt\d+")
SHORT_LINK = re.compile(r"https?://youtu\.be/([\w-]+)")
# What the TV agent is told besides its own rules, for a title that goes to it on Stremio after all.
STREMIO_RULES = "In Stremio, choosing a title lists streams from its add-ons: choose the first one that plays."


def is_stremio(app: str) -> bool:
    """Whether an app's name, as heard, is Stremio's; no name is too, since this house watches there."""
    letters = re.sub(r"[^a-z]", "", app.lower())
    return not letters or difflib.SequenceMatcher(None, letters, STREMIO).ratio() >= SOUNDS_LIKE_IT


def watch_link(url: str) -> str:
    """YouTube on a Fire TV takes a youtu.be link and opens its home page, so a short link becomes the long kind."""
    found = SHORT_LINK.match(url)
    if not found:
        return url
    playlist = parse_qs(urlsplit(url).query).get("list")
    return f"https://www.youtube.com/watch?v={found[1]}" + (f"&list={quote(playlist[0])}" if playlist else "")


@dataclass
class Title:
    """What someone asked to play: "Ratatouille (2007)", "Wednesday S1E3"."""

    name: str
    year: int | None = None
    season: int | None = None
    episode: int | None = None

    @classmethod
    def parse(cls, text: str) -> Title:
        text, season, episode = text.strip(), None, None
        if found := EPISODE.search(text):
            season, episode, text = int(found[1]), int(found[2]), text[: found.start()]
        year = int(found[1]) if (found := YEAR.search(text)) else None
        return cls(YEAR.sub("", text).strip(), year, season, episode)


@dataclass
class Found:
    id: str  # IMDb's: tt0382932
    name: str
    year: int | None
    series: bool

    def said(self) -> str:
        return f"{self.name} ({self.year})" if self.year else self.name


class Catalog:
    """Titles by name, from IMDb's search suggestions."""

    def __init__(self, client: httpx.Client | None = None):
        self._http = client or httpx.Client(timeout=LOOKUP_TIMEOUT_S, follow_redirects=True)

    def imdb(self, title: Title) -> Found | None:
        """The best match on IMDb: its first suggestion of the right kind (a series, for an episode) and year."""
        query = title.name.lower()
        first = query[0] if query[:1].isalnum() else "x"
        response = self._http.get(IMDB_SUGGEST.format(first=first, query=quote(query)))
        response.raise_for_status()
        kinds = SERIES if title.season else MOVIES + SERIES
        for s in response.json().get("d", []):
            if IMDB_ID.fullmatch(str(s.get("id", ""))) and s.get("qid") in kinds and title.year in (None, s.get("y")):
                return Found(s["id"], s.get("l") or title.name, s.get("y"), s["qid"] in SERIES)
        return None


APP_NAMES = {**LABELS, KESHET: "12+", KAN: "Kan"}


class FireTv(TvDevice):
    """The household's Fire TV: the core Android TV device, with play going straight to Stremio, or to a live channel
    (channels.py)."""

    labels = APP_NAMES

    def __init__(
        self,
        name: str,
        box: AndroidTV,
        agent: TvAgent | None = None,
        catalog: Catalog | None = None,
        sleep: Callable[[float], None] = time.sleep,
        announce: Callable[[str], None] = print,
        screen: Screen | None = None,
        youtube: str = "youtube",
        stremio: Stremio | None = None,
    ):
        """`screen`: the TV and soundbar with it, if TARS is to turn them on for what needs the picture. `youtube`:
        the app that plays YouTube, "youtube" or "smarttube" (the YouTube app is used if it isn't installed).
        `stremio`: their account, for its library and streams."""
        super().__init__(name, box, agent, sleep=sleep, announce=announce)
        self.catalog = catalog or Catalog()
        self.screen = screen
        self.youtube = youtube
        self.stremio = stremio
        self.film = PuttingOn(announce)
        self.tuner = Tuner(box, announce, sleep, ready=lambda stopped: screen and screen.on(stopped))

    def rules(self) -> str:
        return f"{TV_RULES} {RULES}"

    def sounding(self) -> bool | None:
        """The TV says itself whether it's on, on another input too; the box's say when it doesn't answer."""
        said = self.screen.state() if self.screen else ""
        return said == ON_STATE if said else super().sounding()

    def under_way(self) -> tuple[str, float] | None:
        return self.film.working() or self.tuner.working() or super().under_way()

    def still(self, action: str, args: dict) -> str | None:
        live = channel(str(args.get("title") or "")) if action == PLAY else None
        return self.tuner.still(live) if live else super().still(action, args)

    def stop(self) -> None:
        super().stop()
        self.film.stop()
        self.tuner.stop()

    def words(self) -> list[str]:
        """The app and the library's titles, for speech to text to lean towards."""
        return ["Stremio", *self.stremio.names()] if self.stremio else []

    def power(self, on: bool) -> str | None:
        """The TV, soundbar and box on or off together, and how it went; None with no screen, for the usual way."""
        if self.screen is None:
            return None
        self.stop()
        try:
            changed = self.screen.on() if on else self.screen.off()
        except HomeError as e:
            return f"not confirmed: {e}"
        word = "on" if on else "off"
        return f"done: the TV is {word} (it says so itself)" if changed else f"done: the TV was already {word}"

    def call(self, action: str, args: dict, request: Request) -> str:
        if action in (ON, OFF) and (said := self.power(action == ON)):
            return said
        if self.screen and action in (OPEN, PLAY, DO) and not self._in_background(action, args):
            try:
                self.screen.on()
            except HomeError as e:
                return f"error: {e}"
        busy = self.film.working()
        if action == PLAY and self._plays_on_stremio(args):
            # Not stopped first, as the rest is: asked for again, it goes on.
            return self.play(str(args.get("title") or "").strip(), "")
        said = super().call(action, args, request)
        return f"{said}; and TARS stopped working on: {busy[0]}" if busy and action == PRESS else said

    def _in_background(self, action: str, args: dict) -> bool:
        """What's put on in a thread of its own, the TV turned on there too: a live channel, or a title on Stremio."""
        live = channel(str(args.get("title") or "")) or self._news(args)
        return action == PLAY and bool(live or self._plays_on_stremio(args))

    def _plays_on_stremio(self, args: dict) -> bool:
        title, app = str(args.get("title") or "").strip(), str(args.get("app") or "")
        if not title or channel(title) or self._news(args) or title.startswith(("https://", "http://")):
            return False
        return is_stremio(app) and bool(Title.parse(title).name)

    def _news(self, args: dict) -> bool:
        return only_news(str(args.get("title") or ""), str(args.get("app") or ""))

    def play(self, title: str, app: str) -> str:
        if live := channel(title):
            return self.tuner.start(live)
        if only_news(title, app):
            return ASK_WHICH
        if title.startswith(("https://", "http://")):
            return self._link(title, self._youtube_app(app or "youtube"))
        if not self._plays_on_stremio({"title": title, "app": app}):
            return super().play(title, app.strip().lower())
        wanted = Title.parse(title)
        found = self._in_library(wanted)
        if found is None:
            found = self._on_imdb(wanted)
        if isinstance(found, str):
            return found
        if found is None or (found.series and not wanted.season):
            self.stop()
            if self.screen:
                self.screen.on()
            return self._open_series(found) if found else super().play(title, STREMIO)
        what = found.said() + (f", season {wanted.season} episode {wanted.episode}" if wanted.season else "")
        kind = "series" if found.series else "movie"
        video = f"{found.id}:{wanted.season}:{wanted.episode}" if found.series else found.id
        if not self.film.working():
            self.stop()  # the agent, or a channel
        return self.film.start(what, lambda stopped: self._put_on(what, kind, found.id, video, stopped))

    def _on_imdb(self, wanted: Title) -> Found | str | None:
        """The title on IMDb. With the account, one whose name isn't what was heard isn't played: it's likelier one of
        the library's, misheard, and the model can tell which."""
        try:
            found = self.catalog.imdb(wanted)
        except (httpx.HTTPError, ValueError) as e:
            print(f"(tv: couldn't look up {wanted.name!r} on IMDb: {e!r})")
            found = None
        names = self.stremio.names() if self.stremio else []
        if not names or (found and (wanted.year or matches(wanted.name, [Item(found.id, found.name, "")]))):
            return found
        return (
            f"error: nothing was played: no title is clearly {wanted.name!r}, which may be misheard. The Stremio "
            f"library has: {', '.join(names)}. If it sounds like one of those, however roughly, play that one now, "
            "without asking; otherwise ask them to say the title again, or play it with its year if you know which "
            "title they mean"
        )

    def _open_series(self, found: Found) -> str:
        package = self.box.find_app(STREMIO)
        if not package:
            return f"error: Stremio isn't installed on the {self.name}"
        if not self.box.awake():
            self.box.wake()
            self._sleep(2.0)
        self.box.open_link(f"stremio:///detail/series/{found.id}", package)
        if wait_for(lambda: self.box.app() == package, OPEN_WAIT_S, self._sleep):
            return f"done: {found.said()} is open in Stremio; it's a series, so ask which season and episode"
        front = self.box.app() or "nothing"
        return f"not confirmed: asked Stremio to open {found.said()}, but {front} is in front of the {self.name}"

    def _put_on(self, what: str, kind: str, meta_id: str, video: str, stopped: threading.Event) -> str:
        """Plays it from the beginning: what to say aloud about it, "" if it simply plays. The copy is chosen while the
        TV comes on."""
        began = time.monotonic()
        chosen: list[Stream] = []

        def choose() -> None:
            chosen.extend(self._copy(kind, video))

        def make_ready() -> None:
            try:
                self._make_ready(meta_id, video)
            except HomeError as e:
                print(f"(tv: Stremio wasn't made ready while the TV came on: {e})")

        jobs = [threading.Thread(target=job, daemon=True) for job in (choose, make_ready)]
        if self.screen:
            self.screen.on(stopped, meanwhile=lambda: [job.start() for job in jobs])
        else:
            for job in jobs:
                job.start()
        screen_s = time.monotonic() - began
        for job in jobs:
            job.join(PREPARE_WAIT_S)
        package = self.box.find_app(STREMIO)
        if not package:
            raise HomeError("Stremio isn't installed on it")
        ready_s = time.monotonic() - began
        print(f"(tv: the TV was on after {screen_s:.1f} s, Stremio and a copy ready after {ready_s:.1f} s)")

        def first_stream() -> None:
            self.box.open_link(f"stremio:///detail/{kind}/{meta_id}/{video}", package)
            self._sleep(STREAMS_WAIT_S)
            if not stopped.is_set():
                self.box.press("select")

        ways = [(first_stream, PLAY_WAIT_S)]
        for copy in chosen[:1]:
            size = f"{copy.gb:.1f} GB" if copy.gb is not None else "size unknown"
            print(f"(tv: the copy chosen of {what}: {copy.height or 'unknown'}p, {size})")
            link = player_link(copy, kind, meta_id, video)
            ways.insert(0, (partial(self.box.open_link, link, package), COPY_WAIT_S))
        for start, wait_s in ways:
            if stopped.is_set():
                return ""
            plays, at = self._from_start(start, wait_s, meta_id, video, package, stopped)
            if plays:
                return f"{what} is on, but it started {at / 60:.0f} minutes in." if at > FROM_START_S else ""
            if not stopped.is_set():
                print(f"(tv: that didn't start; {self.box.app() or 'nothing'} is in front)")
        return f"I opened {what} on Stremio, but it isn't playing."

    def _make_ready(self, meta_id: str, video: str, ready_s: float = READY_S) -> None:
        """Stremio open, with nothing of its own playing and nowhere to go on from in this title. It's closed first if
        it has a film on or there was a place to clear, so that it reads the account again: it goes on from the place
        it knows, whatever its link says."""
        if not self.box.awake():
            self.box.wake()
            self._sleep(WAKE_S)
        package = self.box.find_app(STREMIO)
        if not package:
            return
        if any(p == package and state not in ("nothing", "stopped") for p, state, _ in self.box.media()):
            self.box.force_stop(package)
        if self._forget_place(meta_id, video):
            self.box.force_stop(package)
        if self.box.app() == package:
            return
        self.box.open(package)
        wait_for(lambda: self.box.app() == package, OPEN_WAIT_S, self._sleep)
        self._sleep(ready_s)

    def _from_start(
        self, start: Callable[[], None], wait_s: float, meta_id: str, video: str, package: str, stopped: threading.Event
    ) -> tuple[bool, float]:
        """Starts it, Stremio being ready: whether it plays, and from how far in, in seconds. If it goes on from where
        they left off all the same, that's cleared and it's started once more, Stremio given longer to read it."""
        at = 0.0
        for again in (False, True):
            if again:
                self._make_ready(meta_id, video, SYNC_WAIT_S)
            elif self.box.app() != package:  # the TV coming on may have put its home screen in front, or it crashed
                self.box.open(package)
                self._sleep(READY_S)
            if stopped.is_set():
                return False, 0.0
            began = time.monotonic()
            start()
            over = lambda: self._playing(package) or self.box.app() != package  # a link it can't take crashes it
            if not wait_for(over, wait_s, self._sleep, stopped) or not self._playing(package):
                return False, 0.0
            took = time.monotonic() - began
            self._sleep(SETTLE_S)
            at = self._position(package) or 0.0
            print(f"(tv: it played {took:.1f} s after it was opened, from {at:.0f} s in)")
            if at <= FROM_START_S or not self.stremio:
                break
        return True, at

    def _forget_place(self, meta_id: str, video: str) -> bool:
        if self.stremio is None:
            return False
        try:
            if self.stremio.forget_place(meta_id, video):
                print("(tv: cleared where it was left off on Stremio)")
                return True
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            print(f"(tv: couldn't clear where it was left off on Stremio: {type(e).__name__}: {e})")
        return False

    def _in_library(self, wanted: Title) -> Found | str | None:
        """The title in their Stremio library; what to ask, if it could be several; None if it isn't there."""
        if self.stremio is None:
            return None
        try:
            items = self.stremio.library()
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            print(f"(tv: couldn't read the Stremio library: {type(e).__name__}: {e})")
            return None
        kinds = ("series",) if wanted.season else ("movie", "series")
        fits = matches(wanted.name, [i for i in items if i.type in kinds and IMDB_ID.fullmatch(i.id)])
        if len(fits) > 1 and wanted.year:
            return None  # the library has no years: IMDb tells them apart
        if len(fits) > 1:
            names = ", ".join(dict.fromkeys(i.name for i in fits[:5]))
            return f"error: nothing was played: {len(fits)} titles in the Stremio library fit ({names}); ask which"
        return self._found(fits[0]) if fits else None

    @staticmethod
    def _found(item: Item) -> Found:
        return Found(item.id, item.name, None, item.type == "series")

    def _copy(self, kind: str, video: str) -> list[Stream]:
        """The best copy their add-ons have; none without the account, or if they list none."""
        if self.stremio is None:
            return []
        try:
            return ranked(self.stremio.streams(kind, video), kind)[:1]
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            print(f"(tv: couldn't list Stremio's streams: {type(e).__name__}: {e})")
            return []

    def _position(self, package: str) -> float | None:
        """How far in the app's video is, in seconds, as its media session last said."""
        out = self.box.shell("dumpsys media_session", repeatable=True)
        for block in re.split(r"(?=^\s*package=)", out, flags=re.MULTILINE):
            if re.search(rf"package={re.escape(package)}\b", block) and (at := POSITION.search(block)):
                return int(at[1]) / 1000
        return None

    def _youtube_app(self, app: str) -> str:
        """YouTube, asked for by any name, is the app this house plays it in, when that's installed."""
        if app.strip().lower() in ("youtube", SMARTTUBE) and self.youtube == SMARTTUBE and self.box.find_app(SMARTTUBE):
            return SMARTTUBE
        return app

    def _link(self, url: str, app: str) -> str:
        if app == SMARTTUBE:
            return self._smarttube(url)
        """A video by its link. Stopped at YouTube's "who's watching", a press takes the profile that has the focus, and
        the link is sent again in case that lost it. Sound is all the box can say, not which video it is, and YouTube's
        home page has ads that make sound of their own."""
        package = self.box.find_app(app)
        if not package:
            return f"error: {app} isn't installed on the {self.name}"
        url = watch_link(url)
        self.box.force_stop(package)
        self.box.open_link(url, package)
        sounding = lambda: self.tuner.sounding(package)
        if wait_for(sounding, LINK_SOUND_WAIT_S, self._sleep):
            return f"done: there's sound on {app}, with the link sent (the {self.name} says so)"
        self.box.press("select")
        self._sleep(PROFILE_WAIT_S)
        self.box.open_link(url, package)
        if wait_for(sounding, LINK_SOUND_WAIT_S, self._sleep):
            return f"done: there's sound on {app}, with the link sent, after choosing the profile"
        return f"not confirmed: opened the link on {app}, and nothing plays yet"

    def _smarttube(self, url: str) -> str:
        """SmartTube: a video plays from its link, slowly from cold; a playlist opens as a list, its first video with
        the focus, which one press starts. It's never sent again: that would bring the list back."""
        package = self.box.find_app(SMARTTUBE)
        url = watch_link(url)
        self.box.force_stop(package)
        self.box.open_link(url, package)
        sounding = lambda: self.tuner.sounding(package)
        listed = "/playlist?" in url
        if listed:
            self._sleep(SMARTTUBE_LIST_WAIT_S)
            self.box.press("select")
        if wait_for(sounding, SMARTTUBE_SOUND_WAIT_S, self._sleep):
            what = "the playlist" if listed else "it"
            return f"done: {what} is playing on SmartTube (the {self.name} says there's sound)"
        return "not confirmed: opened the link on SmartTube, and nothing plays yet; behind a VPN, YouTube may refuse it"

    def _playing(self, package: str) -> bool:
        return any(p == package and state == "playing" for p, state, _ in self.box.media())

    def slow(self, action: str, args: dict) -> bool:
        if self._in_background(action, args):  # these answer at once
            return False
        return super().slow(action, args) or action == PLAY or (action == DO and self.screen is not None)
