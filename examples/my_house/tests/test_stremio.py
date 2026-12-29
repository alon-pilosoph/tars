"""The Stremio account: the library's titles by name, the copy chosen, and what is asked of Stremio and the add-ons."""

import base64
import json
import threading
import zlib
from urllib.parse import unquote

import httpx
import pytest

from examples.my_house.stremio import Item, Stream, Stremio, dubbed, matches, player_link, ranked

ADDON = "https://streams.example/secret-key/manifest.json"


def named(*names):
    return [Item(f"tt{n}", name, "movie") for n, name in enumerate(names)]


def copy(text, gb=None):
    hints = {"videoSize": int(gb * 1e9)} if gb else {}
    return Stream({"name": text, "url": "https://x.example/v", "behaviorHints": hints}, ADDON)


@pytest.mark.parametrize(
    "said, found",
    [
        ("giant", ["The Iron Giant"]),
        ("Toy Story", ["Toy Story"]),  # the same name comes before those that only contain it
        ("the incredibles", ["Incredibles"]),
        ("Zoo-topia", ["Zootopia"]),
        ("zutopia", ["Zootopia"]),
        ("story 2", ["Toy Story 2"]),
        ("Heat", []),
        ("?", []),
    ],
)
def test_a_name_finds_the_librarys_title(said, found):
    library = named("The Iron Giant", "Toy Story", "Toy Story 2", "Incredibles", "Zootopia")
    assert [i.name for i in matches(said, library)] == found


def test_the_copy_chosen_is_1080p_that_starts_soon_not_the_biggest():
    huge, good, small = copy("4K HDR", 30), copy("1080p", 4), copy("720p", 1)
    assert ranked([huge, small, good], "movie") == [good, small, huge]
    assert ranked([copy("2160p"), good], "movie")[0] == good  # 4K of unknown size is taken to be big
    assert ranked([copy("1080p", 25), small], "movie")[0] == small


def test_an_episode_is_held_to_a_smaller_size():
    big, small = copy("1080p", 5), copy("720p", 1)
    assert ranked([big, small], "series")[0] == small and ranked([small, big], "movie")[0] == big


def test_sizes_and_seeders_are_read_from_the_add_ons_text():
    assert copy("1080p\n👤 50 💾 2.5 GB").gb == 2.5 and copy("💾 700 MB").gb == 0.7 and copy("1080p").gb is None
    few, many = copy("1080p 👤 2 💾 2 GB"), copy("720p 👤 80 💾 1 GB")
    assert ranked([few, many], "movie")[0] == many
    ready = copy("[RD+] 1080p 👤 2 💾 2 GB")
    assert ranked([many, ready], "movie")[0] == ready


def test_a_copy_the_debrid_service_has_yet_to_download_comes_after_one_it_has():
    waits, ready = copy("[RD download] Torrentio\n1080p", 4), copy("[RD+] Torrentio\n720p", 1)
    assert ranked([waits, ready], "movie") == [ready, waits]


def test_the_height_is_the_copys_own_not_its_collections():
    assert Stream({"name": "Torrentio\n720p", "title": "Films 1979-2013 1080p+720p"}, ADDON).height == 720


def test_cinema_recordings_and_other_languages_dubs_come_last():
    dub, cam, both, plain = copy("1080p 🇮🇹"), copy("1080p HDCAM"), copy("1080p Dual Audio 🇯🇵"), copy("720p")
    assert ranked([cam, dub, plain, both], "movie") == [both, plain, dub, cam]


@pytest.mark.parametrize(
    "text, likely",
    [
        ("Film.2001.1080p.BluRay.x264", 0),
        ("Film 1080p (Jap Eng) 🇬🇧/🇯🇵", 0),
        ("Film 1080p Hindi + English 🇬🇧/🇮🇳", 1),
        ("Film.2001.POLISH.1080p.WEB", 2),
        ("Film.2001.JAPANESE.1080p.BluRay", 2),
    ],
)
def test_another_languages_dub_is_told_by_its_name_or_flags(text, likely):
    assert dubbed(text) == likely


def test_the_link_holds_the_very_copy_and_starts_from_the_beginning():
    stream = copy("1080p")
    link = player_link(stream, "movie", "tt1", "tt1")
    path, position = link.removeprefix("stremio:///player/").split("?")
    packed, addon, _, *rest = [unquote(p) for p in path.split("/")]
    assert json.loads(zlib.decompress(base64.b64decode(packed))) == stream.raw
    assert (addon, rest, position) == (ADDON, ["movie", "tt1", "tt1"], "position=0")


