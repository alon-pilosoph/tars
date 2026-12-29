/* The API's responses: only the fields the page reads. */

export type Label = "real" | "not_real";
export type Outcome = "answer" | "ask" | "ignore";

export interface TarsEvent {
  id: number;
  ts: number;
  kind: "wake" | "near_miss";
  outcome: Outcome | null;
  wake_score: number | null;
  heard: string | null;
  confidence: number | null;
  transcript: string | null;
  follow: "asked" | "said_nothing" | "not_for_us" | null;
  cluster_id: number | null;
  cluster_pinned: boolean;
  label: Label | null;
  auto_label: Label | null;
  auto_reason: string | null;
  has_wake_audio: boolean;
  has_request_audio: boolean;
}

export interface VoiceSample {
  event_id: number;
  transcript: string | null;
}

/** A request the Voices page shows: what was said, where (its room's mic) and when. */
export interface Heard {
  event_id: number;
  ts: number;
  room: string;
  transcript: string;
}

/** Someone TARS knows by voice: how much it heard them on each mic, what may be someone else's, and their newest. */
export interface Person {
  id: number;
  name: string;
  requests: number;
  mics: { room: string; requests: number }[];
  check: Heard[];
  shown: Heard[];
}

export interface PeoplePage {
  people: Person[];
  ask: (Heard & { guess: { id: number; name: string } | null })[];
  enroll_at: number;
}

export interface Cluster {
  id: number;
  name: string | null;
  kind: "person" | "not_person" | "unknown";
  size: number;
  samples: VoiceSample[];
}

export interface Metric {
  name: string;
  current: string;
  candidate: string;
  lower_is_better?: boolean; // e.g. false answers; absent means higher is better
}

export interface Version {
  version: string;
  ts: number;
  active: boolean;
  note: string;
}

/** The wake model and double-check in use. */
export interface ActivePair {
  version: string;
  wake_model: string;
  threshold: number;
  check_model: string | null; // null: no double-check model, a plain phrase match
  check_window_s: number;
  replaced: string | null;
}

export interface ModelsInfo {
  active: ActivePair | null; // null when the server doesn't know which models it listens with
  results: Metric[] | null; // how the pair in use tested against the one it replaced
  history: Version[];
  problem?: string | null; // why the saved version history is being ignored
  learning: { real: number; not_real: number; missed: number; to_review: number }; // since the pair in use
  listeners?: Listener[]; // what TARS hears through: this machine's microphone first, then each body
}

/** A microphone TARS hears "hey TARS" through (listeners.py), with its last week of wakes. */
export interface Listener {
  name: string; // its room
  kind: string; // "this machine", or the body's kind ("atom", "pi")
  model: string; // the wake model: a file here, or a body's own as "<kind>:<firmware>"
  on_device: boolean; // the body runs the wake word itself: changed by flashing it, not here
  last_seen: number | null; // when the body last connected; null for this machine
  wakes: number;
  answered: number;
}

export interface Status {
  aloud: boolean; // TARS has its microphone and speaker here; false: a chat-only home, with no pages about hearing
  talk?: boolean; // [bodies] is on: the Talk page can be a body of TARS's
  clustering: boolean;
  enroll_at: number; // requests a named voice needs before TARS builds its voiceprint
  health: boolean; // the Status page is there
  panel?: boolean; // an LED panel ([[home.devices]] kind = "display" with a host): the Panel page is there
}

/* What /api/health answers, as health.py's Report has it. */

/** One of TARS's processes, from the heartbeat it writes every 30 s. */
export interface ProcessHealth {
  name: "assistant" | "web" | "telegram";
  label: string;
  running: boolean;
  started: number | null;
  beat: number | null; // its last heartbeat; null: never seen
  version: string; // the git commit it runs
  unit_state: string | null; // its systemd unit's; null: no systemd to ask (a Mac)
}

export type CheckStatus = "ok" | "warn" | "fail";

/** A service's own status page; "unknown" when it couldn't be read, and the description says why. */
export interface StatusPage {
  indicator: "none" | "minor" | "major" | "critical" | "maintenance" | "unknown";
  description: string;
  url: string;
}

