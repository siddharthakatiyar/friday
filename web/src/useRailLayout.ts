import { useCallback, useEffect, useMemo, useRef, useState } from "react";

export type LayoutMode = "desktop" | "tablet" | "mobile";
export type OverlaySide = "left" | "right" | null;

export interface RailPrefs {
  leftOpen: boolean;
  rightOpen: boolean;
  leftWidth: number | null;
  rightWidth: number | null;
}

export interface ComputedWidths {
  left: number;
  right: number;
  maxLeft: number;
  maxRight: number;
  center: number;
}

export const RAIL_STORAGE_KEY = "friday.rails.v1";
export const MOBILE_MAX = 900;
export const TABLET_MAX = 1180;
export const NARROW_DESKTOP_MAX = 1360;
export const DEFAULT_LEFT_WIDE = 320;
export const DEFAULT_RIGHT_WIDE = 288;
export const DEFAULT_LEFT_NARROW = 304;
export const DEFAULT_RIGHT_NARROW = 264;
export const MIN_LEFT_WIDTH = 220;
export const MAX_LEFT_WIDTH = 460;
export const MIN_RIGHT_WIDTH = 220;
export const MAX_RIGHT_WIDTH = 460;
export const MIN_CENTER_WIDTH = 520;
export const RESIZE_STEP = 16;
export const RESIZE_STEP_LARGE = 40;

export const DEFAULT_RAIL_PREFS: RailPrefs = {
  leftOpen: true,
  rightOpen: true,
  leftWidth: null,
  rightWidth: null,
};

const clamp = (value: number, min: number, max: number): number =>
  Math.min(max, Math.max(min, Math.round(value)));

export function layoutModeFor(width: number): LayoutMode {
  if (width <= MOBILE_MAX) return "mobile";
  if (width <= TABLET_MAX) return "tablet";
  return "desktop";
}

export function defaultRailWidths(width: number): { left: number; right: number } {
  if (width <= NARROW_DESKTOP_MAX) {
    return { left: DEFAULT_LEFT_NARROW, right: DEFAULT_RIGHT_NARROW };
  }
  return { left: DEFAULT_LEFT_WIDE, right: DEFAULT_RIGHT_WIDE };
}

export function loadRailPrefs(): RailPrefs {
  try {
    if (typeof localStorage === "undefined") return { ...DEFAULT_RAIL_PREFS };
    const raw = localStorage.getItem(RAIL_STORAGE_KEY);
    if (!raw) return { ...DEFAULT_RAIL_PREFS };
    const parsed = JSON.parse(raw) as Partial<RailPrefs> | null;
    if (!parsed || typeof parsed !== "object") return { ...DEFAULT_RAIL_PREFS };
    const leftWidth =
      typeof parsed.leftWidth === "number" && Number.isFinite(parsed.leftWidth)
        ? clamp(parsed.leftWidth, MIN_LEFT_WIDTH, MAX_LEFT_WIDTH)
        : null;
    const rightWidth =
      typeof parsed.rightWidth === "number" && Number.isFinite(parsed.rightWidth)
        ? clamp(parsed.rightWidth, MIN_RIGHT_WIDTH, MAX_RIGHT_WIDTH)
        : null;
    return {
      leftOpen: typeof parsed.leftOpen === "boolean" ? parsed.leftOpen : DEFAULT_RAIL_PREFS.leftOpen,
      rightOpen: typeof parsed.rightOpen === "boolean" ? parsed.rightOpen : DEFAULT_RAIL_PREFS.rightOpen,
      leftWidth,
      rightWidth,
    };
  } catch {
    return { ...DEFAULT_RAIL_PREFS };
  }
}

export function saveRailPrefs(prefs: RailPrefs): void {
  try {
    if (typeof localStorage === "undefined") return;
    localStorage.setItem(RAIL_STORAGE_KEY, JSON.stringify(prefs));
  } catch {
    return;
  }
}

