import { useEffect, useLayoutEffect, useRef, type CSSProperties, type KeyboardEvent, type PointerEvent, type ReactNode } from "react";
import { Icon } from "./icons";
import {
  MIN_LEFT_WIDTH,
  MIN_RIGHT_WIDTH,
  RESIZE_STEP,
  RESIZE_STEP_LARGE,
  type OverlaySide,
  type RailLayoutApi,
} from "./useRailLayout";

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

function LeftRailIcon({ size = 16 }: { size?: number }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.5" strokeLinecap="round" strokeLinejoin="round" aria-hidden focusable="false">
      <rect x="4" y="5" width="16" height="14" rx="2" />
      <path d="M9 5v14" />
    </svg>
  );
}

interface ResizeHandleProps {
  side: "left" | "right";
  value: number;
  min: number;
  max: number;
  dragging: boolean;
  onSet: (width: number) => void;
  onNudge: (delta: number) => void;
  onReset: () => void;
  onDraggingChange: (dragging: boolean) => void;
}

function ResizeHandle({ side, value, min, max, dragging, onSet, onNudge, onReset, onDraggingChange }: ResizeHandleProps) {
  const cleanupRef = useRef<(() => void) | null>(null);

  useEffect(() => () => { cleanupRef.current?.(); }, []);

  function onPointerDown(e: PointerEvent<HTMLDivElement>) {
    if (e.button && e.button !== 0) return;
    e.preventDefault();
    cleanupRef.current?.();
    const startX = e.clientX;
    const startWidth = value;
    const el = e.currentTarget;
    el.setPointerCapture?.(e.pointerId);
    onDraggingChange(true);

    const onMove = (ev: globalThis.PointerEvent) => {
      const delta = side === "left" ? ev.clientX - startX : startX - ev.clientX;
      onSet(startWidth + delta);
    };
    const finish = () => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", finish);
      window.removeEventListener("pointercancel", finish);
      cleanupRef.current = null;
      onDraggingChange(false);
    };

    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", finish);
    window.addEventListener("pointercancel", finish);
    cleanupRef.current = finish;
  }

  function onKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    const step = e.shiftKey ? RESIZE_STEP_LARGE : RESIZE_STEP;
    if (e.key === "ArrowLeft") {
      e.preventDefault();
      onNudge(side === "left" ? -step : step);
    } else if (e.key === "ArrowRight") {
      e.preventDefault();
      onNudge(side === "left" ? step : -step);
    } else if (e.key === "Home") {
      e.preventDefault();
      onSet(min);
    } else if (e.key === "End") {
      e.preventDefault();
      onSet(max);
    } else if (e.key === "Enter" || e.key === " " || e.key === "0" || e.key === "Backspace") {
      e.preventDefault();
      onReset();
    }
  }

  const label = side === "left" ? "Resize Today panel" : "Resize Activity panel";
  return (
    <div
      role="separator"
      aria-orientation="vertical"
      aria-label={label}
      aria-valuemin={min}
      aria-valuemax={max}
      aria-valuenow={value}
      aria-valuetext={`${value} pixels`}
      tabIndex={0}
      className={`ws-resizer ws-resizer-${side} ${dragging ? "dragging" : ""}`}
      title="Drag or use arrow keys to resize. Double-click or press Enter to reset."
      onPointerDown={onPointerDown}
      onDoubleClick={(e) => { e.preventDefault(); onReset(); }}
      onKeyDown={onKeyDown}
    />
  );
}

export interface RailLayoutProps {
  layout: RailLayoutApi;
  left: ReactNode;
  right: ReactNode;
  rightAvailable: boolean;
  ambient?: ReactNode;
  crumb: ReactNode;
  needs: number;
  working: number;
  unread: number;
  onPalette: () => void;
  higherLayerOpen: boolean;
  children: ReactNode;
}

const decisionSuffix = (needs: number, working: number): string => {
  if (needs > 0) return `, ${needs} ${needs === 1 ? "decision" : "decisions"}`;
  if (working > 0) return `, ${working} running`;
  return "";
};

const todaySuffix = (unread: number, working: number): string => {
  if (unread > 0) return `, ${unread} unread`;
  if (working > 0) return `, ${working} running`;
  return "";
};

