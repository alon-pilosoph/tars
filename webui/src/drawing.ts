/* A drawing on the panel's own grid: 64x64 pixels, 3 bytes each, as TARS's frames are. Brushes are square, as the
   panel's pixels are, and a stroke fills the gaps between the points a pointer reports, so a fast line stays whole. */
import { PANEL } from "./framing";

export type Rgb = readonly [number, number, number];
/** 64x64 pixels, 3 bytes each, on a buffer of its own (so it can be sent as it is). */
export type Frame = Uint8Array<ArrayBuffer>;

export const blank = (): Frame => new Uint8Array(PANEL * PANEL * 3);

/** Paints a `size`-cell square brush centred on (x, y), clipped to the grid. */
export function dab(px: Uint8Array, x: number, y: number, size: number, [r, g, b]: Rgb) {
  const from = -Math.floor((size - 1) / 2);
  for (let dy = from; dy < from + size; dy++)
    for (let dx = from; dx < from + size; dx++) {
      const cx = x + dx;
      const cy = y + dy;
      if (cx < 0 || cy < 0 || cx >= PANEL || cy >= PANEL) continue;
      const i = (cy * PANEL + cx) * 3;
      px[i] = r;
      px[i + 1] = g;
      px[i + 2] = b;
    }
}

/** Paints from (x0, y0) to (x1, y1), every cell on the way (Bresenham), with the brush. */
export function line(px: Uint8Array, x0: number, y0: number, x1: number, y1: number, size: number, rgb: Rgb) {
  const dx = Math.abs(x1 - x0);
  const dy = -Math.abs(y1 - y0);
  const sx = x0 < x1 ? 1 : -1;
  const sy = y0 < y1 ? 1 : -1;
  let err = dx + dy;
  for (;;) {
    dab(px, x0, y0, size, rgb);
    if (x0 === x1 && y0 === y1) return;
    const e2 = 2 * err;
    if (e2 >= dy) {
      err += dy;
      x0 += sx;
    }
    if (e2 <= dx) {
      err += dx;
      y0 += sy;
    }
  }
}

/** The cell under a point on an element showing the grid edge to edge. */
export function cellAt(clientX: number, clientY: number, box: DOMRect): [number, number] {
  const x = Math.floor(((clientX - box.left) / box.width) * PANEL);
  const y = Math.floor(((clientY - box.top) / box.height) * PANEL);
  return [Math.max(0, Math.min(PANEL - 1, x)), Math.max(0, Math.min(PANEL - 1, y))];
}

/** Sends frames to the panel as they come, one at a time: while one is on its way, only the newest waits, so the
    panel catches up rather than falling behind. `settle()` sends the last one as done, once they've paused. */
export function liveSender(send: (frame: Frame, done: boolean) => Promise<void>, failed: (e: unknown) => void) {
  let busy = false;
  let waiting: { frame: Frame; done: boolean } | null = null;
  async function pump() {
    if (busy || !waiting) return;
    busy = true;
    const { frame, done } = waiting;
    waiting = null;
    try {
      await send(frame, done);
    } catch (e) {
      failed(e);
    } finally {
      busy = false;
      void pump();
    }
  }
  return {
    push(frame: Frame, done = false) {
      waiting = { frame: frame.slice(), done };
      void pump();
    },
  };
}