def account(answer):
    return Stremio("key", httpx.Client(transport=httpx.MockTransport(answer)))


def test_the_library_is_what_they_added_and_didnt_take_out():
    def answer(request):
        assert request.url.path == "/api/datastoreGet"
        assert json.loads(request.content) == {
            "authKey": "key",
            "collection": "libraryItem",
            "ids": [],
            "all": True,
        }
        row = {"type": "movie", "removed": False, "temp": False}
        gone, played = {**row, "removed": True}, {**row, "temp": True}
        rows = [{**row, "_id": "tt1", "name": "A"}, {**gone, "_id": "tt2", "name": "B"}]
        return httpx.Response(200, json={"result": [*rows, {**played, "_id": "tt3", "name": "C"}]})

    assert account(answer).library() == [Item("tt1", "A", "movie")]


def left_off(state):
    """An account whose one title is in `state`; and the changes sent to it."""
    item = {"_id": "tt1", "name": "A", "type": "series", "_mtime": "2020-01-01T00:00:00.000Z", "posterShape": "poster"}
    changes = []

    def answer(request):
        sent = json.loads(request.content)
        if request.url.path == "/api/datastoreGet":
            assert sent["ids"] == ["tt1"] and sent["all"] is False
            return httpx.Response(200, json={"result": [{**item, "state": state}]})
        assert request.url.path == "/api/datastorePut"
        changes.extend(sent["changes"])
        return httpx.Response(200, json={"result": {"success": True}})

    return account(answer), item, changes


def test_forgetting_the_place_changes_only_that():
    state = {"timeOffset": 1_800_000, "duration": 5_000_000, "video_id": "tt1:1:2", "timesWatched": 3, "watched": "x"}
    stremio, item, changes = left_off(state)
    assert stremio.forget_place("tt1", "tt1:1:2")
    (sent,) = changes
    assert sent["_mtime"] > item["_mtime"] and sent["_mtime"].endswith("Z")
    assert sent == {**item, "_mtime": sent["_mtime"], "state": {**state, "timeOffset": 0}}


@pytest.mark.parametrize("state", [{"timeOffset": 0, "video_id": "tt1:1:2"}, {"timeOffset": 9, "video_id": "tt1:1:1"}])
def test_nothing_is_changed_when_it_wasnt_left_off_or_it_was_another_episode(state):
    stremio, _, changes = left_off(state)
    assert not stremio.forget_place("tt1", "tt1:1:2") and changes == []


def test_a_refused_key_is_an_error():
    with pytest.raises(ValueError, match="Session does not exist"):
        account(lambda r: httpx.Response(200, json={"error": {"message": "Session does not exist"}})).library()


def test_streams_come_from_the_add_ons_that_list_them_and_a_broken_one_is_left_out(capsys):
    def addon(url, resources=("stream",), **manifest):
        return {"transportUrl": url, "manifest": {"resources": list(resources), "types": ["movie"], **manifest}}

    addons = [
        addon(ADDON),
        addon("https://down.example/secret-key/manifest.json"),
        addon("https://meta.example/manifest.json", ["meta"]),
        addon("https://anime.example/manifest.json", idPrefixes=["kitsu:"]),
        addon("http://127.0.0.1:11470/local-addon/manifest.json"),
    ]
    asked = []

    def answer(request):
        if request.url.host == "api.strem.io":
            return httpx.Response(200, json={"result": {"addons": addons}})
        asked.append(request.url.host)
        if request.url.host == "down.example":
            return httpx.Response(500)
        assert request.url.path == "/secret-key/stream/movie/tt1.json"
        rows = [{"url": "https://x.example/v"}, {"externalUrl": "https://shop.example"}, {"infoHash": "abc"}]
        return httpx.Response(200, json={"streams": rows})

    assert [s.raw for s in account(answer).streams("movie", "tt1")] == [
        {"url": "https://x.example/v"},
        {"infoHash": "abc"},
    ]
    assert sorted(asked) == ["down.example", "streams.example"]
    said = capsys.readouterr().out
    assert "down.example, listed no streams: HTTP 500" in said and "secret-key" not in said


def test_the_titles_for_speech_to_text_are_given_at_once_and_read_in_the_background():
    asked = []

    def answer(request):
        asked.append(request.url.path)
        rows = [{"_id": "tt1", "name": "A", "type": "movie"}]
        return httpx.Response(200, json={"result": rows})

    stremio = account(answer)
    stremio.names()
    for thread in threading.enumerate():
        if thread.name == "stremio-names":
            thread.join(5)
    assert stremio.names() == ["A"] and len(asked) == 1
