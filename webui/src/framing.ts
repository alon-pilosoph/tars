/* The Panel page's framing: the part of a photo inside the square, in the photo's own pixels, so it means the same
   on any screen and Adjust reopens exactly where it was left. Pure, so it's tested without a browser. */

export const PANEL = 64; // the LED panel is 64x64
export const SENT = 384; // the square sent to TARS is this many pixels a side: plenty for 64, small to send

/** The square on the photo: its centre and its side, in the photo's pixels. */
export interface Crop {
  cx: number;
  cy: number;
  size: number;
}

const clamp = (v: number, lo: number, hi: number) => Math.min(hi, Math.max(lo, v));

/** How big the square can be: at most the photo's short side (it always fills the square), at least a tenth of it,
    and never under 48 of the photo's pixels (closer than that is only blur on 64 LEDs). */
export function limits(w: number, h: number) {
  const short = Math.min(w, h);
  return { min: Math.min(short * 0.95, Math.max(48, short / 10)), max: short };
}

/** The biggest square, in the middle: what a photo starts at, and what Reset goes back to. */
export const cover = (w: number, h: number): Crop => ({ cx: w / 2, cy: h / 2, size: Math.min(w, h) });

/** The crop kept inside the photo and its limits. */
export function clamped(c: Crop, w: number, h: number): Crop {
  const { min, max } = limits(w, h);
  const size = clamp(c.size, min, max);
  return { size, cx: clamp(c.cx, size / 2, w - size / 2), cy: clamp(c.cy, size / 2, h - size / 2) };
}

// Past an edge the photo gives a little, less the further it's pulled, and settles back when let go.
const give = (x: number, d: number) => (1 - 1 / ((x * 0.55) / d + 1)) * d;
const rubber = (v: number, lo: number, hi: number, d: number) =>
  v < lo ? lo - give(lo - v, d) : v > hi ? hi + give(v - hi, d) : v;

/** Where the photo is drawn while a finger holds it: past an edge, only partly. */
export function shown(c: Crop, w: number, h: number): Crop {
  const { min, max } = limits(w, h);
  const size = clamp(c.size, min, max);
  const d = size / 2;
  return { size, cx: rubber(c.cx, size / 2, w - size / 2, d), cy: rubber(c.cy, size / 2, h - size / 2, d) };
}

/** Moved by (dx, dy) screen pixels, with a square `side` pixels on screen: the photo follows the finger. */
export function panned(c: Crop, dx: number, dy: number, side: number, w: number, h: number): Crop {
  const k = clamped(c, w, h).size / side;
  return { size: c.size, cx: c.cx - dx * k, cy: c.cy - dy * k };
}

/** Zoomed in by `by` about a point (ox, oy) screen pixels from the square's centre: what's under it stays put. */
export function zoomedAt(c: Crop, by: number, ox: number, oy: number, side: number, w: number, h: number): Crop {
  const { min, max } = limits(w, h);
  const s0 = clamp(c.size, min, max);
  const s1 = clamp(s0 / by, min, max);
  const ix = c.cx + (ox * s0) / side;
  const iy = c.cy + (oy * s0) / side;
  return { size: s1, cx: ix - (ox * s1) / side, cy: iy - (oy * s1) / side };
}

/** The zoom slider's place, 0 (the whole short side) to 1 (closest), even in steps that feel even. */
export function sliderOf(c: Crop, w: number, h: number) {
  const { min, max } = limits(w, h);
  return max > min ? Math.log(max / clamp(c.size, min, max)) / Math.log(max / min) : 0;
}

/** The square's side for the slider at `t`, 0 to 1. */
export function sizeAt(t: number, w: number, h: number) {
  const { min, max } = limits(w, h);
  return max * Math.pow(min / max, clamp(t, 0, 1));
}

/* How the panel shows a colour, as display.py's preview has it: RGB565, the CIE 1931 lightness curve the firmware's
   library applies, at full brightness, as a screen would show that light. */

const cie = (v: number) => {
  const l = (v / 255) * 100;
  return Math.round((l <= 8 ? l / 902.3 : ((l + 16) / 116) ** 3) * 255);
};
const srgb = (y: number) => {
  const c = y <= 0.0031308 ? 12.92 * y : 1.055 * y ** (1 / 2.4) - 0.055;
  return Math.round(255 * Math.min(1, c));
};
const table = (bits: number) =>
  Array.from({ length: 256 }, (_, v) => {
    const top = v & (0xff << (8 - bits)) & 0xff;
    return srgb(cie(top | (top >> bits)) / 255);
  });
export const LED = { r: table(5), g: table(6), b: table(5) };
