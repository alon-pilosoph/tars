/* The page's link parameters, for linking to a view:

   ?tab=home|sent|review|reminders|skills|devices|memory|voices|models|status|talk|panel     ?person=all|household|<voice id>
   ?guess=yes|no|none   Review: only the wakes TARS guessed were for it, weren't, or didn't guess
   ?conv=<id>     that conversation, open and scrolled to
   ?item=<id>     scrolled to that item
   ?demo          built-in sample data, no server; demoParams.ts adds more parameters for the screenshot tests */

export type Tab =
  | "home"
  | "sent"
  | "review"
  | "reminders"
  | "skills"
  | "devices"
  | "memory"
  | "voices"
  | "models"
  | "status"
  | "talk"
  | "panel";
export type PersonFilter = "all" | "household" | number;
export type GuessFilter = "all" | "yes" | "no" | "none";

const TABS: Tab[] = [
  "home",
  "sent",
  "review",
  "reminders",
  "skills",
  "devices",
  "memory",
  "voices",
  "models",
  "status",
  "talk",
  "panel",
];
/** The pages about what TARS hears, which a chat-only home ([audio] enabled = false) doesn't have. */
export const HEARING: Tab[] = ["review", "voices", "models"];

export const PARAMS = new URLSearchParams(location.search);
export const idParam = (v: string | null | undefined) => (v && /^\d+$/.test(v) ? Number(v) : null);
export const oneOf = <T extends string>(v: string | null | undefined, options: readonly T[]) =>
  options.includes(v as T) ? (v as T) : null;

function personParam(v: string | null): PersonFilter {
  if (v === "household") return "household";
  return idParam(v) ?? "all";
}

/** The page a link's query (location.search) is for. */
export const tabIn = (search: string): Tab => oneOf(new URLSearchParams(search).get("tab"), TABS) ?? "home";

export const DEMO = PARAMS.has("demo");
export const LINK = {
  tab: tabIn(location.search),
  person: personParam(PARAMS.get("person")),
  guess: oneOf(PARAMS.get("guess"), ["yes", "no", "none"] as const) ?? ("all" as GuessFilter),
  conv: idParam(PARAMS.get("conv")),
  item: idParam(PARAMS.get("item")),
};

export function linkTo(q: Record<string, string | number> = {}) {
  const p = new URLSearchParams();
  if (DEMO) p.set("demo", PARAMS.get("demo") || "");
  for (const [k, v] of Object.entries(q)) p.set(k, String(v));
  return "?" + p.toString().replace(/^demo=(&|$)/, "demo$1");
}
