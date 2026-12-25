/* Who's in the fish tank, in words. */

/** Names that are the same for one and many, besides those ending in "fish". */
const SAME = new Set(["koi", "tuna", "trout", "squid", "discus", "chromis"]);
/** The package's short names, as people say them. */
const NAMES: Record<string, string> = {
  hatchet: "hatchetfish",
  lantern: "lanternfish",
  viper: "viperfish",
  puffer: "pufferfish",
  moray: "moray eel",
  "whale-shark": "whale shark",
};
const MANY: Record<string, string> = { octopus: "octopuses" };

const many = (name: string) => MANY[name] ?? (SAME.has(name) || name.endsWith("fish") ? name : `${name}s`);

/** `cast` as TARS gives it, a name each and the school last ("koi", "koi", "4 minnow"): "2 koi and 4 minnows". */
export function whoIsIn(cast: string[]): string {
  const counts = new Map<string, number>();
  for (const one of cast) {
    const school = one.match(/^(\d+) (.+)$/);
    const short = school ? school[2] : one;
    const name = NAMES[short] ?? short;
    counts.set(name, (counts.get(name) ?? 0) + (school ? Number(school[1]) : 1));
  }
  const parts = [...counts].map(([name, n]) =>
    n > 1 ? `${n} ${many(name)}` : `${/^[aeiou]/.test(name) ? "an" : "a"} ${name}`,
  );
  const last = parts.pop();
  return parts.length ? `${parts.join(", ")} and ${last}` : (last ?? "");
}
