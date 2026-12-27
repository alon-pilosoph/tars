import { afterEach, describe, expect, it, vi } from "vitest";
import { post, writesDone, writesMade } from "./api";
import { demoAuto, demoHeardName } from "./demo";
import { tabIn } from "./params";
import {
  ago,
  answerSplit,
  checkLine,
  bodyLine,
  diskLine,
  dollars,
  duration,
  failedLine,
  fmtSize,
  metricChange,
  pageLine,
  personName,
  processLine,
  processorLine,
  reminderEnded,
  reminderSetVia,
  reminderWhere,
  reminderFor,
  reminderNow,
  reminderWhen,
  roomName,
  sentence,
  timingLine,
  usageLine,
  wakeLine,
} from "./format";
import { md, plain } from "./markdown";
import { type State, byGuess, forPerson, get, personShown } from "./store";
import { loadFailures, normalize, settle, snapshotOf, within } from "./store/load";
import type {
  ApiConversation,
  Cluster,
  Item,
  MachineHealth,
  ProcessHealth,
  Reminder,
  StatusPage,
  TarsEvent,
} from "./types";

describe("md", () => {
  it("escapes before adding any tag", () => {
    expect(md('<img src=x onerror="alert(1)"> **<b>**')).toBe(
      "<p>&lt;img src=x onerror=&quot;alert(1)&quot;&gt; <strong>&lt;b&gt;</strong></p>",
    );
  });
  it("formats paragraphs, headings, and both kinds of list", () => {
    expect(md("# Need\n- eggs\n- *milk*\n\n1. mix\n2. bake\nDone")).toBe(
      "<h4>Need</h4><ul><li>eggs</li><li><em>milk</em></li></ul><ol><li>mix</li><li>bake</li></ol><p>Done</p>",
    );
  });
  it("has a plain-text version for copying", () => {
    expect(plain("**Serves 6**, *about* an hour")).toBe("Serves 6, about an hour");
  });
});

