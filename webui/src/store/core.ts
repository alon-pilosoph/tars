/* App state: one store the components read with useStore(); actions update it immutably. */
import { useSyncExternalStore } from "react";
import { flushSync } from "react-dom";
import { type GuessFilter, LINK, type PersonFilter, type Tab } from "../params";
import type {
  Cluster,
  Conversation,
  DevicesInfo,
  Health,
  Item,
  ModelsInfo,
  PeoplePage,
  RemindersInfo,
  MemoriesInfo,
  SkillsInfo,
  Status,
  TarsEvent,
  VoiceSample,
} from "../types";

export interface Toast {
  id: number;
  msg: string;
  undo?: () => void;
}

export type DialogState =
  | {
      kind: "confirm";
      title: string;
      text?: string;
      ok?: string;
      no?: string;
      danger?: boolean;
      resolve: (ok: boolean) => void;
    }
  | {
      kind: "prompt";
      title: string;
      label?: string; // the field's; "Name" if not said
      text?: string;
      placeholder: string;
      value?: string;
      ok?: string;
      required?: boolean;
      maxLength?: number;
      samples?: VoiceSample[];
      resolve: (value: string | null) => void;
    }
  | { kind: "merge"; id: number }
  | { kind: "note"; item: Item }
  | { kind: "image"; item: Item };

export type MenuTarget =
  { kind: "event" | "eventVoice" | "sampleVoice" | "voice" | "item" | "who"; id: number } | { kind: "more" };
export type MenuState = MenuTarget & { anchor: HTMLElement; sheet: boolean };

/** What the page showed at the last Refresh or page load. Reloads after your own actions only update these, so
    nothing appears or moves by itself and a card never vanishes from under your finger. */
export interface Snapshot {
  events: Set<number>;
  convs: Set<number>;
  turns: Set<number>;
  items: Set<number>;
  newItems: Set<number>;
  review: Set<number>;
}

/** What a load reads, an endpoint each: one that fails leaves the rest. */
export type LoadPart =
  "events" | "clusters" | "models" | "status" | "convs" | "items" | "reminders" | "skills" | "devices" | "memories";
/** The parts the last load couldn't get, with why. */
export type LoadErrors = Partial<Record<LoadPart, string>>;

export interface State {
  tab: Tab;
  person: PersonFilter;
  guess: GuessFilter; // Review's filter, by TARS's guess
  phase: "loading" | "ready" | "error";
  error: string;
  loadErrors: LoadErrors;
  events: TarsEvent[];
  clusters: Cluster[];
  models: ModelsInfo | null;
  status: Status;
  convs: Conversation[];
  items: Item[];
  reminders: RemindersInfo | null; // always as the server has them: they change by the minute
  memories: MemoriesInfo | null; // what TARS knows about people
  skills: SkillsInfo | null; // what TARS was taught, as the server has it: taught by talking, any time
  devices: DevicesInfo | null; // what TARS works in the house, changed by talking too
  health: Health | null; // the Status page's, loaded when it's shown, and with Refresh while it is
  healthError: string;
  people: PeoplePage | null; // the Voices page's, loaded the same way
  peopleError: string;
  snapshot: Snapshot;
  open: Set<number>; // conversations opened up, with their details
  moreTurns: Set<number>;
  lists: Set<number>; // lists shown with every entry
  edit: number | null; // the turn whose transcript is being corrected
  refreshing: boolean;
  reclustering: boolean;
  toast: Toast | null;
  dialog: DialogState | null;
  menu: MenuState | null;
}

let current: State = {
  tab: LINK.tab,
  person: LINK.person,
  guess: LINK.guess,
  phase: "loading",
  error: "",
  loadErrors: {},
  events: [],
  clusters: [],
  models: null,
  status: { aloud: true, clustering: false, enroll_at: 0, health: false, talk: false, panel: false },
  convs: [],
  items: [],
  reminders: null,
  skills: null,
  devices: null,
  memories: null,
  health: null,
  healthError: "",
  people: null,
  peopleError: "",
  snapshot: {
    events: new Set(),
    convs: new Set(),
    turns: new Set(),
    items: new Set(),
    newItems: new Set(),
    review: new Set(),
  },
  open: new Set(LINK.conv != null ? [LINK.conv] : []),
  moreTurns: new Set(),
  lists: new Set(LINK.item != null ? [LINK.item] : []),
  edit: null,
  refreshing: false,
  reclustering: false,
  toast: null,
  dialog: null,
  menu: null,
};
const subs = new Set<() => void>();
type Patch = Partial<State> | ((s: State) => Partial<State>);

export const get = () => current;
export function set(patch: Patch) {
  current = { ...current, ...(typeof patch === "function" ? patch(current) : patch) };
  subs.forEach(f => f());
}
/** Renders before returning, so the caller can scroll to or measure what changed. */
export const setNow = (patch: Patch) => flushSync(() => set(patch));
function subscribe(f: () => void) {
  subs.add(f);
  return () => {
    subs.delete(f);
  };
}
export const useStore = () => useSyncExternalStore(subscribe, get);