/** One line of --check: a service, or the backup's last pass or its timer. */
export interface CheckLine {
  name: string;
  status: CheckStatus;
  detail: string;
  fix: string;
}

/** A cloud service (or Home Assistant), asked with TARS's key, and as its own status page says it is. Keys that
    can't run TARS are one service, "API keys", that failed. */
export interface ServiceHealth extends CheckLine {
  page: StatusPage | null;
}

export interface MachineHealth {
  host: string;
  system: string;
  python: string;
  cpu_percent: number;
  cores: number;
  load: [number, number, number];
  memory_total: number;
  memory_used: number;
  temperature_c: number | null; // null: the machine doesn't say (a Mac)
  hot: boolean;
  throttled: string[] | null; // a Pi's power and heat warnings; null: not a Pi
  disk_total: number;
  disk_free: number;
  disk_low: boolean; // as --check has it
  uptime_s: number;
}

export interface UsageLine {
  name: string; // "openai gpt-6-luna", or a person ("": nobody known)
  calls: number;
  cost: number;
  unpriced: number; // calls with no price in prices.toml, not in `cost`
}

export interface MonthUsage {
  month: string; // YYYY-MM
  cost: number;
  cap: number; // 0: none
  checked: string; // when prices.toml's prices were checked
  unpriced: number;
  unreported: number;
  by_service: UsageLine[];
  by_person: UsageLine[];
}

export interface BodyHealth {
  room: string;
  device: string;
  kind: string;
  connected: boolean;
  since: number | null; // when it connected or went; null: not since TARS started
  last_seen: number | null; // when it last connected
}

export interface Health {
  now: number;
  processes: ProcessHealth[];
  today: { wakes: number; answers: number; failed: number; last_wake: number | null };
  services: ServiceHealth[];
  services_asked: number;
  backup: CheckLine[] | null; // null: the backup is off
  usage: MonthUsage | null; // null: it couldn't be added up
  bodies: BodyHealth[]; // the paired network bodies; [] with none
  machine: MachineHealth;
}

export interface Speaker {
  cluster_id: number | null;
  name: string | null;
}

export interface Entry {
  text: string;
  done: boolean;
}

export interface Item {
  id: number;
  ts: number;
  kind: "link" | "note" | "list" | "file";
  title: string;
  scope: "person" | "household";
  for: Speaker | null;
  seen: boolean;
  conversation_id: number | null;
  url?: string | null; // a link's page, or where a file downloads from
  site?: string | null;
  description?: string | null;
  body?: string | null;
  entries?: Entry[];
  name?: string | null;
  mime?: string | null;
  size?: number | null;
  preview?: string | null;
}

export interface Turn {
  id: number;
  ts: number;
  role: "person" | "tars";
  text: string;
  // person turns
  has_audio?: boolean;
  speaker?: Speaker | null;
  corrected_text?: string | null;
  not_for_tars?: boolean;
  // tars turns
  rating?: "good" | "bad" | null;
  items?: number[]; // ids into State.items (the API sends whole items; load() keeps just their ids)
  timings?: Timings | null; // seconds by stage, as in the assistant's log
  answered_by?: AnsweredBy | null;
  failed_at?: FailedAt | null; // where answering failed, if it did
  error?: string | null;
}

export interface Timings {
  greet?: number; // from the wake word to the first sound of "Yes <name>"
  end_of_speech?: number; // the silence waited through
  head_start?: number; // how long before the end of the turn the brain was asked; 0 when only after it
  stt?: number;
  llm?: number; // to the brain's first sentence
  tts?: number; // from that sentence to the voice's first audio
  total?: number; // from the end of speech to the first sound
}

export type AnsweredBy = "quick" | "look_up" | "ponder" | "fallback" | "openai" | "pi";
export type FailedAt = "stt" | "llm" | "tts" | "other";

export type ApiTurn = Omit<Turn, "items"> & { items?: (Item | number)[] };

export interface ConversationWake {
  event_id: number;
  heard: string | null;
  confidence: number | null;
  outcome: Outcome | null;
  label: Label | null;
  cluster_id: number | null;
  has_request_audio: boolean;
}