describe("reminders", () => {
  const r = (x: Partial<Reminder>): Reminder => ({
    id: 1,
    created: 0,
    kind: "message",
    text: "hi",
    for_name: "stacey",
    from_name: "alon",
    set_via: "voice",
    conversation_id: null,
    due: null,
    needs_ack: true,
    repeat_every_s: 120,
    max_tries: 10,
    status: "scheduled",
    tries: 0,
    next_at: null,
    last_said: null,
    acked_at: null,
    acked_by: null,
    acked_via: null,
    channel: "voice",
    says: "",
    ...x,
  });
  it("says where each one stands", () => {
    vi.setSystemTime(new Date("2026-09-26T10:00:00"));
    const at = (h: number, m = 0) => new Date(2026, 8, 26, h, m).getTime() / 1000;
    expect(reminderWhen(r({}))).toBe("When Stacey is next heard");
    expect(reminderWhen(r({ due: at(19, 30), next_at: at(19, 30) }))).toBe("Today, 7:30 PM");
    expect(reminderWhen(r({ due: at(33), next_at: at(33) }))).toBe("Tomorrow, 9:00 AM");
    expect(reminderWhen(r({ due: at(9), next_at: at(10, 10) }))).toBe("Snoozed until 10:10 AM");
    expect(reminderNow(r({ status: "waiting", tries: 2, next_at: at(10, 2) }))).toBe(
      "Said 2 of 10 times, again at 10:02 AM. Waiting for “got it”.",
    );
    expect(reminderEnded(r({ status: "acknowledged", acked_via: "voice", acked_by: "stacey", acked_at: at(9) }))).toBe(
      "Stacey said “got it” today at 9:00 AM.",
    );
    expect(reminderEnded(r({ status: "acknowledged", acked_via: "voice", acked_at: at(9) }))).toBe(
      "An unknown voice said “got it” today at 9:00 AM.",
    );
    expect(reminderEnded(r({ status: "acknowledged", acked_via: "web", acked_at: at(9) }))).toBe(
      "Got it on this page today at 9:00 AM.",
    );
    expect(reminderEnded(r({ status: "acknowledged", acked_via: "telegram", acked_by: "alon", acked_at: at(9) }))).toBe(
      "Alon said “got it” on Telegram today at 9:00 AM.",
    );
    expect(reminderEnded(r({ status: "said", channel: "telegram", last_said: at(9) }))).toBe(
      "Sent on Telegram today at 9:00 AM.",
    );
    expect(reminderEnded(r({ status: "said", last_said: at(9) }))).toBe("Said today at 9:00 AM.");
    expect(reminderSetVia(r({ set_via: "telegram" }))).toBe("set on Telegram");
    const telegramTimer = { kind: "timer", for_name: null, from_name: "alon", channel: "telegram" } as const;
    expect(reminderFor(r(telegramTimer))).toBe("Timer for Alon");
    expect(reminderFor(r({ ...telegramTimer, channel: "voice" }))).toBe("Timer for whoever's there, from Alon");
    expect(reminderWhere(r({ channel: "telegram" }))).toBe(" It's sent on Telegram, not said aloud.");
    expect(reminderWhere(r({ channel: "telegram", status: "said" }))).toBe("");
    expect(reminderWhere(r({ channel: "phone" }))).toBe(" TARS calls their phone with it.");
    expect(reminderEnded(r({ status: "acknowledged", acked_via: "phone", acked_by: "robin", acked_at: at(9) }))).toBe(
      "Robin was told on a call today at 9:00 AM.",
    );
    expect(reminderWhere(r({}))).toBe("");
    expect(reminderEnded(r({ status: "missed", tries: 1 }))).toBe("Missed. Said 1 time and nobody said “got it”.");
    expect(reminderEnded(r({ status: "cancelled", due: at(9) }))).toBe("Stopped. It was due today at 9:00 AM.");
    const timer = { kind: "timer" as const, repeat_every_s: 10 };
    expect(reminderNow(r({ ...timer, status: "waiting", due: at(9, 58), tries: 12 }))).toBe("Ringing since 9:58 AM");
    expect(reminderEnded(r({ ...timer, status: "missed", tries: 90 }))).toBe(
      "Missed. It rang for 15 minutes and nobody turned it off.",
    );
    vi.useRealTimers();
  });
  it("says who it's for and from", () => {
    expect(reminderFor(r({}))).toBe("Message for Stacey, from Alon");
    expect(reminderFor(r({ kind: "timer", for_name: null, from_name: null }))).toBe("Timer for whoever's there");
    expect(personName(" mary  ann ")).toBe("Mary Ann");
  });
});

describe("format", () => {
  it("says how long an answer took, who wrote it, and why it failed", () => {
    const base = { id: 1, ts: 0, role: "tars", text: "Late." } as const;
    expect(timingLine({ ...base, timings: { total: 1.43, stt: 0.1 }, answered_by: "quick" })).toBe(
      "Took 1.4 s from the end of speech to the first sound: 0.10 s to write down what was said. " +
        "Answered by the quick model (Qwen).",
    );
    expect(timingLine({ ...base, answered_by: "fallback", error: "APITimeoutError" })).toBe(
      "Answered by OpenAI, as a backup. The error was “APITimeoutError”.",
    );
    expect(timingLine(base)).toBe("");
    expect(failedLine({ ...base, failed_at: "tts" })).toBe("Failed while saying the answer.");
    expect(failedLine(base)).toBe("");
  });
  it("says what TARS heard and whose voice it was", () => {
    const wake = { event_id: 1, heard: "hey [unk]", confidence: 0.18, outcome: "ask", label: null, cluster_id: 3 };
    expect(wakeLine({ ...wake, outcome: "answer" } as never, { name: "Alon", known: true })).toBe(
      "TARS heard “hey …” and was 18% sure. It recognised Alon by voice.",
    );
    expect(wakeLine(wake as never, { name: null, known: false })).toBe(
      "TARS heard “hey …”, was only 18% sure, so it asked “Did you call me?” first. It didn't recognise the voice.",
    );
  });
  it("ends a sentence once", () => {
    expect(sentence("a request followed")).toBe("A request followed.");
    expect(sentence("they answered “Did you call me?”")).toBe("They answered “Did you call me?”");
  });
  it("sizes files", () => {
    expect([fmtSize(null), fmtSize(900), fmtSize(356352), fmtSize(12884901)]).toEqual([
      "",
      "900 B",
      "348 KB",
      "12.3 MB",
    ]);
  });
  it("says whether a test got better, counting fewer false answers as better", () => {
    expect(metricChange({ name: "hey TARS", current: "9 of 12", candidate: "11 of 12" })?.verdict).toBe("better");
    expect(metricChange({ name: "TV", current: "1.8%", candidate: "2.4%", lower_is_better: true })?.verdict).toBe(
      "worse",
    );
    expect(metricChange({ name: "TV", current: "0.0", candidate: "0.0", lower_is_better: true })?.verdict).toBe("same");
    expect(metricChange({ name: "odd", current: "n/a", candidate: "1" })).toBeNull();
  });
});

