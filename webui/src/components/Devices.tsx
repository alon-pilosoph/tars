import { day, isRecent, longDate, personName } from "../format";
import { cap, removeDevice, renameDevice, useStore } from "../store";
import type { Device } from "../types";
import { Empty, PageHead } from "./Blocks";

const SUB = "What TARS works in the house, by the names you call them.";
const ADD = "To add one, tell TARS what you got: “I have a new lamp in the hall”.";

export function Devices() {
  const info = useStore().devices;
  if (!info) return <PageHead title="Devices" sub={SUB} />; // they never loaded: LoadErrors says why
  const { devices, can_change } = info;
  return (
    <>
      <PageHead title="Devices" sub={SUB} />
      {devices.length ? (
        <>
          <p className="r-meta skills-teach devices-add">{ADD}</p>
          <div className="rem-rows">
            {devices.map(d => (
              <DeviceRow key={d.id} d={d} canChange={can_change} />
            ))}
          </div>
        </>
      ) : (
        <Empty title="No devices yet" text={ADD} />
      )}
    </>
  );
}

const addedOn = (ts: number) => (isRecent(ts) ? day(ts).toLowerCase() : `on ${longDate(ts)}`);

function DeviceRow({ d, canChange }: { d: Device; canChange: boolean }) {
  return (
    <article className="rem skill" data-id={d.id}>
      <div className="rem-when skill-name">{d.label ?? cap(d.name)}</div>
      <div>
        <p className="says">{cap(d.what)}</p>
        {d.entity && <div className="r-meta device-entity">{d.entity}</div>}
        {d.skills.length > 0 && <div className="r-meta">{`Used by ${d.skills.join(", ")}.`}</div>}
        {d.person && <div className="r-meta">{`Added by ${personName(d.person)} ${addedOn(d.added)}.`}</div>}
        {d.by_hand && <div className="r-meta">A lock is only changed on the machine TARS runs on.</div>}
      </div>
      <div className="btns">
        {canChange && d.renames && (
          <button className="btn" onClick={() => renameDevice(d)}>
            Rename
          </button>
        )}
        {canChange && !d.by_hand && (
          <button className="btn ghost" onClick={() => removeDevice(d)}>
            Remove
          </button>
        )}
      </div>
    </article>
  );
}
