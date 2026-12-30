/**
 * The window controls the Windows app exposes for the title bar. Every call
 * goes through window.pywebview, which is injected a moment after the page
 * loads, so each one checks for it rather than assuming.
 */

interface WindowApi {
  win_minimize?: () => Promise<void>;
  win_toggle_maximize?: () => Promise<boolean>;
  win_is_maximized?: () => Promise<boolean>;
  win_close?: () => Promise<void>;
  win_start_move?: () => Promise<boolean>;
  win_begin_resize?: (edge: string) => Promise<void>;
  win_resize_step?: () => Promise<void>;
}

function api(): WindowApi | null {
  return (
    (window as unknown as { pywebview?: { api?: WindowApi } }).pywebview?.api ??
    null
  );
}

export const windowControls = {
  minimize: () => void api()?.win_minimize?.(),
  close: () => void api()?.win_close?.(),
  toggleMaximize: async (): Promise<boolean | null> =>
    (await api()?.win_toggle_maximize?.()) ?? null,
  isMaximized: async (): Promise<boolean> =>
    Boolean(await api()?.win_is_maximized?.()),
  startMove: () => void api()?.win_start_move?.(),
  beginResize: (edge: string) =>
    api()?.win_begin_resize?.(edge) ?? Promise.resolve(),
  resizeStep: () => api()?.win_resize_step?.() ?? Promise.resolve(),
};