describe("the Status page", () => {
  const NOW = 1_800_000_000;
  const proc = (x: Partial<ProcessHealth>): ProcessHealth => ({
    name: "assistant",
    label: "The assistant",
    running: true,
    started: NOW - 3 * 86400,
    beat: NOW - 12,
    version: "9bc2ba5",
    unit_state: "active",
    ...x,
  });
  it("says how long, in the unit that reads best", () => {
    expect([duration(40), duration(12 * 60), duration(5 * 3600), duration(3 * 86400)]).toEqual([
      "40 seconds",
      "12 minutes",
      "5 hours",
      "3 days",
    ]);
    expect([ago(NOW - 3, NOW), ago(NOW - 600, NOW)]).toEqual(["just now", "10 minutes ago"]);
    expect(fmtSize(58 * 1073741824)).toBe("58.0 GB");
  });
  it("says a process is running, stopped, or never seen, and flags all but the first", () => {
    expect(processLine(proc({}), NOW)).toEqual({ text: "Running for 3 days, commit 9bc2ba5", bad: false });
    expect(processLine(proc({ unit_state: null, version: "" }), NOW).text).toBe("Running for 3 days");
    expect(processLine(proc({ running: false, beat: NOW - 7200, unit_state: "failed" }), NOW)).toEqual({
      text: "Stopped: last heard from 2 hours ago; systemd says failed",
      bad: true,
    });
    expect(processLine(proc({ running: false, beat: null, started: null, unit_state: null }), NOW)).toEqual({
      text: "Not seen running",
      bad: true,
    });
  });
  it("flags a service's own trouble, but not a status page it couldn't read", () => {
    const page = (indicator: StatusPage["indicator"], description: string) => ({ indicator, description, url: "" });
    expect(pageLine(page("none", "All Systems Operational"))).toEqual({ text: "All Systems Operational", bad: false });
    expect(pageLine(page("minor", "Partially Degraded Service")).bad).toBe(true);
    expect(pageLine(page("unknown", "Couldn't read it (ConnectError)"))).toEqual({
      text: "Couldn't read it (ConnectError)",
      bad: false,
    });
    expect(pageLine(null)).toEqual({ text: "No status page", bad: false });
  });
  it("says this month's use against the cap, flagged from 80%", () => {
    const month = (cost: number, cap: number) => ({
      month: "2026-11",
      cost,
      cap,
      checked: "2026-11-13",
      unpriced: 0,
      unreported: 0,
      by_service: [],
      by_person: [],
    });
    expect(usageLine(month(3.421, 0))).toEqual({ text: "$3.42 so far in November", bad: false });
    expect(usageLine(month(5, 20))).toEqual({
      text: "$5.00 of the $20.00 cap for November (25%), $15.00 left",
      bad: false,
    });
    expect(usageLine(month(17, 20)).bad).toBe(true);
    expect(usageLine(month(21, 20)).text).toBe(
      "$21.00 of the $20.00 cap for November (105%): the paid services are off until the month ends",
    );
    expect([dollars(0), dollars(0.004), dollars(0.006)]).toEqual(["$0.00", "under $0.01", "$0.01"]);
  });
  it("names a room, and says whether its body is here or since when it's gone", () => {
    expect(roomName("living room")).toBe("Living room");
    const body = { room: "bedroom", device: "bedroom-3f9a1c", kind: "pi", last_seen: NOW - 7200 };
    expect(bodyLine({ ...body, connected: true, since: NOW - 7200 }, NOW)).toEqual({
      text: "Connected for 2 hours",
      bad: false,
    });
    expect(bodyLine({ ...body, connected: false, since: NOW - 600 }, NOW)).toEqual({
      text: "Gone for 10 minutes",
      bad: true,
    });
    expect(bodyLine({ ...body, connected: false, since: null }, NOW).text).toBe(
      "Not connected; last connected 2 hours ago",
    );
    expect(bodyLine({ ...body, connected: false, since: null, last_seen: null }, NOW).text).toBe("Never connected yet");
  });
  it("says what to do about a check, the backup's or a service's, only when it isn't fine", () => {
    const fix = "systemctl --user start voice-assistant-backup";
    expect(checkLine({ name: "The timer", status: "ok", detail: "running", fix })).toEqual({
      mark: "✓",
      text: "running",
      fix: "",
      bad: false,
    });
    expect(checkLine({ name: "The last pass", status: "fail", detail: "Access Denied", fix })).toEqual({
      mark: "✗",
      text: "Access Denied",
      fix,
      bad: true,
    });
    expect(checkLine({ name: "The last pass", status: "warn", detail: "no pass has run yet", fix }).bad).toBe(true);
  });
  it("says the machine's numbers in words", () => {
    const gb = 1073741824;
    const m = { disk_total: 58 * gb, disk_free: 37 * gb, cpu_percent: 13.6, load: [0.42, 0.5, 0.48], cores: 4 };
    expect(diskLine(m as MachineHealth)).toBe("37.0 GB free of 58.0 GB (36% used)");
    expect(processorLine(m as MachineHealth)).toBe("14% busy; load 0.42, 0.5, 0.48 on 4 cores");
  });
});

