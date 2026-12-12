/* The LED panel, drawn: 64x64 round dots on black, unlit ones a dark grey. Lit colour is added on top of the unlit
   dot, so black in a photo reads as an LED that's off, as it does on the panel, and a faint glow makes it read as
   light. Colours go through the panel's own curve (framing.ts LED). The canvas is a whole multiple of 64 device
   pixels, so the dots stay crisp. */
import { LED, PANEL } from "./framing";

const OFF = "#161618";
const make = (side: number) => {
  const c = document.createElement("canvas");
  c.width = c.height = side;
  return c;
};

export interface Panel {
  /** `rgb`: 64x64 pixels, 3 bytes each (TARS's frame) or 4 (a canvas's); none: every LED off. */
  draw(rgb?: Uint8Array | Uint8ClampedArray | null, stride?: 3 | 4): void;
  /** No more redrawing when its size changes. */
  stop(): void;
}

export function ledPanel(canvas: HTMLCanvasElement): Panel {
  const ctx = canvas.getContext("2d")!;
  const small = make(PANEL);
  let side = 0;
  let pitch = 0;
  let off: HTMLCanvasElement;
  let mask: HTMLCanvasElement;
  let dots: HTMLCanvasElement;
  let last: { rgb: Uint8Array | Uint8ClampedArray; stride: 3 | 4 } | null = null;

  const holes = (g: CanvasRenderingContext2D, r: number) => {
    g.beginPath();
    for (let y = 0; y < PANEL; y++)
      for (let x = 0; x < PANEL; x++) {
        const cx = (x + 0.5) * pitch;
        const cy = (y + 0.5) * pitch;
        g.moveTo(cx + r, cy);
        g.arc(cx, cy, r, 0, Math.PI * 2);
      }
  };

  function sized() {
    const css = canvas.getBoundingClientRect().width;
    if (!css) return false;
    const dpr = Math.min(3, devicePixelRatio || 1);
    const want = PANEL * Math.max(2, Math.round((css * dpr) / PANEL));
    if (want === side) return true;
    side = want;
    canvas.width = canvas.height = side;
    pitch = side / PANEL;
    const r = pitch * 0.37;
    off = make(side);
    let g = off.getContext("2d")!;
    g.fillStyle = "#000";
    g.fillRect(0, 0, side, side);
    g.fillStyle = OFF;
    holes(g, r);
    g.fill();
    mask = make(side);
    g = mask.getContext("2d")!;
    g.fillStyle = "#fff";
    holes(g, r);
    g.fill();
    dots = make(side);
    return true;
  }

  function draw(rgb?: Uint8Array | Uint8ClampedArray | null, stride: 3 | 4 = 3) {
    last = rgb ? { rgb, stride } : null;
    if (!sized()) return;
    ctx.globalCompositeOperation = "source-over";
    ctx.globalAlpha = 1;
    ctx.drawImage(off, 0, 0);
    if (!rgb) return;
    const img = small.getContext("2d")!.createImageData(PANEL, PANEL);
    for (let i = 0; i < PANEL * PANEL; i++) {
      img.data[i * 4] = LED.r[rgb[i * stride]];
      img.data[i * 4 + 1] = LED.g[rgb[i * stride + 1]];
      img.data[i * 4 + 2] = LED.b[rgb[i * stride + 2]];
      img.data[i * 4 + 3] = 255;
    }
    small.getContext("2d")!.putImageData(img, 0, 0);
    const d = dots.getContext("2d")!;
    d.globalCompositeOperation = "source-over";
    d.clearRect(0, 0, side, side);
    d.imageSmoothingEnabled = false;
    d.drawImage(small, 0, 0, side, side);
    d.globalCompositeOperation = "destination-in";
    d.drawImage(mask, 0, 0);
    ctx.globalCompositeOperation = "lighter";
    ctx.drawImage(dots, 0, 0);
    ctx.filter = `blur(${pitch * 0.6}px)`;
    ctx.globalAlpha = 0.3;
    ctx.drawImage(dots, 0, 0);
    ctx.filter = "none";
    ctx.globalAlpha = 1;
    ctx.globalCompositeOperation = "source-over";
  }

  // A new size (the window, or the phone turned) draws the same frame again at it.
  const resized = new ResizeObserver(() => {
    side = 0;
    draw(last?.rgb, last?.stride);
  });
  resized.observe(canvas);
  return { draw, stop: () => resized.disconnect() };
}