export interface Conversation {
  id: number;
  started: number;
  via: "telegram" | null; // null: by voice
  room: string | null; // where it was held, with rooms; null before them, or with one
  speaker: Speaker | null;
  wake: ConversationWake | null;
  turns: Turn[];
}

export type ApiConversation = Omit<Conversation, "turns"> & { turns: ApiTurn[] };

export type ReminderKind = "timer" | "reminder" | "message";
export type ReminderStatus = "scheduled" | "waiting" | "acknowledged" | "said" | "missed" | "cancelled";

export interface Reminder {
  id: number;
  created: number;
  kind: ReminderKind;
  text: string | null; // a timer's optional label
  for_name: string | null; // null: whoever is there
  from_name: string | null;
  set_via: "voice" | "web" | "telegram";
  conversation_id: number | null; // where it was set, by voice
  due: number | null; // null: when for_name's voice is next heard
  needs_ack: boolean;
  repeat_every_s: number;
  max_tries: number;
  status: ReminderStatus;
  tries: number;
  next_at: number | null;
  last_said: number | null;
  acked_at: number | null;
  acked_by: string | null; // the recognized voice; null: an unknown voice, or the page
  acked_via: "voice" | "web" | "telegram" | "phone" | null;
  channel: "voice" | "telegram" | "phone"; // where it's said: aloud at home, in its person's Telegram chat, or on a call
  says: string; // what TARS says
}

export interface RemindersInfo {
  enabled: boolean;
  reminders: Reminder[];
  voices: string[]; // names TARS knows by voice: only they can be waited for
  defaults: { repeat_every_min: number; max_tries: number; timer_ring_min: number } | null;
}

/** What the page sends to set one. */
export interface NewReminder {
  kind: ReminderKind;
  text: string | null;
  for_name: string | null;
  from_name: string | null;
  due: number | null;
  when_back: boolean;
  needs_ack: boolean;
  repeat_every_min: number | null;
  max_tries: number | null;
}

/** A device TARS works, as the Devices page shows it (devices.Keeper.page): added by talking to TARS. */
export interface Device {
  id: number;
  name: string;
  label: string | null; // how it's written for people, when that isn't its name
  what: string; // "light", "AC or heating"
  entity: string | null; // its Home Assistant id
  added: number;
  person: string | null; // who had TARS add it; null: from the config
  by_hand: boolean; // a lock: never changed from here
  renames: boolean;
  skills: string[]; // the ones that use it
}

export interface DevicesInfo {
  devices: Device[];
  can_change: boolean; // whether who's looking may
}

/** A skill, as the Skills page shows it (skills.Skills.page): taught by talking to TARS. */
export interface Skill {
  id: number;
  name: string;
  instructions: string;
  when: string; // what it's for, so it's found by more than its name
  owner: string; // a person's name, or "household"
  household: boolean;
  runs_by_itself: string; // "at 19:55 every day", "when stacey comes home"; "" for only when asked
  say: "aloud" | "chat";
  paused: boolean;
  before: string; // as it was taught, once TARS dropped a question always answered the same; "" when it hasn't
}

/** Something TARS knows about a person or the household (memory.Memory.page). */
export interface Memory {
  id: number;
  person: string; // "" for the household's
  kind: "style" | "like" | "fact" | "person" | "thread";
  about: string;
  text: string;
  guessed: boolean; // noticed by TARS, not said
  due: number | null; // a thread: when it happens
  until: number | null;
  source: string; // voice | chat | web | look back | moved
  created: number;
  conversation: number | null; // the one it came from, if it's known and still kept
  heard: string | null; // what was said there
  heard_from: string | null;
  history: { text: string; replaced: number }[]; // what it replaced, newest first
}

/** Something TARS was told never to learn again. */
export interface NeverLearn {
  id: number;
  person: string;
  about: string;
  text: string;
  at: number;
}

export interface MemoriesInfo {
  memories: Memory[];
  never: NeverLearn[];
}

/** A skill that ran by itself. */
export interface SkillRun {
  id: number;
  name: string;
  owner: string;
  at: number;
  why: string; // "at 19:55", "Stacey just came home"
  said: string; // "" when there was nothing to do
}

export interface SkillsInfo {
  skills: Skill[];
  runs: SkillRun[];
}
