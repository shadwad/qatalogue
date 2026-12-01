import React, { Suspense, useId, useRef } from 'react';
import { createPortal } from 'react-dom';
import { X } from 'lucide-react';
import { useAnimatedClose } from '../../hooks/useAnimatedClose';
import { useDialog } from '../../hooks/useDialog';
import { CONTROL_FOCUS } from '../ui/Controls';
import { ErrorBoundary } from '../ui/ErrorBoundary';
import { LoadFailure } from '../ui/LoadFailure';
import { Tooltip } from '../ui/Tooltip';

function ModalErrorFallback({ title, onClose }: { title: string; onClose: () => void }) {
  const cardRef = useRef<HTMLDivElement>(null);
  const { isClosing, close, overlayClass, cardClass, onAnimationEnd, backdropProps } = useAnimatedClose(onClose);
  useDialog(cardRef, close, !isClosing);
  const titleId = useId();

  return createPortal(
    <div className={`fixed inset-0 z-50 flex items-center justify-center p-4 glass-overlay ${overlayClass}`} {...backdropProps}>
      <div
        ref={cardRef}
        role="dialog"
        aria-modal="true"
        aria-labelledby={titleId}
        onClick={e => e.stopPropagation()}
        onAnimationEnd={onAnimationEnd}
        className={`flex max-h-[85dvh] w-full max-w-[460px] flex-col overflow-hidden border border-outline bg-surface shadow-popover ${cardClass}`}
      >
        <div className="flex shrink-0 items-center justify-between border-b border-outline px-6 py-5">
          <h2 id={titleId} className="m-0 font-display text-xl font-extrabold uppercase tracking-tight text-on-surface">
            {title}
          </h2>
          <Tooltip contents content="Close">
            <button
              type="button"
              onClick={close}
              aria-label="Close"
              className={`${CONTROL_FOCUS} flex cursor-pointer items-center justify-center rounded-full border border-transparent bg-transparent p-2 text-on-surface shadow-interactive transition-colors hover:bg-on-surface/5 press-scale`}
            >
              <X className="h-5 w-5" aria-hidden="true" />
            </button>
          </Tooltip>
        </div>
        <div className="px-6 py-8">
          <LoadFailure
            what={title}
            hint="Check your connection and reload the page."
            retryLabel="Reload"
            onRetry={() => window.location.reload()}
          />
        </div>
      </div>
    </div>,
    document.body,
  );
}

/** Isolates lazy-loaded modals behind a dismissible dialog error boundary so chunk failures never crash the app. */
export function ModalBoundary({
  title,
  onClose,
  children,
}: {
  title: string;
  onClose: () => void;
  children: React.ReactNode;
}) {
  return (
    <ErrorBoundary fallback={<ModalErrorFallback title={title} onClose={onClose} />}>
      <Suspense fallback={null}>
        {children}
      </Suspense>
    </ErrorBoundary>
  );
}