describe("loading", () => {
  const item = (id: number, seen: boolean) => ({ id, seen }) as Item;
  const ev = (id: number, follow: TarsEvent["follow"], label: TarsEvent["label"]) =>
    ({ id, follow, label }) as TarsEvent;
  const convs = [
    { id: 1, turns: [{ id: 10, items: [item(7, false), 8] }, { id: 11 }] },
  ] as unknown as ApiConversation[];

  it("keeps each sent item once, and ids in the turns", () => {
    const { convs: c, items } = normalize(convs, [item(8, true)]);
    expect(c[0].turns[0].items).toEqual([7, 8]);
    expect(items.map(i => i.id)).toEqual([8, 7]);
  });

  it("a reload shows only what the last Refresh showed, as it is now", () => {
    const first = { ...normalize(convs, []), events: [ev(1, "said_nothing", null), ev(2, "asked", null)] };
    const snap = snapshotOf(first);
    expect([...snap.newItems]).toEqual([7]);
    expect([...snap.review]).toEqual([1]);
    const laterConvs = [
      { id: 1, turns: [{ id: 10 }, { id: 11 }, { id: 12 }] },
      { id: 2, turns: [] },
    ];
    const later = normalize(laterConvs as unknown as ApiConversation[], [item(7, true), item(9, false)]);
    const shown = within(snap, { ...later, events: [ev(1, "said_nothing", "real"), ev(3, null, null)] });
    expect(shown.convs.map(c => [c.id, c.turns.map(t => t.id)])).toEqual([[1, [10, 11]]]);
    expect(shown.items.map(i => [i.id, i.seen])).toEqual([[7, true]]);
    expect(shown.events.map(e => [e.id, e.label])).toEqual([[1, "real"]]);
  });
});

