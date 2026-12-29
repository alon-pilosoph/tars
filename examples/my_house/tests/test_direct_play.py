"""Playing a title on Stremio straight from its link: found on IMDb, opened by link, the first stream chosen, and said
to be playing only once the box says so. Anything it can't do that way goes to the agent."""

import threading
import types

import httpx

from examples.my_house.direct_play import Catalog, FireTv, Found, Title, is_stremio
from examples.my_house.stremio import Item, Stream
from voice_assistant.androidtv import AndroidTV
from voice_assistant.home import Request

STREMIO = "com.stremio.one"


class Box(AndroidTV):
    """A Fire TV whose shell answers from a script: Stremio plays once a stream is chosen on a title's page."""

    def __init__(self):
        super().__init__("10.0.0.8", key_path=None)
        self.front, self.session, self.commands = "com.amazon.tv.launcher", "", []

    def _run(self, command, decode=True, timeout_s=10.0, repeatable=False, quiet_s=3.0):
        self.commands.append(command)
        if command.startswith("dumpsys power"):
            return "  mWakefulness=Awake"
        if command.startswith("dumpsys window"):
            return f"  mCurrentFocus=Window{{7e2 u0 {self.front}/{self.front}.MainActivity}}"
        if command.startswith("dumpsys media_session"):
            return self.session
        if command == "pm list packages":
            return f"package:com.amazon.tv.launcher\npackage:{STREMIO}\n"
        if command.startswith("am start "):
            self.front = command.split()[-1]
        elif command == "input keyevent KEYCODE_DPAD_CENTER" and self.front == STREMIO:
            self.session = f"  package={STREMIO}\n  active=true\n  state=PlaybackState {{state=3}}\n"
        return ""


class Titles:
    """IMDb, as far as the TV can tell: what it was asked, and Ratatouille or Wednesday found."""

    def __init__(self, found=True):
        self.asked: list[Title] = []
        self.found = found

    def imdb(self, title: Title) -> Found | None:
        self.asked.append(title)
        if not self.found:
            return None
        if title.season or title.name == "Wednesday":
            return Found("tt13443470", "Wednesday", 2022, True)
        return Found("tt0382932", "Ratatouille", 2007, False)


def player(found=True, stremio=None) -> tuple[FireTv, Box, Titles, list[str]]:
    box, titles, goals = Box(), Titles(found), []
    agent = types.SimpleNamespace(start=goals.append, stop=lambda: None, working=lambda: None, model="gpt")
    said = []
    tv = FireTv("fire tv", box, agent, titles, sleep=lambda s: None, announce=said.append, stremio=stremio)
    tv.said = said
    return tv, box, titles, goals


def play(tv: FireTv, title: str, app: str | None = "stremio") -> str:
    """What the model is told, once what was started in the background is over."""
    answer = tv.call("play", {"title": title, "app": app}, Request("alon"))
    tv.film.wait(5)
    return answer


def plays(tv: FireTv, title: str, what: str, app: str | None = "stremio") -> bool:
    """It's put on, and plays with nothing more said."""
    return play(tv, title, app).startswith(f"started: putting {what} on") and tv.said == []


def test_titles_are_read_with_their_year_or_episode():
    assert Title.parse("Ratatouille (2007)") == Title("Ratatouille", 2007)
    assert Title.parse(" Wednesday s1e3 ") == Title("Wednesday", None, 1, 3)
    assert Title.parse("Toy Story") == Title("Toy Story")


def test_a_film_plays_on_stremio_from_its_link_and_the_first_stream():
    tv, box, titles, goals = player()
    assert plays(tv, "Ratatouille (2007)", "Ratatouille (2007)")
    link = next(c for c in box.commands if c.startswith("am start"))
    assert "-d stremio:///detail/movie/tt0382932/tt0382932 " in link and link.endswith(f" {STREMIO}")
    assert titles.asked == [Title("Ratatouille", 2007)] and goals == []


def test_stremio_is_where_this_house_watches_unless_it_says_otherwise():
    tv, _, _, _ = player()
    assert plays(tv, "Ratatouille", "Ratatouille (2007)", app=None)


def test_an_episode_goes_to_its_own_streams():
    tv, box, _, _ = player()
    assert plays(tv, "Wednesday S1E3", "Wednesday (2022), season 1 episode 3")
    assert any("stremio:///detail/series/tt13443470/tt13443470:1:3" in c for c in box.commands)