export function computeRailWidths(args: {
  viewportWidth: number;
  mode: LayoutMode;
  leftOpen: boolean;
  rightOpen: boolean;
  savedLeft: number | null;
  savedRight: number | null;
}): ComputedWidths {
  const { viewportWidth, mode, leftOpen, rightOpen, savedLeft, savedRight } = args;
  const defaults = defaultRailWidths(viewportWidth);
  const budget = Math.max(0, viewportWidth - MIN_CENTER_WIDTH);

  if (mode === "mobile") {
    return { left: 0, right: 0, maxLeft: 0, maxRight: 0, center: Math.max(0, viewportWidth) };
  }

  if (mode === "tablet") {
    const maxLeft = Math.min(MAX_LEFT_WIDTH, Math.max(MIN_LEFT_WIDTH, budget));
    const left = leftOpen ? clamp(savedLeft ?? defaults.left, MIN_LEFT_WIDTH, maxLeft) : 0;
    return {
      left,
      right: 0,
      maxLeft,
      maxRight: 0,
      center: Math.max(0, viewportWidth - left),
    };
  }

  let left = leftOpen ? clamp(savedLeft ?? defaults.left, MIN_LEFT_WIDTH, MAX_LEFT_WIDTH) : 0;
  let right = rightOpen ? clamp(savedRight ?? defaults.right, MIN_RIGHT_WIDTH, MAX_RIGHT_WIDTH) : 0;

  if (leftOpen && !rightOpen) {
    const cap = Math.min(MAX_LEFT_WIDTH, Math.max(MIN_LEFT_WIDTH, budget));
    left = Math.min(left, cap);
  } else if (!leftOpen && rightOpen) {
    const cap = Math.min(MAX_RIGHT_WIDTH, Math.max(MIN_RIGHT_WIDTH, budget));
    right = Math.min(right, cap);
  } else if (leftOpen && rightOpen && left + right > budget) {
    const excess = left + right - budget;
    const leftSlack = Math.max(0, left - MIN_LEFT_WIDTH);
    const rightSlack = Math.max(0, right - MIN_RIGHT_WIDTH);
    const totalSlack = leftSlack + rightSlack;
    if (totalSlack > 0) {
      const shrink = Math.min(excess, totalSlack);
      const shrinkLeft = Math.min(leftSlack, Math.round((shrink * leftSlack) / totalSlack));
      let shrinkRight = Math.min(rightSlack, shrink - shrinkLeft);
      let rem = shrink - shrinkLeft - shrinkRight;
      let nextLeft = left - shrinkLeft;
      let nextRight = right - shrinkRight;
      if (rem > 0) {
        const takeLeft = Math.min(rem, Math.max(0, nextLeft - MIN_LEFT_WIDTH));
        nextLeft -= takeLeft;
        rem -= takeLeft;
      }
      if (rem > 0) {
        const takeRight = Math.min(rem, Math.max(0, nextRight - MIN_RIGHT_WIDTH));
        nextRight -= takeRight;
      }
      left = nextLeft;
      right = nextRight;
    } else {
      left = MIN_LEFT_WIDTH;
      right = MIN_RIGHT_WIDTH;
    }
  }

  const maxLeft = Math.min(MAX_LEFT_WIDTH, Math.max(MIN_LEFT_WIDTH, budget - right));
  const maxRight = Math.min(MAX_RIGHT_WIDTH, Math.max(MIN_RIGHT_WIDTH, budget - left));

  return {
    left,
    right,
    maxLeft,
    maxRight,
    center: Math.max(0, viewportWidth - left - right),
  };
}

export interface RailLayoutApi {
  viewportWidth: number;
  mode: LayoutMode;
  prefs: RailPrefs;
  widths: ComputedWidths;
  leftInline: boolean;
  rightInline: boolean;
  leftVisible: boolean;
  rightVisible: boolean;
  hasCustomWidth: boolean;
  overlay: OverlaySide;
  resizing: "left" | "right" | null;
  setResizing: (side: "left" | "right" | null) => void;
  toggleLeft: (trigger?: HTMLElement | null) => void;
  toggleRight: (trigger?: HTMLElement | null) => void;
  showRight: (trigger?: HTMLElement | null) => void;
  openOverlay: (side: "left" | "right", trigger?: HTMLElement | null) => void;
  closeOverlay: (restoreFocus?: boolean) => void;
  setLeftWidth: (width: number) => void;
  setRightWidth: (width: number) => void;
  nudgeLeft: (delta: number) => void;
  nudgeRight: (delta: number) => void;
  resetLeft: () => void;
  resetRight: () => void;
  resetAll: () => void;
  consumeReturnFocus: (closedSide: "left" | "right") => HTMLElement | null;
  registerTrigger: (side: "left" | "right", el: HTMLButtonElement | null) => void;
}