describe("the person filter", () => {
  const voice = (id: number, name: string | null, kind: Cluster["kind"] = "person") =>
    ({ id, name, kind, size: 1, samples: [] }) as Cluster;
  const state = (person: State["person"], clusters: Cluster[]): State => ({ ...get(), person, clusters });
  const alon = voice(1, "Alon");
  const stacey = voice(2, "Stacey");

  it("Home applies a person only with two or more people, and never Household", () => {
    expect(personShown(state(1, [alon, stacey]), false)).toBe(1);
    expect(personShown(state(1, [alon]), false)).toBe("all");
    expect(personShown(state("household", [alon, stacey]), false)).toBe("all");
  });
  it("Sent applies one person, or Household", () => {
    expect(personShown(state(1, [alon]), true)).toBe(1);
    expect(personShown(state("household", [alon]), true)).toBe("household");
  });
  it("a voice that's no longer a named person matches nothing", () => {
    expect(personShown(state(3, [alon, stacey, voice(3, null)]), true)).toBe("all");
    expect(personShown(state(4, [alon, stacey, voice(4, "TV", "not_person")]), true)).toBe("all");
  });
  it("household things are only under Household, and a person's only under them", () => {
    const house = { scope: "household", for: { cluster_id: 1, name: "Alon" } } as Item;
    const mine = { scope: "person", for: { cluster_id: 1, name: "Alon" } } as Item;
    expect([forPerson(house, "household"), forPerson(house, 1), forPerson(house, "all")]).toEqual([true, false, true]);
    expect([forPerson(mine, "household"), forPerson(mine, 1), forPerson(mine, 2)]).toEqual([false, true, false]);
  });
});

describe("changes", () => {
  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it("reach the server one at a time, in the order they were made, even when the first is slow", async () => {
    const arrived: string[] = [];
    vi.stubGlobal("fetch", async (path: string) => {
      if (path === "/first") await new Promise(r => setTimeout(r, 30));
      arrived.push(path);
      return new Response("{}");
    });
    const before = writesMade();
    await Promise.all([post("/first"), post("/second")]);
    await writesDone();
    expect(arrived).toEqual(["/first", "/second"]);
    expect(writesMade() - before).toBe(2);
  });

  it("a failed change says why, from a JSON detail or a plain-text body", async () => {
    vi.stubGlobal("fetch", async (path: string) =>
      path === "/json"
        ? new Response(JSON.stringify({ detail: "no such voice" }), { status: 404 })
        : new Response("changes can only come from the TARS page itself", { status: 403 }),
    );
    await expect(post("/json")).rejects.toThrow("no such voice");
    await expect(post("/text")).rejects.toThrow("changes can only come from the TARS page itself");
  });
});

describe("the demo's automatic labels", () => {
  const demoEvent: Parameters<typeof demoAuto>[0] = {
    id: 1,
    ts: 1000,
    kind: "wake",
    outcome: "answer",
    wake_score: 0.9,
    heard: "hey tars",
    confidence: 0.9,
    transcript: null,
    follow: null,
    cluster_id: null,
    cluster_pinned: false,
    label: null,
    has_wake_audio: true,
    has_request_audio: false,
  };
  const wake = (outcome: TarsEvent["outcome"], follow: TarsEvent["follow"], transcript: string | null = null) => ({
    ...demoEvent,
    outcome,
    follow,
    transcript,
  });
  const label = (e: typeof demoEvent, answered: number[] = []) => demoAuto(e, answered)[0];

  it("follow what happened next, as the server's do (tests/test_events.py)", () => {
    expect(label(wake("answer", "asked"))).toBe("real");
    expect(label(wake("ask", "said_nothing"))).toBe("not_real");
    expect(label(wake("ignore", null))).toBe("not_real");
    expect(label(wake("answer", "not_for_us"))).toBe("not_real");
    expect(label(wake("answer", null, "what's the weather"))).toBe("real"); // and then TARS couldn't answer
    expect(demoAuto(wake("ask", null, "yes, what's the time"), [])).toEqual([
      "real",
      "they answered “Did you call me?”",
    ]);
    expect(demoAuto(wake("answer", "said_nothing"), [])).toEqual([null, "it woke, but nobody spoke"]);
  });

  it("count a request as a real wake only if the check heard the name", () => {
    expect(label({ ...wake("answer", "asked"), heard: "hey darts" })).toBe("real");
    expect(demoAuto({ ...wake("answer", "asked"), heard: "hey bars" }, [])).toEqual([
      null,
      "a request followed, but the double-check didn't hear the name: maybe the TV",
    ]);
    expect(label({ ...wake("ask", "asked"), heard: "hey bars" })).toBe("real"); // they answered "Did you call me?"
    expect(["guitars", "[unk] stars", "hey tars"].every(demoHeardName)).toBe(true);
    expect(["hey bars", "tara", "[unk]", null].some(demoHeardName)).toBe(false);
  });

  it("count a near-miss right before a real wake as a missed hey TARS", () => {
    const nearMiss = { ...demoEvent, kind: "near_miss" as const, outcome: null, ts: 1000 };
    expect(label(nearMiss, [1003])).toBe("real");
    expect(label(nearMiss, [1009])).toBe("real"); // within 10 s, as events.MISSED_WINDOW_S
    expect(demoAuto(nearMiss, [1011])).toEqual([null, "it never woke up"]);
    expect(demoAuto(nearMiss, [2000])).toEqual([null, "it never woke up"]);
  });
});

