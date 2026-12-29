"""The household's own Stremio account: what's in its library, and the streams its add-ons have for a title, so that a
title plays from the library, in a copy that starts soon, from the beginning.

It needs STREMIO_AUTH_KEY in .env, a signed-in session's key (README.md says how to get one); without it, titles are
found on IMDb and the first stream is played (direct_play.py). All it changes in the account is where a title it's
about to play was left off, so that it starts from the beginning. An add-on's address can have its own key in it, so
addresses and links are never logged."""

import base64
import difflib
import json
import re
import threading
import time
import unicodedata
import zlib
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import quote, urlsplit

import httpx

AUTH_KEY = "STREMIO_AUTH_KEY"
API = "https://api.strem.io/api/"
CINEMETA = "https://v3-cinemeta.strem.io/manifest.json"  # where Stremio reads about a title that has an IMDb id
API_TIMEOUT_S = 5.0
# Some add-ons (Torrentio) turn away an HTTP library that goes by its default name.
CLIENT = {"User-Agent": "stremio-library-client/1.0"}
STREAMS_TIMEOUT_S = 8.0
NAMES_FRESH_S = 1800.0  # how old the titles given to speech to text may be
MOST_NAMES = 60
CLOSE_ENOUGH = 0.8  # how alike a misheard name and the library's have to be
# The biggest copy worth waiting for: about 1080p's usual size. A bigger one is slow to start.
MOST_GB = {"movie": 8.0, "series": 3.0}
FEW_SEEDERS = 10

SIZE = re.compile(r"(\d+(?:[.,]\d+)?)\s*(GB|GiB|MB|MiB)\b", re.IGNORECASE)
SEEDERS = re.compile(r"👤\s*(\d+)")
READY = re.compile(r"⚡|\b(?:RD|AD|PM|TB|DL|OC)\+|\bcached\b", re.IGNORECASE)  # a debrid service has it already
NOT_READY = re.compile(r"⏳|⬇|\bdownload\]|\buncached\b", re.IGNORECASE)  # it has to download it first
POOR = re.compile(r"\b(?:HD)?(?:CAM|TS|TC)(?:Rip)?\b|\btele(?:sync|cine)\b|\b3D\b", re.IGNORECASE)
HEIGHTS = (
    (2160, re.compile(r"\b(?:2160p|4k|uhd)\b", re.IGNORECASE)),
    (1080, re.compile(r"\b(?:1080p|fhd)\b", re.IGNORECASE)),
    (720, re.compile(r"\b720p\b", re.IGNORECASE)),
    (480, re.compile(r"\b(?:480p|576p|360p|sd)\b", re.IGNORECASE)),
)
PREFERRED = {1080: 0, 720: 1, 0: 2, 2160: 3, 480: 4}  # 0: it doesn't say
FLAG = re.compile("[\U0001f1e6-\U0001f1ff]{2}")
ENGLISH = re.compile(r"🇬🇧|🇺🇸|\b(?:eng(?:lish)?|multi|dual)\b", re.IGNORECASE)
JAPANESE = re.compile(r"🇯🇵|\bja?pa?n(?:ese)?\b|\bjap\b", re.IGNORECASE)
DUBS = re.compile(
    r"\b(?:hindi|tamil|telugu|polish|pl ?dub|ita(?:lian)?|(?:true)?french|vff|german|spanish|latino|castellano|russian"
    r"|portuguese|dublado|turkish|ukrainian|czech|hungarian|korean|chinese|mandarin)\b",
    re.IGNORECASE,
)


@dataclass(frozen=True)
class Item:
    """A title in the library."""

    id: str
    name: str
    type: str  # movie, series, ...