def test_a_series_without_an_episode_opens_its_page_and_asks_which():
    tv, box, _, _ = player()
    said = play(tv, "Wednesday")
    assert "ask which season and episode" in said and "KEYCODE_DPAD_CENTER" not in " ".join(box.commands)


def test_a_series_page_that_never_comes_up_is_not_said_to_be_open():
    tv, box, _, _ = player()
    box.open_link = lambda uri, package, **kw: None  # Stremio didn't come to the front
    assert play(tv, "Wednesday").startswith("not confirmed: asked Stremio to open Wednesday (2022)")


def test_what_it_cant_find_or_another_app_goes_to_the_agent():
    tv, box, _, goals = player(found=False)
    assert play(tv, "Ratatoullie").startswith("started") and goals == ["play Ratatoullie on stremio"]
    assert play(tv, "the news", app="YouTube").startswith("started") and goals[-1] == "play the news on youtube"
    assert not any(c.startswith("am start") for c in box.commands)


def test_imdb_not_answering_goes_to_the_agent_too():
    tv, _, titles, goals = player()

    def down(title):
        raise httpx.ConnectError("no route to host")

    titles.imdb = down
    assert play(tv, "Ratatouille").startswith("started") and goals == ["play Ratatouille on stremio"]


def test_an_id_that_isnt_imdbs_is_never_taken():
    def answer(request):
        return httpx.Response(200, json={"d": [{"id": "tt1'; reboot", "l": "Ratatouille", "y": 2007, "qid": "movie"}]})

    assert Catalog(httpx.Client(transport=httpx.MockTransport(answer))).imdb(Title("Ratatouille")) is None


def test_the_catalog_reads_imdbs_suggestions_and_takes_the_first_of_the_right_kind():
    def answer(request):
        assert request.url.host == "v3.sg.media-imdb.com" and request.url.path == "/suggestion/r/ratatouille.json"
        d = [
            {"id": "tt13721696", "l": "Ratatouille: The TikTok Musical", "y": 2021, "qid": "video"},
            {"id": "tt0382932", "l": "Ratatouille", "y": 2007, "qid": "movie"},
        ]
        return httpx.Response(200, json={"d": d})

    catalog = Catalog(httpx.Client(transport=httpx.MockTransport(answer)))
    assert catalog.imdb(Title("Ratatouille")) == Found("tt0382932", "Ratatouille", 2007, False)
    assert catalog.imdb(Title("Ratatouille", 1999)) is None
    assert catalog.imdb(Title("Ratatouille", None, 1, 1)) is None  # an episode needs a series


class Account:
    """A Stremio account: its library, and the copies its add-ons list."""

    def __init__(self, *names, copies=1):
        self.items = [Item(f"tt000000{n}", name, "movie") for n, name in enumerate(names, 1)]
        self.copies = [Stream({"name": "1080p", "url": f"https://a.example/{n}"}, "https://a") for n in range(copies)]

        self.cleared, self.places = [], 0

    def names(self):
        return [i.name for i in self.items]

    def library(self):
        return self.items

    def forget_place(self, meta_id, video_id):
        self.cleared.append(video_id)
        return self.places > 0

    def streams(self, kind, video_id):
        return self.copies


def starts(box: Box, after: int = 1, positions=(0,)) -> list[str]:
    """Has the box play what's opened by a link, from the `after`th on, each from its place in `positions` (the last
    one's for the rest), in milliseconds; the links it was given."""
    links = []

    def open_link(uri, package, **kw):
        links.append(uri)
        if len(links) >= after:
            position = positions[min(len(links) - after, len(positions) - 1)]
            state = f"state=PlaybackState {{state=3, position={position}, speed=1.0}}"
            box.session = f"  package={STREMIO}\n  active=true\n  {state}\n"

    box.open_link = open_link
    return links


def test_a_title_in_the_library_plays_a_chosen_copy_without_asking_imdb():
    tv, box, titles, goals = player(stremio=Account("The Iron Giant", "Zootopia"))
    links = starts(box)
    assert plays(tv, "Giant", "The Iron Giant")
    assert links[0].startswith("stremio:///player/") and links[0].endswith("/movie/tt0000001/tt0000001?position=0")
    assert titles.asked == [] and goals == []
    assert f"am force-stop {STREMIO}" not in box.commands  # nothing to close it for, and it's slow to start again


def test_several_titles_that_fit_are_asked_about_and_nothing_plays():
    tv, box, _, _ = player(stremio=Account("Toy Story 2", "Toy Story 3"))
    links = starts(box)
    assert "Toy Story 2, Toy Story 3" in play(tv, "Toy Story") and links == []


