import { del, post } from "../api";
import type { Skill } from "../types";
import { saveThenReload } from "./actions";
import { confirm } from "./ui";

export const pauseSkill = (sk: Skill, paused: boolean) =>
  saveThenReload(
    () => post(`/api/skills/${sk.id}/pause`, { paused }),
    paused ? `Paused. ${cap(sk.name)} won't run by itself until it's resumed.` : `${cap(sk.name)} is back on.`,
    { fail: paused ? "Couldn't pause it" : "Couldn't resume it" },
  );

export const putSkillBack = (sk: Skill) =>
  saveThenReload(
    () => post(`/api/skills/${sk.id}/put-back`, {}),
    `${cap(sk.name)} is as it was taught, and TARS won't change it.`,
    { fail: "Couldn't put it back" },
  );

export async function deleteSkill(sk: Skill) {
  const ok = await confirm({
    title: `Delete ${cap(sk.name)}?`,
    text: "TARS will forget it. To have it back, teach it again.",
    ok: "Delete",
    no: "Keep it",
    danger: true,
  });
  if (ok) await saveThenReload(() => del(`/api/skills/${sk.id}`), "Deleted.", { fail: "Couldn't delete it" });
}

const cap = (s: string) => s.charAt(0).toUpperCase() + s.slice(1);
