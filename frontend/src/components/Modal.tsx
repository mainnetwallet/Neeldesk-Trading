import { useCallback, useEffect, useRef, type ReactNode } from 'react';

/**
 * Accessible modal: `role="dialog"` + `aria-modal`, Escape to close, a real focus trap
 * (Tab/Shift+Tab cycle inside), focus restored to the opener on close, and body scroll
 * locked while open.
 */

export interface ModalProps {
  open: boolean;
  title: string;
  onClose: () => void;
  children: ReactNode;
  footer?: ReactNode;
  /** Wider dialog for the LIVE confirmation evidence table. */
  wide?: boolean;
  /** Initial focus target; defaults to the first focusable element. */
  initialFocusRef?: React.RefObject<HTMLElement | null>;
  labelledBy?: string;
  testId?: string;
  dismissable?: boolean;
}

const FOCUSABLE =
  'a[href], button:not([disabled]), input:not([disabled]), select:not([disabled]), textarea:not([disabled]), [tabindex]:not([tabindex="-1"])';

export function Modal({
  open,
  title,
  onClose,
  children,
  footer,
  wide = false,
  initialFocusRef,
  labelledBy,
  testId,
  dismissable = true,
}: ModalProps) {
  const dialogRef = useRef<HTMLDivElement>(null);
  const restoreRef = useRef<HTMLElement | null>(null);

  const focusFirst = useCallback(() => {
    const node = dialogRef.current;
    if (!node) return;
    const target = initialFocusRef?.current ?? node.querySelector<HTMLElement>(FOCUSABLE);
    target?.focus();
  }, [initialFocusRef]);

  useEffect(() => {
    if (!open) return;
    restoreRef.current = document.activeElement as HTMLElement | null;
    const timer = window.setTimeout(focusFirst, 0);

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape' && dismissable) {
        event.stopPropagation();
        onClose();
        return;
      }
      if (event.key !== 'Tab') return;
      const node = dialogRef.current;
      if (!node) return;
      const focusables = Array.from(node.querySelectorAll<HTMLElement>(FOCUSABLE)).filter(
        (el) => el.offsetParent !== null || el === document.activeElement,
      );
      if (focusables.length === 0) {
        event.preventDefault();
        return;
      }
      const first = focusables[0];
      const last = focusables[focusables.length - 1];
      const active = document.activeElement as HTMLElement | null;
      if (!event.shiftKey && active === last) {
        event.preventDefault();
        first.focus();
      } else if (event.shiftKey && (active === first || !node.contains(active))) {
        event.preventDefault();
        last.focus();
      }
    };

    document.addEventListener('keydown', onKeyDown, true);
    const previousOverflow = document.body.style.overflow;
    document.body.style.overflow = 'hidden';

    return () => {
      window.clearTimeout(timer);
      document.removeEventListener('keydown', onKeyDown, true);
      document.body.style.overflow = previousOverflow;
      restoreRef.current?.focus?.();
    };
  }, [open, onClose, focusFirst, dismissable]);

  if (!open) return null;

  return (
    <div
      className="modal-backdrop"
      onMouseDown={(e) => {
        if (dismissable && e.target === e.currentTarget) onClose();
      }}
    >
      <div
        ref={dialogRef}
        className="modal"
        style={wide ? { maxWidth: 'min(920px, 96vw)' } : undefined}
        role="dialog"
        aria-modal="true"
        aria-labelledby={labelledBy ?? 'nd-modal-title'}
        data-testid={testId}
      >
        <header className="modal-head">
          <h2 id={labelledBy ?? 'nd-modal-title'} className="label m-0 text-ink">
            {title}
          </h2>
          {dismissable ? (
            <button type="button" className="btn" onClick={onClose} aria-label="Close dialog">
              Close
            </button>
          ) : null}
        </header>
        <div className="modal-body">{children}</div>
        {footer ? <footer className="modal-foot">{footer}</footer> : null}
      </div>
    </div>
  );
}
