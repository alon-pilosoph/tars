import {
  type CSSProperties,
  type KeyboardEvent,
  type PointerEvent,
  type RefObject,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from "react";
import { createPortal } from "react-dom";
import { getJson, post, postImage } from "../api";
import { DEMO_LINK } from "../demoParams";
import { type Crop, PANEL, SENT, clamped, cover, panned, shown, sizeAt, sliderOf, zoomedAt } from "../framing";
import { type Panel, ledPanel } from "../ledPanel";
import { toast } from "../store";
import { PageHead } from "./Blocks";
import { Icon } from "./Icon";
import { PanelDraw } from "./PanelDraw";

const LOOK_AFTER_MS = 200; // after the last drag or zoom, TARS is asked for the panel's exact look
const LONGEST = 2400; // a photo is shrunk to this on its long side when it's picked: plenty to frame, light to move
const INSET = 28; // the desktop dialog shows this much of the photo around the square, dimmed
const WIDE = "(min-width: 721px)"; // a computer, or a tablet held wide: a dialog, not a phone's full-screen framing

/** How to paste a photo here: a phone holds the panel for its own Paste, a computer has the keys. */
const TOUCH = matchMedia("(pointer: coarse)").matches;
const PASTE_HINT = TOUCH
  ? "Hold the panel to paste one."
  : `Paste one with ${/Mac|iPhone|iPad/.test(navigator.userAgent) ? "⌘V" : "Ctrl+V"}.`;

type Photo = { id: string; img: HTMLImageElement; url: string; w: number; h: number };

/** Whether the screen is wide (WIDE), kept up to date as the window is resized. */
function useWide() {
  const [wide, setWide] = useState(() => matchMedia(WIDE).matches);
  useEffect(() => {
    const q = matchMedia(WIDE);
    const changed = () => setWide(q.matches);
    q.addEventListener("change", changed);
    return () => q.removeEventListener("change", changed);
  }, []);
  return wide;
}

const canvasOf = (side: number) => {
  const c = document.createElement("canvas");
  c.width = c.height = side;
  return c;
};

/** The square of `photo` inside `crop`, `side` pixels a side, shrunk in halving steps so it isn't muddy. */
function squareOf(p: Photo, crop: Crop, side: number) {
  let from: CanvasImageSource = p.img;
  let [sx, sy, ss] = [crop.cx - crop.size / 2, crop.cy - crop.size / 2, crop.size];
  let step = side;
  while (step * 2 < ss && step < 1024) step *= 2;
  for (;;) {
    const c = canvasOf(step);
    const g = c.getContext("2d")!;
    g.imageSmoothingQuality = "high";
    g.drawImage(from, sx, sy, ss, ss, 0, 0, step, step);
    if (step <= side) return c;
    [from, sx, sy, ss, step] = [c, 0, 0, step, Math.max(side, step / 2)];
  }
}

const jpeg = (c: HTMLCanvasElement) =>
  new Promise<Blob>((ok, fail) =>
    c.toBlob(b => (b ? ok(b) : fail(new Error("That photo couldn't be read."))), "image/jpeg", 0.9),
  );

/** What went wrong, in words for people: a request that never reached TARS is the browser's own words otherwise
    ("Load failed", "Failed to fetch"). */
const PANEL_GONE = "Couldn't reach the panel.";
const said = (e: unknown) =>
  e instanceof TypeError
    ? "Can't reach TARS."
    : /^The panel (didn't|isn't)/.test((e as Error).message)
      ? PANEL_GONE
      : (e as Error).message;

const fromBase64 = (s: string) => Uint8Array.from(atob(s), c => c.charCodeAt(0));

/** A picked photo, upright as it was taken and at most LONGEST on its long side. */
async function loadPhoto(file: Blob): Promise<Photo> {
  let source: ImageBitmap | HTMLImageElement;
  try {
    source = await createImageBitmap(file, { imageOrientation: "from-image" });
  } catch {
    const url = URL.createObjectURL(file); // browsers without that option turn an <img> upright themselves
    try {
      const img = new Image();
      img.src = url;
      await img.decode();
      source = img;
    } catch {
      throw new Error("That isn't a photo this browser can open.");
    } finally {
      URL.revokeObjectURL(url);
    }
  }
  const [w0, h0] =
    source instanceof HTMLImageElement ? [source.naturalWidth, source.naturalHeight] : [source.width, source.height];
  const k = Math.min(1, LONGEST / Math.max(w0, h0));
  const c = document.createElement("canvas");
  [c.width, c.height] = [Math.round(w0 * k), Math.round(h0 * k)];
  c.getContext("2d")!.drawImage(source, 0, 0, c.width, c.height);
  const url = URL.createObjectURL(await jpeg(c));
  const img = new Image();
  img.src = url;
  await img.decode();
  return { id: url, img, url, w: c.width, h: c.height };
}

/** `panel` shows `photo` framed `crop`: at once from the page's own shrink, then exactly as TARS will show it, once
    the framing settles. With no photo, every LED is off. */
function useLook(panel: RefObject<Panel | null>, photo: Photo | null, crop: Crop | null) {
  const asked = useRef(0);
  const [cx, cy, size] = crop ? [crop.cx, crop.cy, crop.size] : [0, 0, 0];
  useEffect(() => {
    const p = panel.current;
    if (!p) return;
    if (!photo || !size) return p.draw(null);
    const c = { cx, cy, size };
    p.draw(squareOf(photo, c, PANEL).getContext("2d")!.getImageData(0, 0, PANEL, PANEL).data, 4);
    const mine = ++asked.current;
    const t = setTimeout(async () => {
      try {
        const { frame } = await postImage<{ frame: string }>("/api/panel/look", await jpeg(squareOf(photo, c, SENT)));
        if (mine === asked.current) panel.current?.draw(fromBase64(frame), 3);
      } catch {
        /* the quick look stays: Show says what's wrong, if anything is */
      }
    }, LOOK_AFTER_MS);
    return () => clearTimeout(t);
  }, [panel, photo, cx, cy, size]);
}

/** A panel drawn on `canvas` for as long as it's on the page. */
function usePanel(canvas: RefObject<HTMLCanvasElement | null>) {
  const panel = useRef<Panel | null>(null);
  useLayoutEffect(() => {
    panel.current = ledPanel(canvas.current!);
    return () => panel.current?.stop();
  }, [canvas]);
  return panel;
}

const keyOf = (p: Photo | null, c: Crop | null) =>
  p && c ? `${p.id}|${Math.round(c.cx)}|${Math.round(c.cy)}|${Math.round(c.size)}` : null;

type Framer = { photo: Photo; crop: Crop | null; opener: HTMLElement | null };

type Mode = "photo" | "draw";

export function PanelPage() {
  const [mode, setMode] = useState<Mode>(DEMO_LINK.draw ? "draw" : "photo");
  const [photo, setPhoto] = useState<Photo | null>(null);
  const [crop, setCrop] = useState<Crop | null>(null);
  const [framer, setFramer] = useState<Framer | null>(null);
  const [sending, setSending] = useState(false);
  const [shownKey, setShownKey] = useState<string | null>(null);
  const [panelOn, setPanelOn] = useState(true);
  const [problem, setProblem] = useState("");
  const canvas = useRef<HTMLCanvasElement>(null);
  const picker = useRef<HTMLInputElement>(null);
  const pickedBy = useRef<HTMLElement | null>(null);
  const showBtn = useRef<HTMLButtonElement>(null);
  const done = useRef<HTMLDivElement>(null);
  const panel = usePanel(canvas);
  useLook(panel, photo, crop);
  const isShown = Boolean(photo) && panelOn && shownKey === keyOf(photo, crop);

  // How the panel is now: off with its buttons, or not answering, the page says so.
  useEffect(() => {
    getJson<{ brightness: number | null; reachable: boolean }>("/api/panel")
      .then(n => {
        if (n.brightness === 0) setPanelOn(false);
        if (!n.reachable) setProblem(PANEL_GONE);
      })
      .catch(() => {});
  }, []);

  // The demo's own photo, for the screenshots: made up, drawn in code.
  useEffect(() => {
    if (!DEMO_LINK.photo) return;
    void import("../demo").then(async d => {
      const p = await loadPhoto(await d.demoPhoto());
      if (DEMO_LINK.photo === "framing") return setFramer({ photo: p, crop: null, opener: null });
      const c = { cx: p.w * 0.6, cy: p.h * 0.53, size: p.h * 0.67 };
      setPhoto(p);
      setCrop(c);
      if (DEMO_LINK.photo === "shown") setShownKey(keyOf(p, c));
    });
  }, []);

  const pick = (by: HTMLElement) => {
    pickedBy.current = by;
    picker.current?.click();
  };

  // A photo pasted anywhere on the page (Cmd+V, Ctrl+V) is picked, as if chosen; not while framing one.
  useEffect(() => {
    if (framer) return;
    const onPaste = (e: ClipboardEvent) => {
      const file = [...(e.clipboardData?.files ?? [])].find(f => f.type.startsWith("image/"));
      if (!file) return;
      e.preventDefault();
      pickedBy.current = null;
      void picked(file);
    };
    document.addEventListener("paste", onPaste);
    return () => document.removeEventListener("paste", onPaste);
  }, [framer]);

  async function picked(file: Blob | undefined) {
    if (!file) return;
    try {
      setFramer({ photo: await loadPhoto(file), crop: null, opener: pickedBy.current });
    } catch (e) {
      toast(said(e));
    }
  }

  function chosen(c: Crop) {
    setPhoto(framer!.photo);
    setCrop(c);
    setProblem("");
    setFramer(null);
    setTimeout(() => showBtn.current?.focus({ preventScroll: true }));
  }

  function cancelled() {
    const by = framer?.opener;
    setFramer(null);
    if (by?.isConnected) by.focus({ preventScroll: true });
  }

  async function show() {
    if (!photo || !crop || sending) return;
    setSending(true);
    setProblem("");
    try {
      const { frame } = await postImage<{ frame: string }>("/api/panel/show", await jpeg(squareOf(photo, crop, SENT)));
      panel.current?.draw(fromBase64(frame), 3);
      setShownKey(keyOf(photo, crop));
      setPanelOn(true);
      setTimeout(() => done.current?.focus({ preventScroll: true }));
    } catch (e) {
      setProblem(said(e));
    } finally {
      setSending(false);
    }
  }

  async function off() {
    setProblem("");
    try {
      await post("/api/panel/off");
      setPanelOn(false);
    } catch (e) {
      setProblem(said(e));
    }
  }

  const problemLine = problem && (
    <p className="pp-problem" role="alert">
      {problem}
    </p>
  );
  const offButton = (
    <button className="btn ghost" disabled={!panelOn} onClick={off}>
      {panelOn ? "Turn the panel off" : "The panel is off"}
    </button>
  );
  const modes = (
    <div className="seg pp-mode" role="group" aria-label="What to put on the panel">
      {(["photo", "draw"] as const).map(m => (
        <button
          key={m}
          aria-pressed={mode === m}
          onClick={() => {
            setMode(m);
            setProblem("");
          }}
        >
          {m === "photo" ? "Photo" : "Draw"}
        </button>
      ))}
    </div>
  );

  // Both stay on the page, one hidden: switching back finds the photo, or the drawing, as it was left.
  return (
    <>
      <PageHead
        title="Panel"
        sub={mode === "draw" ? "Draw on the LED panel, live." : "Put a photo on the LED panel."}
      />
      {modes}
      <PanelDraw hidden={mode !== "draw"} onProblem={setProblem} onShown={() => setPanelOn(true)}>
        {problemLine}
        {offButton}
      </PanelDraw>
      <section className="pp-area" hidden={mode === "draw"}>
        {/* On a phone the panel takes a paste: held, the phone offers its own Paste, and nothing can be typed. */}
        <div
          className="pp-led"
          {...(TOUCH && {
            contentEditable: true,
            suppressContentEditableWarning: true,
            inputMode: "none" as const,
            onBeforeInput: (e: React.FormEvent) => e.preventDefault(),
          })}
        >
          <canvas ref={canvas} role="img" aria-label="How the LED panel will show it" />
        </div>
        <div className="pp-side">
          {!photo || !crop ? (
            <div className="pp-group">
              <div className="pp-copy">
                <p className="pp-lead">No photo yet</p>
                <p className="pp-meta">{PASTE_HINT}</p>
              </div>
              <button className="btn primary" onClick={e => pick(e.currentTarget)}>
                Choose a photo
              </button>
              {problem && (
                <p className="pp-problem" role="alert">
                  {problem}
                </p>
              )}
            </div>
          ) : (
            <div className="pp-group">
              <div className={`pp-slot${isShown ? " shown" : ""}`}>
                <button className="btn primary" ref={showBtn} disabled={sending} onClick={show}>
                  {sending ? "Sending…" : "Show on the panel"}
                </button>
                <div className="pp-done" ref={done} role="status" tabIndex={-1}>
                  {isShown && (
                    <>
                      <p>It’s on the panel.</p>
                      <p>Say “save it” to keep it.</p>
                    </>
                  )}
                </div>
              </div>
              {problem && (
                <p className="pp-problem" role="alert">
                  {problem}
                </p>
              )}
              <div className="pp-pair">
                <button className="btn" onClick={e => setFramer({ photo, crop, opener: e.currentTarget })}>
                  Adjust
                </button>
                <button className="btn" onClick={e => pick(e.currentTarget)}>
                  Another photo
                </button>
              </div>
            </div>
          )}
          {offButton}
        </div>
      </section>
      <input
        ref={picker}
        className="pp-file"
        type="file"
        accept="image/*"
        aria-label="Choose a photo"
        onChange={e => {
          void picked(e.target.files?.[0]);
          e.target.value = ""; // the same photo again still counts as a choice
        }}
      />
      {framer && <Framing photo={framer.photo} start={framer.crop} onCancel={cancelled} onChoose={chosen} />}
    </>
  );
}

/** Move and scale: on a phone, full screen like the phone's own photo picker; on a computer, a TARS dialog. The
    photo is sharp in the square, dimmed around it, a blurred copy fills the rest, and the panel's look is beside. */
function Framing({
  photo,
  start,
  onCancel,
  onChoose,
}: {
  photo: Photo;
  start: Crop | null;
  onCancel: () => void;
  onChoose: (c: Crop) => void;
}) {
  const { w, h } = photo;
  const wide = useWide();
  const [c, setC] = useState<Crop>(() => clamped(start ?? cover(w, h), w, h));
  const [sq, setSq] = useState<{ x: number; y: number; S: number } | null>(null);
  const [entered, setEntered] = useState(false);
  const [touching, setTouching] = useState(false);
  const card = useRef<HTMLDivElement>(null);
  const stage = useRef<HTMLDivElement>(null);
  const slot = useRef<HTMLDivElement>(null);
  const fled = useRef<HTMLCanvasElement>(null);
  const latest = useRef({ c, sq }); // what the handlers below read: the framing and the square, as last drawn
  useLayoutEffect(() => {
    latest.current = { c, sq };
  });
  const anim = useRef(0);
  const pointers = useRef(new Map<number, { x: number; y: number }>());
  const tap = useRef<{ t: number; x: number; y: number; moved: boolean } | null>(null);
  const lastTap = useRef(0);
  const panel = usePanel(fled);
  const settledCrop = clamped(c, w, h);
  useLook(panel, photo, settledCrop);

  // Where the square is: in the middle of the space between the title and the controls on a phone, inset in the
  // dialog's photo on a computer.
  useLayoutEffect(() => {
    const measure = () => {
      if (wide) {
        const S = (stage.current?.clientWidth ?? 0) - 2 * INSET;
        return setSq(S > 0 ? { x: INSET, y: INSET, S } : null);
      }
      const el = slot.current;
      if (!el) return;
      const S = Math.floor(Math.min(el.offsetWidth, el.offsetHeight));
      setSq({ x: el.offsetLeft + (el.offsetWidth - S) / 2, y: el.offsetTop + (el.offsetHeight - S) / 2, S });
    };
    measure();
    const seen = new ResizeObserver(measure);
    seen.observe(card.current!);
    return () => seen.disconnect();
  }, [wide]);

  useEffect(() => {
    const raf = requestAnimationFrame(() => setEntered(true));
    stage.current?.focus({ preventScroll: true });
    const scroll = document.documentElement.style.overflow;
    document.documentElement.style.overflow = "hidden";
    return () => {
      cancelAnimationFrame(raf);
      cancelAnimationFrame(anim.current);
      document.documentElement.style.overflow = scroll;
    };
  }, []);

  function animateTo(to: Crop) {
    cancelAnimationFrame(anim.current);
    if (matchMedia("(prefers-reduced-motion: reduce)").matches) return setC(to);
    const from = latest.current.c;
    const t0 = performance.now();
    const step = (now: number) => {
      const k = Math.min(1, (now - t0) / 260);
      const e = 1 - (1 - k) ** 3;
      setC({
        cx: from.cx + (to.cx - from.cx) * e,
        cy: from.cy + (to.cy - from.cy) * e,
        size: from.size + (to.size - from.size) * e,
      });
      anim.current = k < 1 ? requestAnimationFrame(step) : 0;
    };
    anim.current = requestAnimationFrame(step);
  }

  /** Back inside the photo, smoothly, once let go. */
  function settle() {
    const now = latest.current.c;
    const k = clamped(now, w, h);
    const off = Math.abs(k.cx - now.cx) + Math.abs(k.cy - now.cy) + Math.abs(k.size - now.size);
    if (off > 0.5) animateTo(k);
    else setC(k);
  }

  const at = (e: { clientX: number; clientY: number }) => {
    const r = stage.current!.getBoundingClientRect();
    return { x: e.clientX - r.left, y: e.clientY - r.top };
  };
  const centreOf = () => {
    const pts = [...pointers.current.values()];
    const mx = pts.reduce((a, p) => a + p.x, 0) / pts.length;
    const my = pts.reduce((a, p) => a + p.y, 0) / pts.length;
    const d = pts.length > 1 ? Math.hypot(pts[0].x - pts[1].x, pts[0].y - pts[1].y) : 1;
    return { mx, my, d };
  };
  const fromCentre = (x: number, y: number) => {
    const s = latest.current.sq!;
    return { ox: x - (s.x + s.S / 2), oy: y - (s.y + s.S / 2) };
  };

  function down(e: PointerEvent<HTMLDivElement>) {
    if (e.button > 0) return;
    e.currentTarget.setPointerCapture(e.pointerId);
    cancelAnimationFrame(anim.current);
    const p = at(e);
    pointers.current.set(e.pointerId, p);
    setTouching(true);
    if (pointers.current.size === 1) tap.current = { t: performance.now(), x: p.x, y: p.y, moved: false };
    else if (tap.current) tap.current.moved = true;
  }

  function moved(e: PointerEvent<HTMLDivElement>) {
    const ps = pointers.current;
    const S = latest.current.sq?.S;
    if (!ps.has(e.pointerId) || !S) return;
    const a = centreOf();
    ps.set(e.pointerId, at(e));
    const b = centreOf();
    if (tap.current && Math.hypot(b.mx - tap.current.x, b.my - tap.current.y) > 6) tap.current.moved = true;
    const { ox, oy } = fromCentre(b.mx, b.my);
    const two = ps.size > 1;
    setC(cur => {
      const next = panned(cur, b.mx - a.mx, b.my - a.my, S, w, h);
      return two ? zoomedAt(next, b.d / a.d, ox, oy, S, w, h) : next;
    });
  }

  function up(e: PointerEvent<HTMLDivElement>) {
    if (!pointers.current.delete(e.pointerId) || pointers.current.size) return;
    setTouching(false);
    const now = performance.now();
    if (tap.current && !tap.current.moved && now - tap.current.t < 250) {
      if (now - lastTap.current < 320) {
        lastTap.current = 0;
        return animateTo(cover(w, h)); // a double tap: back to the whole photo
      }
      lastTap.current = now;
    }
    settle();
  }

  // The wheel (and a trackpad's pinch) zooms about the pointer, and never scrolls the page: React's onWheel is
  // passive, so it's listened to here.
  const settleLater = useRef(settle);
  useLayoutEffect(() => {
    settleLater.current = settle;
  });
  useEffect(() => {
    const el = stage.current!;
    let wait = 0;
    const wheel = (e: WheelEvent) => {
      e.preventDefault();
      const S = latest.current.sq?.S;
      if (!S) return;
      cancelAnimationFrame(anim.current);
      const r = el.getBoundingClientRect();
      const s = latest.current.sq!;
      const [ox, oy] = [e.clientX - r.left - (s.x + S / 2), e.clientY - r.top - (s.y + S / 2)];
      const by = Math.exp(-e.deltaY * (e.ctrlKey ? 0.01 : 0.0015));
      setC(cur => zoomedAt(cur, by, ox, oy, S, w, h));
      clearTimeout(wait);
      wait = window.setTimeout(() => settleLater.current(), 160);
    };
    el.addEventListener("wheel", wheel, { passive: false });
    return () => {
      el.removeEventListener("wheel", wheel);
      clearTimeout(wait);
    };
  }, [w, h]);

  function stageKeys(e: KeyboardEvent<HTMLDivElement>) {
    const S = sq?.S;
    if (!S) return;
    const step = S * 0.05;
    const by: Record<string, [number, number]> = {
      ArrowLeft: [step, 0],
      ArrowRight: [-step, 0],
      ArrowUp: [0, step],
      ArrowDown: [0, -step],
    };
    if (by[e.key]) setC(cur => clamped(panned(cur, ...by[e.key], S, w, h), w, h));
    else if (e.key === "+" || e.key === "=") setC(cur => clamped(zoomedAt(cur, 1.15, 0, 0, S, w, h), w, h));
    else if (e.key === "-" || e.key === "_") setC(cur => clamped(zoomedAt(cur, 1 / 1.15, 0, 0, S, w, h), w, h));
    else if (e.key === "0") animateTo(cover(w, h));
    else return;
    e.preventDefault();
  }

  function cardKeys(e: KeyboardEvent<HTMLDivElement>) {
    if (e.key === "Escape") {
      e.preventDefault();
      onCancel();
    } else if (e.key === "Enter" && !(e.target as Element).closest("button")) {
      e.preventDefault();
      onChoose(clamped(latest.current.c, w, h));
    } else if (e.key === "Tab") {
      // Tab stays inside: the page behind can't be reached while framing.
      const all = [...card.current!.querySelectorAll<HTMLElement>("button, input, [tabindex='0']")];
      const i = all.indexOf(document.activeElement as HTMLElement);
      if (e.shiftKey && i <= 0) {
        e.preventDefault();
        all[all.length - 1].focus();
      } else if (!e.shiftKey && i === all.length - 1) {
        e.preventDefault();
        all[0].focus();
      }
    }
  }

  const slider = Math.round(sliderOf(settledCrop, w, h) * 1000);
  const d = shown(c, w, h);
  const scale = sq ? sq.S / d.size : 0;
  return createPortal(
    <div className={`pp-framer${entered ? " in" : ""}${touching ? " touching" : ""}`}>
      <div className="pp-scrim" onClick={onCancel} />
      <div
        ref={card}
        className="pp-card"
        role="dialog"
        aria-modal="true"
        aria-labelledby="pp-ftitle"
        onKeyDown={cardKeys}
      >
        <div
          ref={stage}
          className="pp-stage"
          tabIndex={0}
          aria-label="The photo. Drag to move, pinch or scroll to zoom. Arrow keys move, plus and minus zoom, 0 resets."
          onPointerDown={down}
          onPointerMove={moved}
          onPointerUp={up}
          onPointerCancel={up}
          onKeyDown={stageKeys}
        >
          <img className="pp-bg" src={photo.url} alt="" draggable={false} />
          {sq && (
            <>
              <img
                className="pp-ph"
                src={photo.url}
                alt=""
                draggable={false}
                style={{
                  width: w,
                  height: h,
                  transform: `translate(${sq.x + sq.S / 2 - d.cx * scale}px, ${sq.y + sq.S / 2 - d.cy * scale}px) scale(${scale})`,
                }}
              />
              <div className="pp-sq" style={{ left: sq.x, top: sq.y, width: sq.S, height: sq.S }}>
                <i />
                <i />
                <i />
                <i />
              </div>
            </>
          )}
        </div>
        <div className="pp-fhead">
          <h2 id="pp-ftitle">Move and scale</h2>
          <p>{wide ? "Drag to move. Scroll or use the slider to zoom." : "Drag to move, pinch to zoom."}</p>
        </div>
        {wide && (
          <button className="icon-btn pp-x" aria-label="Close" onClick={onCancel}>
            <Icon name="close" />
          </button>
        )}
        <div className="pp-fprev">
          <canvas ref={fled} role="img" aria-label="How the LED panel will show it" />
          <span>On the panel</span>
        </div>
        {!wide && <div ref={slot} className="pp-slotsq" />}
        <div className="pp-zoom">
          <label htmlFor="pp-zoom">Zoom</label>
          <input
            id="pp-zoom"
            type="range"
            min={0}
            max={1000}
            value={slider}
            style={{ "--p": `${slider / 10}%` } as CSSProperties}
            onChange={e => {
              cancelAnimationFrame(anim.current);
              const S = sq?.S || 1;
              const target = sizeAt(Number(e.target.value) / 1000, w, h);
              setC(cur => clamped(zoomedAt(cur, clamped(cur, w, h).size / target, 0, 0, S, w, h), w, h));
            }}
          />
          <button className="btn ghost" onClick={() => animateTo(cover(w, h))}>
            Reset
          </button>
        </div>
        <div className="pp-ffoot">
          <button className="btn ghost" onClick={onCancel}>
            Cancel
          </button>
          <button className="btn primary" onClick={() => onChoose(clamped(latest.current.c, w, h))}>
            Choose
          </button>
        </div>
      </div>
    </div>,
    document.getElementById("root") ?? document.body,
  );
}