const currentViewportWidth = (): number =>
  typeof window !== "undefined" ? window.innerWidth : 1440;

export function useRailLayout(rightAvailable: boolean): RailLayoutApi {
  const [viewportWidth, setViewportWidth] = useState<number>(currentViewportWidth);
  const [prefs, setPrefs] = useState<RailPrefs>(loadRailPrefs);
  const [overlay, setOverlay] = useState<OverlaySide>(null);
  const [resizing, setResizing] = useState<"left" | "right" | null>(null);

  const returnFocusRef = useRef<HTMLElement | null>(null);
  const shouldRestoreRef = useRef<boolean>(true);
  const triggersRef = useRef<{ left: HTMLButtonElement | null; right: HTMLButtonElement | null }>({
    left: null,
    right: null,
  });

  useEffect(() => {
    const onResize = () => setViewportWidth(window.innerWidth);
    window.addEventListener("resize", onResize);
    return () => window.removeEventListener("resize", onResize);
  }, []);

  useEffect(() => {
    saveRailPrefs(prefs);
  }, [prefs]);

  const mode = layoutModeFor(viewportWidth);
  const leftInline = (mode === "desktop" || mode === "tablet") && prefs.leftOpen;
  const rightInline = mode === "desktop" && rightAvailable && prefs.rightOpen;

  const widths = useMemo(
    () =>
      computeRailWidths({
        viewportWidth,
        mode,
        leftOpen: leftInline,
        rightOpen: rightInline,
        savedLeft: prefs.leftWidth,
        savedRight: prefs.rightWidth,
      }),
    [viewportWidth, mode, leftInline, rightInline, prefs.leftWidth, prefs.rightWidth],
  );

  const stateRef = useRef({ mode, rightAvailable, overlay, widths });
  stateRef.current = { mode, rightAvailable, overlay, widths };

  useEffect(() => {
    if (mode === "desktop" && overlay !== null) {
      shouldRestoreRef.current = true;
      setOverlay(null);
    } else if (mode === "tablet" && overlay === "left") {
      shouldRestoreRef.current = true;
      setOverlay(null);
    }
  }, [mode, overlay]);

  useEffect(() => {
    if (!rightAvailable && overlay === "right") {
      shouldRestoreRef.current = true;
      setOverlay(null);
    }
  }, [rightAvailable, overlay]);

  const captureReturnTarget = useCallback((trigger?: HTMLElement | null) => {
    if (trigger) {
      returnFocusRef.current = trigger;
      return;
    }
    const active = typeof document !== "undefined" ? document.activeElement : null;
    if (active instanceof HTMLElement && active !== document.body) {
      returnFocusRef.current = active;
    } else {
      returnFocusRef.current = null;
    }
  }, []);

  const openOverlay = useCallback(
    (side: "left" | "right", trigger?: HTMLElement | null) => {
      if (stateRef.current.overlay === null) {
        captureReturnTarget(trigger);
      }
      shouldRestoreRef.current = true;
      setOverlay(side);
    },
    [captureReturnTarget],
  );

  const closeOverlay = useCallback((restoreFocus = true) => {
    if (stateRef.current.overlay === null) return;
    shouldRestoreRef.current = restoreFocus;
    setOverlay(null);
  }, []);

  const toggleLeft = useCallback(
    (trigger?: HTMLElement | null) => {
      const cur = stateRef.current;
      if (cur.mode === "mobile") {
        if (cur.overlay === "left") closeOverlay(true);
        else openOverlay("left", trigger);
        return;
      }
      setPrefs((p) => ({ ...p, leftOpen: !p.leftOpen }));
    },
    [closeOverlay, openOverlay],
  );

  const toggleRight = useCallback(
    (trigger?: HTMLElement | null) => {
      const cur = stateRef.current;
      if (!cur.rightAvailable) return;
      if (cur.mode === "desktop") {
        setPrefs((p) => ({ ...p, rightOpen: !p.rightOpen }));
        return;
      }
      if (cur.overlay === "right") closeOverlay(true);
      else openOverlay("right", trigger);
    },
    [closeOverlay, openOverlay],
  );

  const showRight = useCallback(
    (trigger?: HTMLElement | null) => {
      const cur = stateRef.current;
      if (cur.mode === "desktop") {
        setPrefs((p) => (p.rightOpen ? p : { ...p, rightOpen: true }));
        return;
      }
      if (!cur.rightAvailable) return;
      if (cur.overlay !== "right") {
        openOverlay("right", trigger);
      }
    },
    [openOverlay],
  );

  const setLeftWidth = useCallback((width: number) => {
    const maxLeft = stateRef.current.widths.maxLeft || MAX_LEFT_WIDTH;
    const next = clamp(width, MIN_LEFT_WIDTH, maxLeft);
    setPrefs((p) => (p.leftWidth === next ? p : { ...p, leftWidth: next }));
  }, []);

  const setRightWidth = useCallback((width: number) => {
    const maxRight = stateRef.current.widths.maxRight || MAX_RIGHT_WIDTH;
    const next = clamp(width, MIN_RIGHT_WIDTH, maxRight);
    setPrefs((p) => (p.rightWidth === next ? p : { ...p, rightWidth: next }));
  }, []);

  const nudgeLeft = useCallback((delta: number) => {
    const cur = stateRef.current.widths;
    const next = clamp(cur.left + delta, MIN_LEFT_WIDTH, cur.maxLeft || MAX_LEFT_WIDTH);
    setPrefs((p) => (p.leftWidth === next ? p : { ...p, leftWidth: next }));
  }, []);

  const nudgeRight = useCallback((delta: number) => {
    const cur = stateRef.current.widths;
    const next = clamp(cur.right + delta, MIN_RIGHT_WIDTH, cur.maxRight || MAX_RIGHT_WIDTH);
    setPrefs((p) => (p.rightWidth === next ? p : { ...p, rightWidth: next }));
  }, []);

  const resetLeft = useCallback(() => {
    setPrefs((p) => (p.leftWidth === null ? p : { ...p, leftWidth: null }));
  }, []);

  const resetRight = useCallback(() => {
    setPrefs((p) => (p.rightWidth === null ? p : { ...p, rightWidth: null }));
  }, []);

  const resetAll = useCallback(() => {
    setPrefs({ ...DEFAULT_RAIL_PREFS });
  }, []);

  const registerTrigger = useCallback((side: "left" | "right", el: HTMLButtonElement | null) => {
    triggersRef.current[side] = el;
  }, []);

  const consumeReturnFocus = useCallback((closedSide: "left" | "right"): HTMLElement | null => {
    const restore = shouldRestoreRef.current;
    shouldRestoreRef.current = true;
    const saved = returnFocusRef.current;
    returnFocusRef.current = null;
    if (!restore) return null;
    if (saved && saved.isConnected) return saved;
    const fallback = triggersRef.current[closedSide];
    return fallback && fallback.isConnected ? fallback : null;
  }, []);

  const hasCustomWidth =
    (leftInline && prefs.leftWidth !== null) || (rightInline && prefs.rightWidth !== null);

  return {
    viewportWidth,
    mode,
    prefs,
    widths,
    leftInline,
    rightInline,
    leftVisible: leftInline || overlay === "left",
    rightVisible: rightInline || overlay === "right",
    hasCustomWidth,
    overlay,
    resizing,
    setResizing,
    toggleLeft,
    toggleRight,
    showRight,
    openOverlay,
    closeOverlay,
    setLeftWidth,
    setRightWidth,
    nudgeLeft,
    nudgeRight,
    resetLeft,
    resetRight,
    resetAll,
    consumeReturnFocus,
    registerTrigger,
  };
}