@dataclass(frozen=True)
class Stream:
    """One copy of a title, as an add-on lists it."""

    raw: dict
    addon: str  # its add-on's manifest address

    @property
    def text(self) -> str:
        hints = self.raw.get("behaviorHints") or {}
        said = (self.raw.get("name"), self.raw.get("title"), self.raw.get("description"), hints.get("filename"))
        return "\n".join(str(s) for s in said if s)

    @property
    def gb(self) -> float | None:
        size = (self.raw.get("behaviorHints") or {}).get("videoSize")
        if isinstance(size, int | float) and size > 0:
            return size / 1e9
        if not (found := SIZE.search(self.text)):
            return None
        amount = float(found[1].replace(",", "."))
        return amount if found[2].upper().startswith("G") else amount / 1000

    @property
    def height(self) -> int:
        """What its name says, before its description, which may be about a whole collection it's part of."""
        for text in (str(self.raw.get("name") or ""), self.text):
            if found := next((height for height, said in HEIGHTS if said.search(text)), 0):
                return found
        return 0


def plain(name: str) -> str:
    """A name as it's compared: no accents, case, punctuation or leading article."""
    letters = unicodedata.normalize("NFKD", name.casefold())
    words = re.sub(r"[^\w\s]", "", "".join(c for c in letters if not unicodedata.combining(c))).split()
    return " ".join(words[1:] if len(words) > 1 and words[0] in ("the", "a", "an") else words)


def matches(name: str, items: list[Item]) -> list[Item]:
    """The library's titles that `name` may mean: the same name, else those with all its words ("Giant" is "The
    Iron Giant"), else the one that sounds most like it. More than one: it isn't clear which."""
    wanted = plain(name)
    if not wanted:
        return []
    if same := [i for i in items if plain(i.name) == wanted]:
        return same
    if within := [i for i in items if set(wanted.split()) <= set(plain(i.name).split())]:
        return within
    names = {plain(i.name): i for i in items}
    return [names[n] for n in difflib.get_close_matches(wanted, names, n=1, cutoff=CLOSE_ENOUGH)]


def dubbed(text: str) -> int:
    """How likely a copy is to start in another language: 0, not (English, English with Japanese, or it doesn't say);
    1, English is one of several, which may not come first; 2, there's no English."""
    others = bool(DUBS.search(text)) or any(f not in ("🇬🇧", "🇺🇸", "🇯🇵") for f in FLAG.findall(text))
    if ENGLISH.search(text):
        return int(others)
    return 2 if others or JAPANESE.search(text) else 0


def ranked(streams: list[Stream], kind: str) -> list[Stream]:
    """The copies, best first: not filmed in a cinema, not another language's dub, not too big to start soon, ready
    or well shared, and then 1080p. The add-ons' own order settles the rest."""
    most = MOST_GB.get(kind, MOST_GB["movie"])

    def order(stream: Stream) -> tuple:
        text, gb = stream.text, stream.gb
        # A 4K copy that doesn't say its size is a big one.
        heavy = gb > most if gb is not None else stream.height == 2160
        seeders = SEEDERS.search(text)
        few = seeders is not None and int(seeders[1]) < FEW_SEEDERS
        slow = bool(NOT_READY.search(text)) or (few and not READY.search(text))
        size = gb if heavy and gb is not None else 0.0  # all of them too big: the smallest
        return bool(POOR.search(text)), dubbed(text), heavy, slow, size, PREFERRED[stream.height]

    return sorted(streams, key=order)


def player_link(stream: Stream, kind: str, meta_id: str, video_id: str) -> str:
    """Stremio's link that plays this very copy, from the beginning."""
    packed = base64.b64encode(zlib.compress(json.dumps(stream.raw).encode())).decode()
    parts = (packed, stream.addon, CINEMETA, kind, meta_id, video_id)
    return f"stremio:///player/{'/'.join(quote(p, safe='') for p in parts)}?position=0"


def _serves(addon: dict, kind: str, video_id: str) -> bool:
    """Whether an add-on lists streams for this kind of title, going by its manifest."""
    manifest = addon.get("manifest") or {}
    for resource in manifest.get("resources") or []:
        full = resource if isinstance(resource, dict) else {"name": resource}
        if full.get("name") != "stream":
            continue
        types = full.get("types") or manifest.get("types") or []
        prefixes = full.get("idPrefixes") or manifest.get("idPrefixes")
        if kind in types and (not prefixes or video_id.startswith(tuple(prefixes))):
            return True
    return False


def _why(e: Exception) -> str:
    """What went wrong, without the address, which httpx's own words have in them."""
    return f"HTTP {e.response.status_code}" if isinstance(e, httpx.HTTPStatusError) else type(e).__name__


