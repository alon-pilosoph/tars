/* What the Panel page's tabs share. */
import { type RefObject, useLayoutEffect, useRef } from "react";
import { type Panel, ledPanel } from "./ledPanel";

/** What went wrong, in words for people: a request that never reached TARS is the browser's own words otherwise
    ("Load failed", "Failed to fetch"). */
export const PANEL_GONE = "Couldn't reach the panel.";
export const said = (e: unknown) =>
  e instanceof TypeError
    ? "Can't reach TARS."
    : /^The panel (didn't|isn't)/.test((e as Error).message)
      ? PANEL_GONE
      : (e as Error).message;

export const fromBase64 = (s: string) => Uint8Array.from(atob(s), c => c.charCodeAt(0));

/** A panel drawn on `canvas` for as long as it's on the page. */
export function usePanel(canvas: RefObject<HTMLCanvasElement | null>) {
  const panel = useRef<Panel | null>(null);
  useLayoutEffect(() => {
    panel.current = ledPanel(canvas.current!);
    return () => panel.current?.stop();
  }, [canvas]);
  return panel;
}
