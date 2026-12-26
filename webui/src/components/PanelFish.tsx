import { type ReactNode, useEffect, useRef, useState } from "react";
import { getJson, post } from "../api";
import { whoIsIn } from "../fishTank";
import { fromBase64, said, usePanel } from "../panelTools";
import { DEMO } from "../params";

const LIVE_MS = 200; // the page's panel follows the real one this often, one look at a time
const ASK_MS = 5000; // who's in the tank, and whether it's on: someone may turn it on or off by voice

type Place = { name: string; title: string };
type Tank = { tank: string | null; cast: string[] };

const STILL = matchMedia("(prefers-reduced-motion: reduce)").matches;

/** A place's own little picture. In the demo, there's no server to ask for one. */
function usePictures(places: Place[]) {
  const [pictures, setPictures] = useState<Record<string, string>>({});
  useEffect(() => {
    if (!DEMO || !places.length) return;
    void import("../demo").then(async d => setPictures(await d.demoPlaces()));
  }, [places]);
  return (name: string) =>
    DEMO ? pictures[name] : `/api/panel/places/${encodeURIComponent(name)}/picture${STILL ? "?moving=false" : ""}`;
}

/** The fish tank: the real panel as it is now, a surprise or a place to pick, and food. */
export function PanelFish({
  panelOn,
  onProblem,
  onShown,
  children,
}: {
  panelOn: boolean;
  onProblem: (said: string) => void;
  onShown: () => void;
  /** What goes under the buttons: what's wrong, if anything, and turning the panel off. */
  children?: ReactNode;
}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const top = useRef<HTMLElement>(null);
  const panel = usePanel(canvas);
  const [places, setPlaces] = useState<Place[]>([]);
  const [now, setNow] = useState<Tank>({ tank: null, cast: [] });
  const [going, setGoing] = useState<string | null>(null); // the place asked for, "" for a surprise, until it's up
  const [fed, setFed] = useState(false);
  const picture = usePictures(places);
  const on = panelOn ? now.tank : null;

  useEffect(() => {
    getJson<Place[]>("/api/panel/places")
      .then(setPlaces)
      .catch(e => onProblem(said(e)));
  }, [onProblem]);

  // Whether it's on, and where: now, and every few seconds, as it's turned on and off by voice too.
  useEffect(() => {
    let gone = false;
    const ask = () => {
      if (document.hidden) return;
      getJson<Tank>("/api/panel")
        .then(n => !gone && setNow({ tank: n.tank, cast: n.cast }))
        .catch(() => {});
    };
    ask();
    const t = setInterval(ask, ASK_MS);
    return () => {
      gone = true;
      clearInterval(t);
    };
  }, []);

  // The page's panel is the real one, a few looks a second, while there's something swimming on it.
  useEffect(() => {
    if (!on) {
      panel.current?.draw(null);
      return;
    }
    let gone = false;
    let t = 0;
    const look = async () => {
      if (!document.hidden) {
        try {
          const { frame } = await getJson<{ frame: string }>("/api/panel/frame");
          if (gone) return;
          panel.current?.draw(fromBase64(frame), 3);
        } catch {
          /* the next look may do better; what's wrong is said when something's asked for */
        }
      }
      if (!gone) t = window.setTimeout(look, LIVE_MS);
    };
    void look();
    return () => {
      gone = true;
      clearTimeout(t);
    };
  }, [on, panel]);

  async function go(place: string | null) {
    if (going !== null) return;
    setGoing(place ?? "");
    onProblem("");
    try {
      setNow(await post<Tank>("/api/panel/tank", { place }));
      onShown();
      // Picked from further down: up to where it's swimming, once the panel's there to see.
      requestAnimationFrame(() => {
        if ((top.current?.getBoundingClientRect().top ?? 0) < 0)
          top.current?.scrollIntoView({ behavior: STILL ? "auto" : "smooth" });
      });
    } catch (e) {
      onProblem(said(e));
    } finally {
      setGoing(null);
    }
  }

  async function feed() {
    onProblem("");
    try {
      await post("/api/panel/feed");
      setFed(true);
      setTimeout(() => setFed(false), 2500);
    } catch (e) {
      onProblem(said(e));
    }
  }

  const title = places.find(p => p.name === on)?.title;
  return (
    <>
      <section className={`pp-area${on ? "" : " pf-off"}`} ref={top}>
        <div className="pp-led">
          <canvas ref={canvas} role="img" aria-label={title ? `The LED panel now: ${title}` : "The LED panel, off"} />
        </div>
        <div className="pp-side">
          <div className="pp-copy pf-copy" role="status">
            <p className="pp-lead">{title ?? "The fish tank is off"}</p>
            <p className="pp-meta">{on ? `With ${whoIsIn(now.cast)}.` : "Pick a place, or let it surprise you."}</p>
          </div>
          <button className="btn primary" disabled={going !== null} onClick={() => go(null)}>
            Surprise me
          </button>
          <button className="btn" disabled={!on || fed} onClick={feed}>
            {fed ? "Fed" : "Feed the fish"}
          </button>
          {children}
        </div>
      </section>
      <section aria-labelledby="pf-places">
        <h2 id="pf-places" className="pf-head">
          Places
        </h2>
        <div className="pf-grid">
          {places.map(p => (
            <button
              key={p.name}
              className={`pf-place${going === p.name ? " going" : ""}`}
              aria-pressed={on === p.name}
              onClick={() => go(p.name)}
            >
              <span className="pf-picture">
                {picture(p.name) && <img src={picture(p.name)} alt="" width={64} height={64} loading="lazy" />}
              </span>
              <span className="pf-title">{p.title}</span>
            </button>
          ))}
        </div>
      </section>
    </>
  );
}
