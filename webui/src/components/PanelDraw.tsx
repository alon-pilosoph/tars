import { type PointerEvent, type ReactNode, useEffect, useLayoutEffect, useRef, useState } from "react";
import { postImage } from "../api";
import { type Frame, type Rgb, blank, cellAt, line, liveSender } from "../drawing";
import { DEMO_LINK } from "../demoParams";
import { type Panel, ledPanel } from "../ledPanel";

const SETTLE_MS = 1200; // after the last stroke, the drawing stays up like any picture, and "save it" keeps it
const UNDO = 40; // strokes that can be taken back

/** Colours that read well on LEDs: full, bright, none so dark the panel barely lights it. */
const COLOURS: { name: string; rgb: Rgb }[] = [
  { name: "White", rgb: [255, 255, 255] },
  { name: "Red", rgb: [255, 40, 40] },
  { name: "Orange", rgb: [255, 140, 0] },
  { name: "Yellow", rgb: [255, 230, 0] },
  { name: "Green", rgb: [40, 220, 60] },
  { name: "Teal", rgb: [0, 220, 200] },
  { name: "Blue", rgb: [40, 90, 255] },
  { name: "Purple", rgb: [170, 60, 255] },
  { name: "Pink", rgb: [255, 80, 180] },
];
const OFF: Rgb = [0, 0, 0];
const BRUSHES = [
  { name: "Fine", size: 1 },
  { name: "Medium", size: 2 },
  { name: "Thick", size: 4 },
];

const css = ([r, g, b]: Rgb) => `rgb(${r} ${g} ${b})`;