class Stremio:
    """The account, read through Stremio's API with a session's key."""

    def __init__(self, key: str, client: httpx.Client | None = None):
        self._key = key
        self._http = client or httpx.Client(timeout=API_TIMEOUT_S, follow_redirects=True, headers=CLIENT)
        self._names: list[str] = []  # the library's, as last read
        self._read_at: float | None = None  # when names() last had them read

    def _ask(self, method: str, **params):
        response = self._http.post(API + method, json={"authKey": self._key, **params})
        response.raise_for_status()
        said = response.json()
        if not isinstance(said, dict) or said.get("error") or "result" not in said:
            error = said.get("error") if isinstance(said, dict) else None
            why = error.get("message") if isinstance(error, dict) else error
            raise ValueError(f"Stremio's API refused {method}: {why or 'no result'}")
        return said["result"]

    def names(self) -> list[str]:
        """The library's titles as last read, at once: it's asked for on every request spoken. Old ones are read
        again in the background."""
        if self._read_at is None or time.monotonic() - self._read_at > NAMES_FRESH_S:
            self._read_at = time.monotonic()
            threading.Thread(target=self._read_names, daemon=True, name="stremio-names").start()
        return self._names[:MOST_NAMES]

    def _read_names(self) -> None:
        try:
            self.library()
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as e:
            print(f"(tv: couldn't read the Stremio library's titles: {type(e).__name__})")

    def library(self) -> list[Item]:
        """What they added, and didn't take out; not what's there only for having been played."""
        rows = self._ask("datastoreGet", collection="libraryItem", ids=[], all=True)
        items = [
            Item(str(r["_id"]), str(r["name"]), str(r.get("type")))
            for r in rows
            if r.get("_id") and r.get("name") and not r.get("removed") and not r.get("temp")
        ]
        self._names, self._read_at = list(dict.fromkeys(i.name for i in items)), time.monotonic()
        return items

    def forget_place(self, meta_id: str, video_id: str) -> bool:
        """Clears where they left off in this film or episode, if they did; the rest of what's kept about it (another
        episode's place, what was watched) stays. Whether there was anything to clear."""
        rows = self._ask("datastoreGet", collection="libraryItem", ids=[meta_id], all=False)
        item = next((r for r in rows if r.get("_id") == meta_id), None)
        state = (item or {}).get("state") or {}
        if not state.get("timeOffset") or state.get("video_id") not in (None, "", video_id):
            return False
        now = datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")
        cleared = {**item, "_mtime": now, "state": {**state, "timeOffset": 0}}
        self._ask("datastorePut", collection="libraryItem", changes=[cleared])
        return True

    def streams(self, kind: str, video_id: str) -> list[Stream]:
        """Every copy their add-ons list, in the add-ons' order. An add-on that doesn't answer is left out."""
        addons = [a for a in self._ask("addonCollectionGet", update=True)["addons"] if _serves(a, kind, video_id)]
        # One that runs on their computer (127.0.0.1) would be this machine's here.
        urls = [str(a.get("transportUrl")) for a in addons]
        urls = [u for u in urls if u.endswith("/manifest.json") and urlsplit(u).scheme == "https"]
        if not urls:
            return []
        with ThreadPoolExecutor(max_workers=len(urls)) as pool:
            return [s for found in pool.map(lambda u: self._listed(u, kind, video_id), urls) for s in found]

    def _listed(self, url: str, kind: str, video_id: str) -> list[Stream]:
        path = f"stream/{quote(kind, safe='')}/{quote(video_id, safe='')}.json"
        try:
            response = self._http.get(url.removesuffix("manifest.json") + path, timeout=STREAMS_TIMEOUT_S)
            response.raise_for_status()
            rows = response.json().get("streams") or []
        except (httpx.HTTPError, ValueError, AttributeError) as e:
            print(f"(tv: a Stremio add-on, {urlsplit(url).hostname}, listed no streams: {_why(e)})")
            return []
        return [Stream(r, url) for r in rows if isinstance(r, dict) and (r.get("url") or r.get("infoHash"))]