describe("a load where some endpoints fail", () => {
  const ok = <T>(value: T): PromiseSettledResult<T> => ({ status: "fulfilled", value });
  const no = (why: string): PromiseSettledResult<never> => ({ status: "rejected", reason: new Error(why) });
  const last = {
    events: [1],
    clusters: [2],
    models: "m",
    status: "s",
    convs: [3],
    items: [4],
    reminders: "r",
    skills: "k",
    devices: "d",
    memories: "y",
  };
  const answers = { events: ok([10]), clusters: ok([20]), models: ok("M"), status: ok("S"), convs: ok([30]) };

  it("keeps what failed as it last loaded, and says why", () => {
    const { data, failed } = settle(
      { ...answers, items: no("HTTP 500"), reminders: ok("R"), skills: ok("K"), devices: ok("D"), memories: ok("Y") },
      last,
    );
    expect(data).toEqual({
      events: [10],
      clusters: [20],
      models: "M",
      status: "S",
      convs: [30],
      items: [4],
      reminders: "R",
      skills: "K",
      devices: "D",
      memories: "Y",
    });
    expect(failed).toEqual({ items: "HTTP 500" });
  });

  it("is unreachable only when nothing answered", () => {
    const none = {
      events: no("events timed out"),
      clusters: no("clusters timed out"),
      models: no("models timed out"),
      status: no("status timed out"),
      convs: no("convs timed out"),
      items: no("items timed out"),
      reminders: no("reminders timed out"),
      skills: no("skills timed out"),
      devices: no("devices timed out"),
      memories: no("memories timed out"),
    };
    expect(() => settle(none, last)).toThrow("events timed out");
  });

  it("names what failed, and why", () => {
    expect(loadFailures({ items: "HTTP 500", status: "HTTP 502" })).toEqual([
      { part: "items", what: "what TARS sent", why: "HTTP 500" },
      { part: "status", what: "what's set up", why: "HTTP 502" },
    ]);
    expect(loadFailures({})).toEqual([]);
  });
});

describe("Review's agree with all", () => {
  it("says how the guesses split, the commoner answer first, or that they're all one", () => {
    expect(answerSplit({ real: 1, not_real: 6 })).toBe("6 “Not it” and 1 “hey TARS”");
    expect(answerSplit({ real: 3, not_real: 2 })).toBe("3 “hey TARS” and 2 “Not it”");
    expect(answerSplit({ real: 0, not_real: 133 })).toBe("All 133 “Not it”");
    expect(answerSplit({ real: 2, not_real: 0 })).toBe("All 2 “hey TARS”");
  });
});

describe("Review's filter by TARS's guess", () => {
  const wake = (auto_label: TarsEvent["auto_label"], label: TarsEvent["label"] = null) =>
    ({ auto_label, label }) as TarsEvent;
  it("keeps the wakes TARS guessed yes, no, or didn't guess, even once answered", () => {
    const wakes = [wake("real"), wake("not_real"), wake("not_real", "real"), wake(null)];
    const kept = (g: Parameters<typeof byGuess>[1]) => wakes.filter(e => byGuess(e, g));
    expect(kept("all")).toEqual(wakes);
    expect(kept("yes")).toEqual([wakes[0]]);
    expect(kept("no")).toEqual([wakes[1], wakes[2]]);
    expect(kept("none")).toEqual([wakes[3]]);
  });
});

describe("tabIn", () => {
  it("reads the page from a link's query, Home when there's none or it isn't a page", () => {
    expect(tabIn("?tab=reminders")).toBe("reminders");
    expect(tabIn("?demo&tab=talk")).toBe("talk");
    expect(tabIn("")).toBe("home");
    expect(tabIn("?tab=nope")).toBe("home");
  });
});
