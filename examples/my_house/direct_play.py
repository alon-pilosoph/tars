"""Playing a film or an episode on Stremio straight from its link, in seconds and with no model working the screen:
the title is looked up on IMDb by name (IMDb's ids are what Stremio's add-ons go by), its page opened by link, the
first stream chosen, and it's playing only once the box's media session says so. Any other app, or a title it can't
find, goes to the agent as usual.

The title asked for goes to IMDb's public search suggestions, with no key; nothing else is sent."""

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from voice_assistant.androidtv import LABELS, OPEN_WAIT_S, TV_RULES, AndroidTV, TvAgent, TvDevice, wait_for
from voice_assistant.home import DO, OFF, ON, OPEN, PLAY, HomeError, Request

from .channels import ASK_WHICH, KAN, KESHET, RULES, Tuner, channel, only_news
from .screen import ON as ON_STATE
from .screen import Screen

STREMIO = "stremio"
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
EPISODE = re.compile(r"\s+s(\d+)\s*e(\d+)\s*$", re.IGNORECASE)
YEAR = re.compile(r"\s*\((\d{4})\)\s*$")
IMDB_ID = re.compile(r"tt\d+")
SHORT_LINK = re.compile(r"https?://youtu\.be/([\w-]+)")
# What the TV agent is told besides its own rules, for a title that goes to it on Stremio after all.
STREMIO_RULES = "In Stremio, choosing a title lists streams from its add-ons: choose the first one that plays."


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
    ):
        """`screen`: the TV and soundbar with it, if TARS is to turn them on for what needs the picture. `youtube`:
        the app that plays YouTube, "youtube" or "smarttube" (the YouTube app is used if it isn't installed)."""
        super().__init__(name, box, agent, sleep=sleep, announce=announce)
        self.catalog = catalog or Catalog()
        self.screen = screen
        self.youtube = youtube
        self.tuner = Tuner(box, announce, sleep, ready=lambda stopped: screen and screen.on(stopped))

    def rules(self) -> str:
        return f"{TV_RULES} {RULES}"

    def sounding(self) -> bool | None:
        """The TV says itself whether it's on, on another input too; the box's say when it doesn't answer."""
        said = self.screen.state() if self.screen else ""
        return said == ON_STATE if said else super().sounding()

    def under_way(self) -> tuple[str, float] | None:
        return self.tuner.working() or super().under_way()

    def still(self, action: str, args: dict) -> str | None:
        live = channel(str(args.get("title") or "")) if action == PLAY else None
        return self.tuner.still(live) if live else super().still(action, args)

    def stop(self) -> None:
        super().stop()
        self.tuner.stop()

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
        live = action == PLAY and (channel(str(args.get("title") or "")) or self._news(args))
        if self.screen and action in (OPEN, PLAY, DO) and not live:  # a channel does this in its own thread
            try:
                self.screen.on()
            except HomeError as e:
                return f"error: {e}"
        return super().call(action, args, request)

    def _news(self, args: dict) -> bool:
        return only_news(str(args.get("title") or ""), str(args.get("app") or ""))

    def play(self, title: str, app: str) -> str:
        if live := channel(title):
            return self.tuner.start(live)
        if only_news(title, app):
            return ASK_WHICH
        if title.startswith(("https://", "http://")):
            return self._link(title, self._youtube_app(app or "youtube"))
        app = (app or STREMIO).strip().lower()  # this house watches on Stremio unless it says otherwise
        wanted = Title.parse(title)
        if app != STREMIO or not wanted.name:
            return super().play(title, app)
        package = self.box.find_app(app)
        if not package:
            return f"error: {app} isn't installed on the {self.name}"
        try:
            found = self.catalog.imdb(wanted)
        except (httpx.HTTPError, ValueError) as e:
            print(f"(tv: couldn't look up {wanted.name!r} on IMDb: {e!r}; the agent finds it on screen)")
            found = None
        if found is None:
            return super().play(title, app)
        if not self.box.awake():
            self.box.wake()
            self._sleep(2.0)
        if found.series and not wanted.season:
            self.box.open_link(f"stremio:///detail/series/{found.id}", package)
            if wait_for(lambda: self.box.app() == package, OPEN_WAIT_S, self._sleep):
                return f"done: {found.said()} is open in Stremio; it's a series, so ask which season and episode"
            front = self.box.app() or "nothing"
            return f"not confirmed: asked Stremio to open {found.said()}, but {front} is in front of the {self.name}"
        kind = "series" if found.series else "movie"
        video = f"{found.id}:{wanted.season}:{wanted.episode}" if found.series else found.id
        self.box.open_link(f"stremio:///detail/{kind}/{found.id}/{video}", package)
        self._sleep(STREAMS_WAIT_S)
        self.box.press("select")  # the first stream
        episode = f", season {wanted.season} episode {wanted.episode}" if wanted.season else ""
        if wait_for(lambda: self._playing(package), PLAY_WAIT_S, self._sleep):
            return f"done: {found.said()}{episode} is playing on Stremio (the {self.name} says so)"
        return f"not confirmed: opened {found.said()}{episode} on Stremio and chose the first stream; nothing plays yet"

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
        live = channel(str(args.get("title") or "")) or self._news(args)  # these answer at once
        waits = action == PLAY or (action == DO and self.screen is not None)  # the screen first
        return super().slow(action, args) or (waits and not live)
