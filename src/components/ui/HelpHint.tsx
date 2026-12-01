import React, { useEffect, useId, useLayoutEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { HelpCircle } from 'lucide-react';
import { CONTROL_FOCUS } from './Controls';
import { tooltipCardClass } from './Tooltip';

interface HelpHintProps {
  children: React.ReactNode;
  /** Custom trigger (e.g. a tag). Defaults to the "?" icon used across the sidebar. */
  trigger?: React.ReactNode;
  /** Which edge the popover aligns to. */
  align?: 'left' | 'right';
  /** Which side the popover opens on (use 'top' near the bottom of the viewport). */
  side?: 'top' | 'bottom';
  label?: string;
  className?: string;
  /**
   * Sits beside a section title. The popover anchors to SectionTitle's left edge, not the icon, so it always fits the sidebar:
   * even hidden, a popover past the edge makes the sidebar scroll sideways.
   */
  inline?: boolean;
  /** Portal the card to document.body and clamp to the viewport (for sticky or scrollable headers). */
  portal?: boolean;
}

/** Whether an inline (non-portaled) HelpHint should capture Escape on document before a parent dialog sees it. */
export function shouldCaptureInlineEscape(portal: boolean, pinnedOpen: boolean, dismissed: boolean, focused: boolean): boolean {
  return !portal && (pinnedOpen || (!dismissed && focused));
}

/**
 * The one hover/focus hint style used app-wide: bordered rounded-xl popover, shadow-popover,
 * opens on hover, keyboard focus, or touch tap, and dismisses on Escape or outside press.
 */
export const HelpHint: React.FC<HelpHintProps> = ({ children, trigger, align = 'right', side = 'bottom', label = 'More information', className = '', inline = false, portal = false }) => {
  const [pinnedOpen, setPinnedOpen] = useState(false);
  const [dismissed, setDismissed] = useState(false);
  const [hovered, setHovered] = useState(false);
  const [focused, setFocused] = useState(false);
  const [portalPos, setPortalPos] = useState<{ top: number; left: number } | null>(null);
  const rootRef = useRef<HTMLDivElement>(null);
  const buttonRef = useRef<HTMLButtonElement>(null);
  const cardRef = useRef<HTMLDivElement>(null);
  const tipId = useId();

  const portalOpen = portal && (pinnedOpen || (!dismissed && (hovered || focused)));
  const inlineEscapeActive = shouldCaptureInlineEscape(portal, pinnedOpen, dismissed, focused);

  useEffect(() => {
    if (!pinnedOpen && !inlineEscapeActive) return undefined;
    const onDown = (e: PointerEvent) => {
      if (e.target instanceof Node && !rootRef.current?.contains(e.target)) setPinnedOpen(false);
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        setPinnedOpen(false);
        setFocused(false);
        setDismissed(true);
      }
    };
    const listenPointer = !portal && pinnedOpen;
    if (listenPointer) document.addEventListener('pointerdown', onDown);
    if (inlineEscapeActive) document.addEventListener('keydown', onKey, true);
    return () => {
      if (listenPointer) document.removeEventListener('pointerdown', onDown);
      if (inlineEscapeActive) document.removeEventListener('keydown', onKey, true);
    };
  }, [portal, pinnedOpen, inlineEscapeActive]);

  useLayoutEffect(() => {
    if (!portalOpen) {
      setPortalPos(null);
      return undefined;
    }
    const anchor = buttonRef.current;
    const card = cardRef.current;
    if (!anchor || !card) return undefined;
    const EDGE = 8;
    const GAP = 6;
    const a = anchor.getBoundingClientRect();
    const c = card.getBoundingClientRect();
    const above = a.top - GAP - c.height;
    const below = a.bottom + GAP;
    const top = side === 'top'
      ? (above >= EDGE || below + c.height > window.innerHeight - EDGE ? above : below)
      : (below + c.height <= window.innerHeight - EDGE || above < EDGE ? below : above);
    const preferredLeft = align === 'right' ? a.right - c.width : a.left;
    const left = Math.min(Math.max(EDGE, preferredLeft), Math.max(EDGE, window.innerWidth - EDGE - c.width));
    setPortalPos({ top: Math.max(EDGE, top), left });

    const closeAll = () => {
      setPinnedOpen(false);
      setHovered(false);
      setFocused(false);
    };
    const onDown = (e: PointerEvent) => {
      const target = e.target;
      if (target instanceof Node && !rootRef.current?.contains(target) && !cardRef.current?.contains(target)) {
        closeAll();
      }
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.key === 'Escape') {
        e.stopPropagation();
        closeAll();
        setDismissed(true);
      }
    };
    window.addEventListener('scroll', closeAll, true);
    window.addEventListener('resize', closeAll);
    document.addEventListener('pointerdown', onDown);
    document.addEventListener('keydown', onKey, true);
    return () => {
      window.removeEventListener('scroll', closeAll, true);
      window.removeEventListener('resize', closeAll);
      document.removeEventListener('pointerdown', onDown);
      document.removeEventListener('keydown', onKey, true);
    };
  }, [portalOpen, align, side]);

  return (
    <div
      ref={rootRef}
      onMouseEnter={() => setDismissed(false)}
      onPointerEnter={e => {
        if (portal && e.pointerType === 'mouse') {
          setDismissed(false);
          setHovered(true);
        }
      }}
      onPointerLeave={e => {
        if (portal && e.pointerType === 'mouse') setHovered(false);
      }}
      onFocus={e => {
        setDismissed(false);
        if (e.target instanceof Element && e.target.matches(':focus-visible')) setFocused(true);
      }}
      onBlur={e => {
        if (!e.currentTarget.contains(e.relatedTarget as Node | null)) {
          setPinnedOpen(false);
          setFocused(false);
        }
      }}
      onKeyDown={e => {
        if (e.key === 'Escape' && (pinnedOpen || !dismissed)) {
          e.stopPropagation();
          setPinnedOpen(false);
          setHovered(false);
          setFocused(false);
          setDismissed(true);
        }
      }}
      className={`group ${inline ? 'static' : 'relative'} flex items-center justify-center ${className}`}
    >
      <button
        ref={buttonRef}
        type="button"
        onClick={e => {
          e.stopPropagation();
          setDismissed(false);
          setPinnedOpen(o => !o);
        }}
        aria-label={label}
        aria-expanded={pinnedOpen}
        aria-describedby={!portal || portalOpen ? tipId : undefined}
        className={`${CONTROL_FOCUS} flex items-center justify-center rounded-full border-0 bg-transparent cursor-help ${trigger ? 'p-0' : inline ? 'p-1 -my-1' : 'p-2 -my-2 -mr-2 md:p-1 md:my-0 md:-mr-1'}`}
      >
        {trigger ?? (
          <HelpCircle className="w-4 h-4 md:w-3 md:h-3 text-on-surface-variant group-hover:text-primary group-focus-within:text-primary transition-colors ease-md3" aria-hidden="true" />
        )}
      </button>
      {portal ? (
        portalOpen && createPortal(
          <div
            ref={cardRef}
            id={tipId}
            role="tooltip"
            style={{ top: portalPos?.top ?? 0, left: portalPos?.left ?? 0, opacity: portalPos ? 1 : 0 }}
            className="fixed z-[100] w-[calc(100vw-2rem)] max-w-[304px] md:w-[240px] md:max-w-none transition-opacity duration-150"
          >
            <div className={tooltipCardClass}>
              {children}
            </div>
          </div>,
          document.body,
        )
      ) : (
        <div
          id={tipId}
          role="tooltip"
          className={`absolute ${align === 'right' && !inline ? 'right-0' : 'left-0'} ${side === 'top' ? 'bottom-full mb-1.5' : 'top-full mt-1.5'} w-[calc(100vw-2rem)] max-w-[304px] md:w-[218px] md:max-w-none transition-opacity duration-200 z-50 cursor-default ${
            pinnedOpen
              ? 'opacity-100 pointer-events-auto'
              : dismissed
                ? 'opacity-0 pointer-events-none'
                : 'opacity-0 pointer-events-none group-hover:opacity-100 group-focus-within:opacity-100'
          }`}
        >
          <div className={tooltipCardClass}>
            {children}
          </div>
        </div>
      )}
    </div>
  );
};

/** A labelled entry inside a HelpHint ("Term" + explanation). */
export const HintItem: React.FC<{ term: string; children: React.ReactNode; last?: boolean }> = ({ term, children, last }) => (
  <div className={`${last ? '' : 'mb-2'} flex flex-col gap-0.5`}>
    <span className="font-semibold text-on-surface-variant">{term}</span>
    <span>{children}</span>
  </div>
);
