import { describe, expect, it } from "vitest";
import { type Frame, blank, cellAt, dab, line, liveSender } from "./drawing";

const RED = [255, 0, 0] as const;
const lit = (px: Uint8Array) => {
  const out: string[] = [];
  for (let i = 0; i < 64 * 64; i++) if (px[i * 3]) out.push(`${i % 64},${Math.floor(i / 64)}`);
  return out;
};

describe("drawing on the panel's grid", () => {
  it("paints a square brush, clipped at the edge", () => {
    const px = blank();
    dab(px, 0, 0, 2, RED);
    expect(lit(px)).toEqual(["0,0", "1,0", "0,1", "1,1"]);
    const thick = blank();
    dab(thick, 63, 63, 4, RED);
    expect(lit(thick)).toEqual(["62,62", "63,62", "62,63", "63,63"]);
  });

  it("fills every cell between two points, so a fast stroke stays whole", () => {
    const px = blank();
    line(px, 0, 0, 10, 3, 1, RED);
    const cells = lit(px).map(c => c.split(",").map(Number));
    expect(cells).toHaveLength(11);
    for (let x = 0; x <= 10; x++) expect(cells.some(([cx]) => cx === x)).toBe(true);
  });

  it("finds the cell under a point, inside the grid", () => {
    const box = { left: 100, top: 50, width: 640, height: 640 } as DOMRect;
    expect(cellAt(100, 50, box)).toEqual([0, 0]);
    expect(cellAt(115, 69, box)).toEqual([1, 1]);
    expect(cellAt(2000, -5, box)).toEqual([63, 0]);
  });
});

describe("sending to the panel as it's drawn", () => {
  it("sends one at a time, and only the newest of those that came meanwhile", async () => {
    const sent: [number, boolean][] = [];
    let finish: () => void = () => {};
    const live = liveSender(
      (frame: Frame, done) => {
        sent.push([frame[0], done]);
        return new Promise<void>(ok => (finish = ok));
      },
      () => {},
    );
    const at = (v: number) => {
      const f = blank();
      f[0] = v;
      return f;
    };
    live.push(at(1));
    live.push(at(2));
    live.push(at(3));
    live.push(at(4), true);
    expect(sent).toEqual([[1, false]]);
    finish();
    await new Promise(r => setTimeout(r));
    expect(sent).toEqual([
      [1, false],
      [4, true],
    ]);
  });

  it("keeps going after one fails, and says so", async () => {
    const failed: unknown[] = [];
    let n = 0;
    const live = liveSender(
      async () => {
        if (n++ === 0) throw new Error("gone");
      },
      e => failed.push(e),
    );
    live.push(blank());
    await new Promise(r => setTimeout(r));
    live.push(blank());
    await new Promise(r => setTimeout(r));
    expect(failed).toHaveLength(1);
    expect(n).toBe(2);
  });
});