export function RailLayout({
  layout,
  left,
  right,
  rightAvailable,
  ambient,
  crumb,
  needs,
  working,
  unread,
  onPalette,
  higherLayerOpen,
  children,
}: RailLayoutProps) {
  const leftBtnRef = useRef<HTMLButtonElement>(null);
  const rightBtnRef = useRef<HTMLButtonElement>(null);
  const overlayRef = useRef<HTMLDivElement>(null);
  const closeBtnRef = useRef<HTMLButtonElement>(null);
  const prevOverlayRef = useRef<OverlaySide>(null);

  useEffect(() => {
    layout.registerTrigger("left", leftBtnRef.current);
    layout.registerTrigger("right", rightBtnRef.current);
    return () => {
      layout.registerTrigger("left", null);
      layout.registerTrigger("right", null);
    };
  }, [layout.registerTrigger, layout.mode, rightAvailable]);

  useLayoutEffect(() => {
    const prev = prevOverlayRef.current;
    prevOverlayRef.current = layout.overlay;
    if (layout.overlay && layout.overlay !== prev) {
      closeBtnRef.current?.focus();
    } else if (prev && !layout.overlay) {
      const target = layout.consumeReturnFocus(prev);
      if (!higherLayerOpen) target?.focus();
    }
  }, [layout.overlay, layout.consumeReturnFocus, higherLayerOpen]);

  function onOverlayKeyDown(e: KeyboardEvent<HTMLDivElement>) {
    if (e.key !== "Tab" || higherLayerOpen) return;
    const root = overlayRef.current;
    if (!root) return;
    const focusables = Array.from(root.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
      (el) => el.tabIndex >= 0 && !el.hasAttribute("disabled"),
    );
    if (!focusables.length) return;
    const first = focusables[0];
    const last = focusables[focusables.length - 1];
    const active = document.activeElement;
    if (e.shiftKey) {
      if (active === first || !root.contains(active)) {
        e.preventDefault();
        last.focus();
      }
    } else if (active === last || !root.contains(active)) {
      e.preventDefault();
      first.focus();
    }
  }

  const columns: string[] = [];
  if (layout.leftInline) columns.push(`${layout.widths.left}px`);
  columns.push("minmax(0, 1fr)");
  if (layout.rightInline) columns.push(`${layout.widths.right}px`);
  const gridTemplateColumns = columns.join(" ");

  const isMobile = layout.mode === "mobile";
  const isTablet = layout.mode === "tablet";
  const isDesktop = layout.mode === "desktop";

  const activityBadge =
    needs > 0 ? (
      <span className="ws-count need" aria-hidden="true">{needs}</span>
    ) : working > 0 ? (
      <span className="ws-count work" aria-hidden="true">{working}</span>
    ) : null;

  const todayBadge =
    unread > 0 ? (
      <span className="ws-count need" aria-hidden="true">{unread}</span>
    ) : working > 0 ? (
      <span className="ws-count work" aria-hidden="true">{working}</span>
    ) : null;

  const overlayId =
    layout.overlay === "left"
      ? "ws-sheet-left"
      : isTablet
        ? "ws-drawer-right"
        : "ws-sheet-right";

  const overlayKind = layout.overlay === "right" && isTablet ? "drawer" : "sheet";
  const overlayTitle = layout.overlay === "left" ? "Today" : "Activity";

  return (
    <>
      <div
        className={`app ws-shell ws-mode-${layout.mode} ${layout.rightInline ? "with-desk" : ""}`}
        data-layout-mode={layout.mode}
        data-resizing={layout.resizing ? "true" : undefined}
        style={{ gridTemplateColumns, "--activity-width": layout.widths.right + "px" } as CSSProperties}
      >
        {layout.leftInline && (
          <div key="left-slot" className="ws-slot ws-slot-left">
            {left}
            <ResizeHandle
              side="left"
              value={layout.widths.left}
              min={MIN_LEFT_WIDTH}
              max={layout.widths.maxLeft}
              dragging={layout.resizing === "left"}
              onSet={layout.setLeftWidth}
              onNudge={layout.nudgeLeft}
              onReset={layout.resetLeft}
              onDraggingChange={(d) => layout.setResizing(d ? "left" : null)}
            />
          </div>
        )}
        <main key="main-pane" className="main" id="main">
          {ambient}
          <header className="top">
            <div className="ws-top-left">
              {isMobile ? (
                <button
                  ref={leftBtnRef}
                  type="button"
                  className={`ws-bar-btn ws-sheet-btn ${layout.overlay === "left" ? "active" : ""}`}
                  onClick={() => layout.toggleLeft(leftBtnRef.current)}
                  aria-expanded={layout.overlay === "left"}
                  aria-controls="ws-sheet-left"
                  aria-haspopup="dialog"
                  aria-label={`Today${todaySuffix(unread, working)}`}
                >
                  <LeftRailIcon size={15} />
                  <span>Today</span>
                  {todayBadge}
                </button>
              ) : (
                <button
                  ref={leftBtnRef}
                  type="button"
                  className={`ws-bar-btn ws-rail-btn ${layout.leftInline ? "active" : ""}`}
                  onClick={() => layout.toggleLeft(leftBtnRef.current)}
                  aria-pressed={layout.leftInline}
                  aria-label={`${layout.leftInline ? "Hide" : "Show"} Today panel${!layout.leftInline ? todaySuffix(unread, working) : ""}`}
                  title={layout.leftInline ? "Hide Today panel" : "Show Today panel"}
                >
                  <LeftRailIcon size={15} />
                  {!layout.leftInline && todayBadge}
                </button>
              )}
              <div className="crumb">{crumb}</div>
            </div>
            <div className="acts">
              {!isMobile && layout.hasCustomWidth && (
                <button
                  type="button"
                  className="ws-bar-btn ws-reset-btn"
                  onClick={layout.resetAll}
                  title="Reset panel widths"
                  aria-label="Reset panel widths"
                >
                  <Icon name="refresh" size={12} />
                  <span>Reset</span>
                </button>
              )}
              {rightAvailable && isDesktop && (
                <button
                  ref={rightBtnRef}
                  type="button"
                  className={`ws-bar-btn ws-rail-btn ${layout.rightInline ? "active" : ""}`}
                  onClick={() => layout.toggleRight(rightBtnRef.current)}
                  aria-pressed={layout.rightInline}
                  aria-label={`${layout.rightInline ? "Hide" : "Show"} Activity panel${decisionSuffix(needs, working)}`}
                  title={layout.rightInline ? "Hide Activity panel" : "Show Activity panel"}
                >
                  <Icon name="desk" size={15} />
                  {activityBadge}
                </button>
              )}
              {rightAvailable && isTablet && (
                <button
                  ref={rightBtnRef}
                  type="button"
                  className={`ws-bar-btn ws-drawer-btn ${layout.overlay === "right" ? "active" : ""}`}
                  onClick={() => layout.toggleRight(rightBtnRef.current)}
                  aria-expanded={layout.overlay === "right"}
                  aria-controls="ws-drawer-right"
                  aria-haspopup="dialog"
                  aria-label={`Activity${decisionSuffix(needs, working)}`}
                  title="Open Activity drawer"
                >
                  <Icon name="desk" size={15} />
                  <span>Activity</span>
                  {activityBadge}
                </button>
              )}
              {rightAvailable && isMobile && (
                <button
                  ref={rightBtnRef}
                  type="button"
                  className={`ws-bar-btn ws-sheet-btn ${layout.overlay === "right" ? "active" : ""}`}
                  onClick={() => layout.toggleRight(rightBtnRef.current)}
                  aria-expanded={layout.overlay === "right"}
                  aria-controls="ws-sheet-right"
                  aria-haspopup="dialog"
                  aria-label={`Activity${decisionSuffix(needs, working)}`}
                >
                  <Icon name="desk" size={15} />
                  <span>Activity</span>
                  {activityBadge}
                </button>
              )}
              <button type="button" className="palbtn" onClick={onPalette}>
                <Icon name="search" size={13} />
                <span>Command</span>
                <kbd>⌘K</kbd>
              </button>
            </div>
          </header>
          <div className="view">{children}</div>
        </main>
        {layout.rightInline && (
          <div key="right-slot" className="ws-slot ws-slot-right">
            <ResizeHandle
              side="right"
              value={layout.widths.right}
              min={MIN_RIGHT_WIDTH}
              max={layout.widths.maxRight}
              dragging={layout.resizing === "right"}
              onSet={layout.setRightWidth}
              onNudge={layout.nudgeRight}
              onReset={layout.resetRight}
              onDraggingChange={(d) => layout.setResizing(d ? "right" : null)}
            />
            {right}
          </div>
        )}
      </div>
      {layout.overlay && (
        <>
          <div
            className="ws-scrim"
            onClick={() => layout.closeOverlay(true)}
            aria-hidden="true"
          />
          <div
            id={overlayId}
            ref={overlayRef}
            className={`ws-overlay ws-${overlayKind} ws-side-${layout.overlay}`}
            role="dialog"
            aria-modal="true"
            aria-label={overlayTitle}
            onKeyDown={onOverlayKeyDown}
          >
            <div className="ws-oh">
              <div className="ws-otitle">
                <span>{overlayTitle}</span>
                {layout.overlay === "right" && needs > 0 && (
                  <span className="ws-count need">{needs} {needs === 1 ? "decision" : "decisions"}</span>
                )}
                {layout.overlay === "right" && needs === 0 && working > 0 && (
                  <span className="ws-count work">{working} running</span>
                )}
                {layout.overlay === "left" && unread > 0 && (
                  <span className="ws-count need">{unread} unread</span>
                )}
              </div>
              <button
                ref={closeBtnRef}
                type="button"
                className="ibtn ws-oclose"
                onClick={() => layout.closeOverlay(true)}
                title="Close (Esc)"
                aria-label={`Close ${overlayTitle}`}
              >
                <Icon name="close" size={16} />
              </button>
            </div>
            <div className="ws-ob">
              {layout.overlay === "left" ? left : right}
            </div>
          </div>
        </>
      )}
    </>
  );
}