def test_a_copy_that_doesnt_start_gives_way_to_the_first_on_the_titles_page():
    tv, box, _, _ = player(stremio=Account("Zootopia"))
    links = starts(box, after=2)
    assert plays(tv, "Zootopia", "Zootopia")
    assert links[0].startswith("stremio:///player/") and links[1] == "stremio:///detail/movie/tt0000001/tt0000001"


def test_where_it_was_left_off_is_cleared_before_it_plays():
    account = Account("Zootopia")
    tv, box, _, _ = player(stremio=account)
    account.places = 1
    links = starts(box)
    assert plays(tv, "Zootopia", "Zootopia")
    assert account.cleared == ["tt0000001"] and len(links) == 1
    assert f"am force-stop {STREMIO}" in box.commands  # so that it reads the account again


def test_one_that_resumes_all_the_same_is_cleared_and_started_again():
    account = Account("Zootopia")
    tv, box, _, _ = player(stremio=account)
    links = starts(box, positions=(1_800_000, 2_000))
    assert plays(tv, "Zootopia", "Zootopia")
    assert len(account.cleared) == len(links) == 2


def test_still_playing_from_further_in_is_said():
    tv, box, _, _ = player(stremio=Account("Zootopia"))
    links = starts(box, positions=(1_800_000,))
    play(tv, "Zootopia")
    assert tv.said == ["Zootopia is on, but it started 30 minutes in."] and len(links) == 2


def test_what_isnt_in_the_library_is_found_on_imdb_and_with_no_copies_the_first_stream_is_chosen():
    tv, _, titles, _ = player(stremio=Account("Zootopia", copies=0))
    assert plays(tv, "Ratatouille", "Ratatouille (2007)") and len(titles.asked) == 1


def test_an_account_that_doesnt_answer_leaves_it_to_imdb():
    account = Account()

    def down(*args):
        raise httpx.ConnectError("no route to host")

    account.library = account.streams = account.forget_place = down
    assert plays(player(stremio=account)[0], "Ratatouille", "Ratatouille (2007)")


def test_stremio_misheard_is_still_stremio():
    for heard in ("Streamio", "stream io", "Stremeo", "Strimio"):
        tv, _, _, goals = player(stremio=Account("Zootopia"))
        assert plays(tv, "Zootopia", "Zootopia", app=heard) and goals == []
    assert not any(is_stremio(app) for app in ("YouTube", "Netflix", "SmartTube", "Disney+", "Spotify", "Kan"))


def test_a_title_misheard_past_knowing_comes_back_with_the_librarys_and_nothing_works_the_screen():
    tv, box, _, goals = player(stremio=Account("Zootopia", "Rio"))
    answer = play(tv, "Late Utopia", app="Streamio")  # "Play Zootopia", as heard; IMDb's nearest is another film
    assert "Zootopia, Rio" in answer and goals == []
    assert not any(c.startswith("am start") for c in box.commands)


def test_nothing_playing_in_the_end_is_said():
    tv, box, _, _ = player(stremio=Account("Zootopia"))
    starts(box, after=9)
    play(tv, "Zootopia")
    assert tv.said == ["I opened Zootopia on Stremio, but it isn't playing."]


def waiting(tv: FireTv, title: str) -> str:
    """A title asked for that takes its time: `tv.go` lets it go on."""
    tv.go, tv.begun = threading.Event(), threading.Event()

    def awake():
        tv.begun.set()
        tv.go.wait(5)
        return True

    tv.box.awake = awake
    answer = tv.call("play", {"title": title, "app": "stremio"}, Request("alon"))
    assert tv.begun.wait(5)
    return answer


def test_asked_again_while_its_coming_it_goes_on_and_a_button_stops_it():
    tv, box, _, _ = player(stremio=Account("Zootopia"))
    links = starts(box)
    waiting(tv, "Zootopia")
    assert "goes on, nothing started over" in tv.call("play", {"title": "Zootopia", "app": None}, Request("alon"))
    assert tv.under_way()[0] == "play Zootopia"
    threading.Timer(0.1, tv.go.set).start()
    said = tv.call("press", {"button": "back"}, Request("alon"))
    assert said.endswith("TARS stopped working on: play Zootopia")
    tv.film.wait(5)
    assert links == [] and tv.said == [] and tv.under_way() is None


def test_speech_to_text_is_told_the_librarys_titles():
    assert player(stremio=Account("Zootopia"))[0].words() == ["Stremio", "Zootopia"] and player()[0].words() == []
