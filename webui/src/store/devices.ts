import { post } from "../api";
import type { Device } from "../types";
import { saveThenReload } from "./actions";
import { cap, confirm, prompt } from "./ui";

const BACK = "TARS restarts to use it, and is back in a moment.";

export async function renameDevice(d: Device) {
  const uses = d.skills.length ? ` These skills use it, and may need its new name: ${d.skills.join(", ")}.` : "";
  const new_name = await prompt({
    title: `Rename ${d.label ?? cap(d.name)}`,
    text: `It's what everyone calls it when they ask TARS.${uses}`,
    required: true,
    value: d.name,
    placeholder: "What you call it",
    maxLength: 40,
    ok: "Rename",
  });
  if (new_name && new_name !== d.name)
    await saveThenReload(
      () => post("/api/devices/rename", { name: d.name, new_name }),
      `It's ${cap(new_name)} now. ${BACK}`,
      { fail: "Couldn't rename it" },
    );
}

export async function removeDevice(d: Device) {
  const uses = d.skills.length ? ` These skills use it, and would stop working with it: ${d.skills.join(", ")}.` : "";
  const ok = await confirm({
    title: `Remove ${d.label ?? cap(d.name)}?`,
    text: `TARS won't work it any more. If it's in Home Assistant, it stays there.${uses} To have it back, tell TARS to undo it.`,
    ok: "Remove",
    no: "Keep it",
    danger: true,
  });
  if (ok)
    await saveThenReload(() => post("/api/devices/remove", { name: d.name }), `Removed. ${BACK}`, {
      fail: "Couldn't remove it",
    });
}
