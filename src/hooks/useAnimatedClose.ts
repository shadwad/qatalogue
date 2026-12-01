import React, { useState, useEffect, useRef, useCallback } from 'react';

// Must match .animate-modal-out duration in index.css
const EXIT_MS = 180;

/** Tracks whether a pointer interaction both started and ended on the modal backdrop itself. */
export function createBackdropGuard() {
  let armed = false;
  return {
    onPointerDown(isSelf: boolean): void {
      armed = isSelf;
    },
    onClick(isSelf: boolean): boolean {
      const shouldClose = armed && isSelf;
      armed = false;
      return shouldClose;
    },
  };
}

/**
 * Plays the modal pop-out animation before actually unmounting.
 * Spread `backdropProps` onto the backdrop overlay and `onAnimationEnd` onto the modal card.
 */
export function useAnimatedClose(onClose: () => void) {
  const [isClosing, setIsClosing] = useState(false);
  const doneRef = useRef(false);
  const backdropGuardRef = useRef<ReturnType<typeof createBackdropGuard> | null>(null);
  if (!backdropGuardRef.current) backdropGuardRef.current = createBackdropGuard();

  const finish = useCallback(() => {
    if (doneRef.current) return;
    doneRef.current = true;
    onClose();
  }, [onClose]);

  const close = useCallback(() => setIsClosing(true), []);

  // Fallback in case animationend never fires (e.g. tab hidden)
  useEffect(() => {
    if (!isClosing) return;
    const t = window.setTimeout(finish, EXIT_MS + 60);
    return () => window.clearTimeout(t);
  }, [isClosing, finish]);

  const onAnimationEnd = (e: React.AnimationEvent<HTMLElement>) => {
    if (isClosing && e.target === e.currentTarget) finish();
  };

  return {
    isClosing,
    close,
    overlayClass: isClosing ? 'animate-overlay-out pointer-events-none' : 'animate-overlay-in',
    cardClass: isClosing ? 'animate-modal-out' : 'animate-modal-in',
    onAnimationEnd,
    backdropProps: {
      onPointerDown: (e: React.PointerEvent<HTMLElement>) => {
        backdropGuardRef.current!.onPointerDown(e.target === e.currentTarget);
      },
      onClick: (e: React.MouseEvent<HTMLElement>) => {
        if (backdropGuardRef.current!.onClick(e.target === e.currentTarget)) close();
      },
    },
  };
}
