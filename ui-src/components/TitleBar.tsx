import {
  useEffect,
  useRef,
  useState,
  type PointerEvent as ReactPointerEvent,
} from "react";

import { useStore } from "../state/store";
import { windowControls } from "../lib/windowControls";
import { t } from "../lib/i18n";
import { Wordmark } from "./Wordmark";

/**
 * The title bar of the Windows window, which has no frame from Windows.
 *
 * Dragging the bar hands the move to Windows, so it is smooth and snaps to
 * the screen edges; a double click maximizes. The edges of the window are
 * thin strips that resize it, because without a frame Windows does not.
 */
export function TitleBar() {
  const { state } = useStore();
  const [maximized, setMaximized] = useState(false);
  const recording = state.status.recording;

  useEffect(() => {
    // Ask once the bridge is there: it arrives after the first paint.
    const sync = () => void windowControls.isMaximized().then(setMaximized);
    window.addEventListener("pywebviewready", sync);
    const timer = window.setTimeout(sync, 500);
    return () => {
      window.removeEventListener("pywebviewready", sync);
      window.clearTimeout(timer);
    };
  }, []);

  const toggle = async () => {
    const next = await windowControls.toggleMaximize();
    if (next !== null) setMaximized(next);
  };

  const onBarDown = (e: ReactPointerEvent<HTMLDivElement>) => {
    if (e.button !== 0 || (e.target as HTMLElement).closest("button")) return;
    if (e.detail >= 2) {
      void toggle();
      return;
    }
    windowControls.startMove();
    // Dragging off a maximized window puts it back to its own size.
    if (maximized) setMaximized(false);
  };

  return (
    <>
      <div className="titlebar" onPointerDown={onBarDown}>
        <div className="titlebar-brand">
          <span
            className="titlebar-dot"
            data-on={recording || undefined}
            aria-hidden="true"
          />
          <span className="titlebar-name">Vice</span>
          <span className="titlebar-state">
            {recording ? t("titlebar.recording") : t("titlebar.notRecording")}
          </span>
        </div>
        <div className="titlebar-buttons">
          <button
            type="button"
            className="titlebar-btn"
            onClick={windowControls.minimize}
            aria-label={t("titlebar.minimize")}
            title={t("titlebar.minimize")}
          >
            <svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true">
              <path d="M0 5.5h10" stroke="currentColor" strokeWidth="1" />
            </svg>
          </button>
          <button
            type="button"
            className="titlebar-btn"
            onClick={() => void toggle()}
            aria-label={
              maximized ? t("titlebar.restore") : t("titlebar.maximize")
            }
            title={maximized ? t("titlebar.restore") : t("titlebar.maximize")}
          >
            {maximized ? (
              <svg
                width="10"
                height="10"
                viewBox="0 0 10 10"
                aria-hidden="true"
              >
                <path
                  d="M2.5 2.5V.5h7v7h-2M.5 2.5h7v7h-7z"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1"
                />
              </svg>
            ) : (
              <svg
                width="10"
                height="10"
                viewBox="0 0 10 10"
                aria-hidden="true"
              >
                <rect
                  x=".5"
                  y=".5"
                  width="9"
                  height="9"
                  fill="none"
                  stroke="currentColor"
                  strokeWidth="1"
                />
              </svg>
            )}
          </button>
          <button
            type="button"
            className="titlebar-btn titlebar-close"
            onClick={windowControls.close}
            aria-label={t("titlebar.close")}
            title={t("titlebar.close")}
          >
            <svg width="10" height="10" viewBox="0 0 10 10" aria-hidden="true">
              <path
                d="M.5.5l9 9M9.5.5l-9 9"
                stroke="currentColor"
                strokeWidth="1"
              />
            </svg>
          </button>
        </div>
      </div>
      {maximized ? null : <ResizeEdges />}
    </>
  );
}

const EDGES = ["n", "s", "e", "w", "ne", "nw", "se", "sw"] as const;

/** Thin strips along the window's edges that resize it. */
function ResizeEdges() {
  const busy = useRef(false);
  const pending = useRef(false);

  const step = () => {
    if (busy.current) {
      pending.current = true; // one more once this one lands
      return;
    }
    busy.current = true;
    void windowControls.resizeStep().finally(() => {
      busy.current = false;
      if (pending.current) {
        pending.current = false;
        step();
      }
    });
  };

  const onDown = (edge: string) => (e: ReactPointerEvent<HTMLDivElement>) => {
    if (e.button !== 0) return;
    e.preventDefault();
    const el = e.currentTarget;
    el.setPointerCapture(e.pointerId);
    void windowControls.beginResize(edge);
    const move = () => step();
    const up = () => {
      el.removeEventListener("pointermove", move);
      el.removeEventListener("pointerup", up);
      el.removeEventListener("lostpointercapture", up);
      step();
    };
    el.addEventListener("pointermove", move);
    el.addEventListener("pointerup", up);
    el.addEventListener("lostpointercapture", up);
  };

  return (
    <>
      {EDGES.map((edge) => (
        <div
          key={edge}
          className={`resize-edge resize-${edge}`}
          onPointerDown={onDown(edge)}
          aria-hidden="true"
        />
      ))}
    </>
  );
}
