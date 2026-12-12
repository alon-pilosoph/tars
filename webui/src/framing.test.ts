import { describe, expect, it } from "vitest";
import { LED, clamped, cover, limits, panned, shown, sizeAt, sliderOf, zoomedAt } from "./framing";

const [W, H, SIDE] = [1200, 900, 300]; // a landscape photo under a 300 px square

describe("framing a photo for the panel", () => {
  it("starts as the biggest square in the middle", () => {
    expect(cover(W, H)).toEqual({ cx: 600, cy: 450, size: 900 });
  });

  it("zooms between the short side and a tenth of it, never under 48 pixels", () => {
    expect(limits(W, H)).toEqual({ min: 90, max: 900 });
    expect(limits(300, 200).min).toBe(48);
    expect(limits(40, 40).min).toBeCloseTo(38); // a tiny photo: just under its own size
  });

  it("follows the finger, and is kept inside the photo once let go", () => {
    const moved = panned(cover(W, H), -30, 0, SIDE, W, H); // finger left: the square sees more to the right
    expect(moved.cx).toBeCloseTo(690);
    const far = clamped(panned(cover(W, H), -5000, 5000, SIDE, W, H), W, H);
    expect(far.cx + far.size / 2).toBeCloseTo(W);
    expect(far.cy - far.size / 2).toBeCloseTo(0);
  });

  it("gives a little past an edge while held, never the whole way", () => {
    const pulled = { ...cover(W, H), cy: 450 - 400 }; // dragged 400 photo pixels past the top
    const drawn = shown(pulled, W, H);
    expect(drawn.cy).toBeLessThan(450);
    expect(drawn.cy).toBeGreaterThan(450 - 400);
  });

  it("zooms about the point under the fingers", () => {
    const z = zoomedAt(cover(W, H), 2, -SIDE / 2, -SIDE / 2, SIDE, W, H); // about the square's top-left corner
    expect(z.size).toBe(450);
    expect([z.cx - z.size / 2, z.cy - z.size / 2]).toEqual([150, 0]); // the corner stays put
  });

  it("maps the slider evenly from the whole short side to the closest", () => {
    expect(sliderOf(cover(W, H), W, H)).toBe(0);
    expect(sizeAt(1, W, H)).toBeCloseTo(90);
    expect(sliderOf({ ...cover(W, H), size: sizeAt(0.5, W, H) }, W, H)).toBeCloseTo(0.5);
  });

  it("shows colours as the panel's LEDs do: off is off, full is full, the middle darker", () => {
    expect([LED.r[0], LED.g[255], LED.b[255]]).toEqual([0, 255, 255]);
    expect(LED.g[128]).toBeLessThan(128);
  });
});
