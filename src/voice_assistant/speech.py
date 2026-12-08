"""Turn a streamed LLM reply into continuous audio, one sentence at a time."""

import html
import queue
import re
import threading
from collections.abc import Callable, Generator, Iterable, Iterator
from concurrent.futures import Future

from . import usage
from .conversations import LLM, OTHER, TTS
from .tts import Voice

SENTENCE_END = re.compile(r"[.!?](?=\s)|\n")
CLAUSE_END = re.compile(r"[,;:](?=\s)")
MARKDOWN = re.compile(r"[*_#`]+")
# A small model now and then wraps a line in tags ("<p>Let's see.</p>"); a voice would read them out.
TAG = re.compile(r"</?[A-Za-z][\w-]*\s*/?>")

_DONE = object()


def mark_failed_at(e: BaseException, stage: str) -> None:
    """Notes where answering failed (conversations.STAGES) on the error itself, for the log. The first mark wins: it's
    the closest to where it happened."""
    if failed_at(e) == OTHER:
        try:
            e.failed_at = stage
        except AttributeError:  # an error that takes no attributes stays OTHER
            pass


def failed_at(e: BaseException) -> str:
    return getattr(e, "failed_at", None) or OTHER


# Web search answers cite sources inline as "([site](url))"; those are for the screen, not for reading out.
_URL_IN_LINK = r"\((?:[^()\s]|\([^()\s]*\))*\)"  # the (url) part, which may hold one level of (brackets)
CITATION = re.compile(r"\s*\(\s*\[[^\]]*\]" + _URL_IN_LINK + r"\s*\)")
LINK = re.compile(r"\[([^\]]*)\]" + _URL_IN_LINK)
URL = re.compile(r"\s*\bhttps?://\S+")


def clean_for_speech(text: str) -> str:
    text = html.unescape(text)  # "&amp;" is read out as "amp" otherwise
    text = URL.sub("", LINK.sub(r"\1", CITATION.sub("", text)))
    return MARKDOWN.sub("", TAG.sub("", text)).strip()


def split_sentences(pieces: Iterable[str], first_clause: int = 0) -> Iterator[str]:
    """`first_clause`: the reply's first piece may end at a comma (or ; or :) once it has this many words, for a voice
    that only starts on a whole piece and takes a while to make a long one. 0: whole sentences only."""
    buffer, first = "", True
    for piece in pieces:
        buffer += piece
        if first and first_clause and not _sentence_end(buffer) and (match := _clause_end(buffer, first_clause)):
            sentence, buffer = clean_for_speech(buffer[: match.end()]), buffer[match.end() :]
            if sentence:
                first = False
                yield sentence
        while match := _sentence_end(buffer):
            first = False
            sentence, buffer = clean_for_speech(buffer[: match.end()]), buffer[match.end() :]
            if sentence:
                yield sentence
    if sentence := clean_for_speech(buffer):
        yield sentence


def _clause_end(text: str, words: int) -> re.Match | None:
    for match in CLAUSE_END.finditer(text):
        before = text[: match.end()]
        if len(before.split()) >= words and "[" not in before:
            return match
    return None


def _sentence_end(text: str) -> re.Match | None:
    """The first sentence end outside a [link](...), since a link can only be cleaned whole. Only the [words] part
    can contain one: the (url) part has no spaces."""
    for match in SENTENCE_END.finditer(text):
        before = text[: match.end()]
        if before.rfind("[") <= before.rfind("]"):
            return match
    return None


class _Prefetch:
    def __init__(self, voice: Voice, text: str, stop: threading.Event):
        self._chunks: queue.Queue = queue.Queue()
        audio = None
        try:  # asked for here, in the reply's order: a voice that makes one piece at a time keeps to it
            if not stop.is_set():
                audio = voice.stream(text)
        except Exception as e:  # noqa: BLE001 - raised again where the audio is played
            audio = e
        threading.Thread(
            target=usage.carried(self._fetch), args=(audio, stop), daemon=True, name="tts-sentence"
        ).start()

    def _fetch(self, audio, stop: threading.Event) -> None:
        try:
            if isinstance(audio, Exception):
                raise audio
            if audio is None or stop.is_set():
                return
            for chunk in audio:
                if stop.is_set():  # a reply thrown away frees its connection to the voice
                    break
                self._chunks.put(chunk)
        except Exception as e:  # noqa: BLE001 - raised again where the audio is played
            mark_failed_at(e, TTS)
            self._chunks.put(e)
        finally:
            if isinstance(audio, Generator):
                audio.close()
            self._chunks.put(_DONE)

    def __iter__(self) -> Iterator[bytes]:
        while (item := self._chunks.get()) is not _DONE:
            if isinstance(item, Exception):
                raise item
            yield item


class StreamedReply:
    """A reply's audio as one continuous PCM stream, produced from the moment this is created.

    Each sentence goes to TTS as soon as it's complete, so later sentences synthesize while earlier ones play and a
    reply prepared ahead of time is ready to play. `made_ahead`: a line's audio if it was made ahead ("Let's see."),
    played as it is rather than made again.
    """

    def __init__(
        self,
        pieces: Iterable[str],
        voice: Voice,
        on_sentence: Callable[[str], None],
        made_ahead: Callable[[str], Future[list[bytes]] | None] = lambda sentence: None,
    ):
        self._playlist: queue.Queue = queue.Queue()
        self._stop = threading.Event()
        self._made_ahead = made_ahead
        threading.Thread(
            target=usage.carried(self._produce), args=(pieces, voice, on_sentence), daemon=True, name="reply"
        ).start()

    def _produce(self, pieces: Iterable[str], voice: Voice, on_sentence: Callable[[str], None]) -> None:
        try:
            first_clause = getattr(voice, "first_clause", 0)
            for sentence in split_sentences(self._until_stopped(pieces), first_clause):
                on_sentence(sentence)
                made = self._made_ahead(sentence)
                if made and made.done() and not made.exception():
                    self._playlist.put(made.result())
                else:
                    self._playlist.put(_Prefetch(voice, sentence, self._stop))
        except Exception as e:  # noqa: BLE001 - raised again where the audio is played
            mark_failed_at(e, LLM)  # writing the reply; the voice's errors come from _Prefetch
            self._playlist.put(e)
        self._playlist.put(_DONE)

    def _until_stopped(self, pieces: Iterable[str]) -> Iterator[str]:
        for piece in pieces:
            if self._stop.is_set():
                return
            yield piece

    def stop(self) -> None:
        """Stops at the next piece of the reply, and the voice at its next chunk; interrupt the brain to get there
        sooner. Doesn't wait: a reply stuck on the network (a web search) finishes on its own and nothing it makes is
        played."""
        self._stop.set()

    def __iter__(self) -> Iterator[bytes]:
        while (item := self._playlist.get()) is not _DONE:
            if isinstance(item, Exception):
                raise item
            yield from item
