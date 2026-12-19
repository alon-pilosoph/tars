"""What TARS listens through, for the Models page: this machine's own microphone and each paired body, with the wake
model each one hears "hey TARS" with, and how its last week of wakes went.

A body that runs only the wake word (an Atom: `wake: model`, docs/bodies.md) has its model in its firmware, so the
page can say which firmware heard it, not switch it: every wake it sends goes through this machine's double-check,
and is kept with its room and the body's version (`atom:2026.10.2`).
"""

import time

from .bodykeys import BodyKeys, room_key
from .events import WAKE
from .verify import ANSWER

WEEK_S = 7 * 86400


def listeners(store, own_room: str | None, own_model: str, now: float | None = None) -> list[dict]:
    """[{name, kind, model, on_device, last_seen, wakes, answered}], this machine's microphone first (`own_room`;
    None for a home without one), then each paired body but the web page. `wakes`/`answered`: the last week's."""
    since = (now or time.time()) - WEEK_S
    week: dict[str, tuple[int, int]] = {}
    models: dict[str, str] = {}
    for r in store.rows(
        "SELECT room, wake_model, COUNT(*) AS n, SUM(outcome=?) AS answered, MAX(ts) AS last FROM events "
        "WHERE kind=? AND ts > ? GROUP BY room, wake_model ORDER BY last",
        (ANSWER, WAKE, since),
    ):
        key = room_key(r["room"] or own_room or "")
        n, answered = week.get(key, (0, 0))
        week[key] = (n + r["n"], answered + (r["answered"] or 0))
        if r["wake_model"]:
            models[key] = r["wake_model"]  # the newest a room's wakes came with: its firmware now
    found = []
    if own_room is not None:
        n, answered = week.get(room_key(own_room), (0, 0))
        found.append(
            {
                "name": own_room,
                "kind": "this machine",
                "model": own_model,
                "on_device": False,
                "last_seen": None,
                "wakes": n,
                "answered": answered,
            }
        )
    for body in BodyKeys(store).listed():
        if body["kind"] == "web":
            continue
        key = room_key(body["room"])
        model = models.get(key, "")
        on_device = ":" in model  # a body's own wake word is kept as "<kind>:<version>"
        n, answered = week.get(key, (0, 0))
        found.append(
            {
                "name": body["room"],
                "kind": body["kind"] or (model.split(":")[0] if on_device else "body"),  # paired before kinds
                "model": model,
                "on_device": on_device,
                "last_seen": body["last_seen"],
                "wakes": n,
                "answered": answered,
            }
        )
    return found
