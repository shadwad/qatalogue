import { CONTROL_BUTTON } from '../ui/Controls';

export const DETAIL_INITIAL_ITEMS = 50;
export const DETAIL_PAGE_STEP = 100;

interface ShowMoreControlsProps {
  totalCount: number;
  visibleCount: number;
  onShowMore: () => void;
  onShowAll: () => void;
  className?: string;
}

/** Progressive-reveal controls for large child and paper lists inside expanded rows. */
export function ShowMoreControls({
  totalCount,
  visibleCount,
  onShowMore,
  onShowAll,
  className = '',
}: ShowMoreControlsProps) {
  const remaining = totalCount - visibleCount;
  if (remaining <= 0) return null;
  const nextBatch = Math.min(DETAIL_PAGE_STEP, remaining);

  return (
    <div
      className={`flex flex-wrap items-center gap-2 pt-2 ${className}`}
      onClick={(e) => e.stopPropagation()}
    >
      <button type="button" onClick={onShowMore} className={CONTROL_BUTTON}>
        Show {nextBatch.toLocaleString()} more ({remaining.toLocaleString()} remaining)
      </button>
      {remaining > DETAIL_PAGE_STEP && (
        <button type="button" onClick={onShowAll} className={CONTROL_BUTTON}>
          Show all
        </button>
      )}
    </div>
  );
}