/** Draw on the panel: the preview is the canvas, and each stroke shows on the real panel as it's drawn. */
export function PanelDraw({
  hidden,
  onProblem,
  onShown,
  children,
}: {
  /** Out of sight while the Photo side is shown, the drawing kept. */
  hidden: boolean;
  onProblem: (said: string) => void;
  onShown: () => void;
  /** What goes under the tools: what's wrong, if anything, and turning the panel off. */
  children?: ReactNode;
}) {
  const canvas = useRef<HTMLCanvasElement>(null);
  const panel = useRef<Panel | null>(null);
  const px = useRef(blank());
  const undo = useRef<Frame[]>([]);
  const last = useRef<[number, number] | null>(null);
  const settle = useRef(0);
  const [colour, setColour] = useState(1);
  const [erasing, setErasing] = useState(false);
  const [brush, setBrush] = useState(1);
  const [canUndo, setCanUndo] = useState(false);
  const [empty, setEmpty] = useState(true);
  const live = useRef(
    liveSender(
      async (frame, done) => {
        await postImage(`/api/panel/draw${done ? "?done=true" : ""}`, new Blob([frame]));
        onShown();
      },
      e => onProblem(e instanceof TypeError ? "Can't reach TARS." : "Couldn't reach the panel."),
    ),
  );

  useLayoutEffect(() => {
    panel.current = ledPanel(canvas.current!);
    panel.current.draw(px.current, 3);
    return () => panel.current?.stop();
  }, []);

  // The demo's own doodle, for the screenshots: made up, drawn in code.
  useEffect(() => {
    if (DEMO_LINK.draw !== "drawn") return;
    void import("../demo").then(d => {
      px.current = d.demoDrawing();
      panel.current?.draw(px.current, 3);
      setEmpty(false);
      setCanUndo(true);
    });
  }, []);
  useEffect(() => () => clearTimeout(settle.current), []);

  // iOS Safari turns a finger held still into a text selection or callout; touch-action alone doesn't stop it.
  // React's touch listeners are passive, so this one is added by hand.
  useEffect(() => {
    const el = canvas.current;
    if (!el) return;
    const hold = (e: TouchEvent) => e.preventDefault();
    el.addEventListener("touchstart", hold, { passive: false });
    return () => el.removeEventListener("touchstart", hold);
  }, []);

  /** The page's panel redrawn, the real one sent the frame, and once they pause, sent as done. */
  function changed() {
    panel.current?.draw(px.current, 3);
    setEmpty(px.current.every(v => v === 0));
    onProblem("");
    live.current.push(px.current);
    clearTimeout(settle.current);
    settle.current = window.setTimeout(() => live.current.push(px.current, true), SETTLE_MS);
  }

  function remember() {
    undo.current.push(px.current.slice());
    if (undo.current.length > UNDO) undo.current.shift();
    setCanUndo(true);
  }

  const ink = (): Rgb => (erasing ? OFF : COLOURS[colour].rgb);

  function down(e: PointerEvent<HTMLCanvasElement>) {
    if (e.button > 0) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    remember();
    const [x, y] = cellAt(e.clientX, e.clientY, e.currentTarget.getBoundingClientRect());
    line(px.current, x, y, x, y, BRUSHES[brush].size, ink());
    last.current = [x, y];
    changed();
  }

  function moved(e: PointerEvent<HTMLCanvasElement>) {
    let from: [number, number] | null = last.current;
    if (!from) return;
    const box = e.currentTarget.getBoundingClientRect();
    // Every point the pointer passed through since the last frame, not just the newest: a quick line stays smooth.
    const points = e.nativeEvent.getCoalescedEvents?.() ?? [];
    let drew = false;
    for (const p of points.length ? points : [e.nativeEvent]) {
      const [x, y]: [number, number] = cellAt(p.clientX, p.clientY, box);
      if (x === from[0] && y === from[1]) continue;
      line(px.current, from[0], from[1], x, y, BRUSHES[brush].size, ink());
      from = [x, y];
      drew = true;
    }
    last.current = from;
    if (drew) changed();
  }

  const up = () => {
    last.current = null;
  };

  function takeBack() {
    const before = undo.current.pop();
    if (!before) return;
    px.current = before;
    setCanUndo(undo.current.length > 0);
    changed();
  }

  function clear() {
    if (empty) return;
    remember();
    px.current = blank();
    changed();
  }

  // Cmd+Z or Ctrl+Z takes the last stroke back.
  const takeBackLater = useRef(takeBack);
  useLayoutEffect(() => {
    takeBackLater.current = takeBack;
  });
  useEffect(() => {
    if (hidden) return;
    const keys = (e: KeyboardEvent) => {
      if ((e.metaKey || e.ctrlKey) && !e.shiftKey && e.key.toLowerCase() === "z") {
        e.preventDefault();
        takeBackLater.current();
      }
    };
    document.addEventListener("keydown", keys);
    return () => document.removeEventListener("keydown", keys);
  }, [hidden]);

  return (
    <section className="pp-area" hidden={hidden}>
      <div className="pp-led pd-canvas">
        <canvas
          ref={canvas}
          role="img"
          aria-label="The LED panel. Draw on it: every stroke shows on the panel as you draw."
          onPointerDown={down}
          onPointerMove={moved}
          onPointerUp={up}
          onPointerCancel={up}
          onContextMenu={e => e.preventDefault()}
        />
      </div>
      <div className="pp-side">
        <div className="pp-copy">
          <p className="pp-lead">{empty ? "Draw on the panel" : "Live on the panel"}</p>
          <p className="pp-meta">Every stroke shows on the panel as you draw.</p>
        </div>
        <div className="pd-tools">
          <div className="pd-swatches" role="radiogroup" aria-label="Colour">
            {COLOURS.map((c, i) => (
              <button
                key={c.name}
                role="radio"
                aria-checked={!erasing && i === colour}
                aria-label={c.name}
                title={c.name}
                className="pd-swatch"
                style={{ background: css(c.rgb) }}
                onClick={() => {
                  setColour(i);
                  setErasing(false);
                }}
              />
            ))}
            <button
              role="radio"
              aria-checked={erasing}
              aria-label="Eraser"
              title="Eraser"
              className="pd-swatch pd-eraser"
              onClick={() => setErasing(true)}
            />
          </div>
          <div className="seg pd-brush" role="group" aria-label="Brush">
            {BRUSHES.map((b, i) => (
              <button key={b.name} aria-pressed={i === brush} onClick={() => setBrush(i)}>
                {b.name}
              </button>
            ))}
          </div>
        </div>
        <div className="pd-pair">
          <button className="btn" disabled={!canUndo} onClick={takeBack}>
            Undo
          </button>
          <button className="btn" disabled={empty} onClick={clear}>
            Clear
          </button>
        </div>
        {children}
      </div>
    </section>
  );
}
