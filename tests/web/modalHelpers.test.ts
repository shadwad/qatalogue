import assert from 'node:assert/strict';
import test from 'node:test';
import { createBackdropGuard } from '../../src/hooks/useAnimatedClose';
import { createInertCounter, type InertTarget } from '../../src/hooks/useDialog';
import { partitionCorpusScope } from '../../src/components/Modals/MethodologyModal';
import { resolveKnownPages } from '../../src/components/Statistics/PaperEvidence';
import { shouldCaptureInlineEscape } from '../../src/components/ui/HelpHint';

test('createBackdropGuard only closes when pointerdown and click both target the backdrop', () => {
  const guard = createBackdropGuard();

  // Clicking on the backdrop directly arms and closes once, then resets.
  guard.onPointerDown(true);
  assert.equal(guard.onClick(true), true);
  assert.equal(guard.onClick(true), false);

  // Starting a drag/selection inside the card (false) and releasing on the backdrop (true) does not close.
  guard.onPointerDown(false);
  assert.equal(guard.onClick(true), false);

  // Pressing on backdrop then clicking inside the card disarms the guard.
  guard.onPointerDown(true);
  assert.equal(guard.onClick(false), false);
  assert.equal(guard.onClick(true), false);
});

test('createInertCounter reference-counts stacked dialogs cleanly', () => {
  const attrs = new Map<string, string>();
  const target: InertTarget = {
    inert: false,
    setAttribute: (name, value) => { attrs.set(name, value); },
    removeAttribute: (name) => { attrs.delete(name); },
  };
  const counter = createInertCounter();

  counter.acquire(target);
  assert.equal(counter.count, 1);
  assert.equal(target.inert, true);
  assert.equal(attrs.get('aria-hidden'), 'true');

  // Opening a stacked modal increments count and keeps the background isolated.
  counter.acquire(target);
  assert.equal(counter.count, 2);
  assert.equal(target.inert, true);
  assert.equal(attrs.get('aria-hidden'), 'true');

  // Closing the top modal keeps the background inert while the first modal stays open.
  counter.release(target);
  assert.equal(counter.count, 1);
  assert.equal(target.inert, true);
  assert.equal(attrs.get('aria-hidden'), 'true');

  // Closing the last modal restores interactivity; extra releases stay safe no-ops.
  counter.release(target);
  assert.equal(counter.count, 0);
  assert.equal(target.inert, false);
  assert.equal(attrs.has('aria-hidden'), false);

  counter.release(target);
  assert.equal(counter.count, 0);
  assert.equal(target.inert, false);
});

test('resolveKnownPages preserves pagination footer across page transitions without leaking across keys', () => {
  const initial = { key: '', pages: 0 };
  const loaded = resolveKnownPages(initial, 'papers:Topic', 50, 20);
  assert.equal(loaded.pages, 3);

  // Turning page sets data?.total to undefined briefly; keep known page count for the same key.
  const pending = resolveKnownPages(loaded.next, 'papers:Topic', undefined, 20);
  assert.equal(pending.pages, 3);

  // Switching to another tab/selection resets unknown pages cleanly to 0 until loaded.
  const switched = resolveKnownPages(loaded.next, 'institutions:Topic', undefined, 20);
  assert.equal(switched.pages, 0);
});

test('partitionCorpusScope separates dedicated/broad venues and core/adjacent topics', () => {
  const out = partitionCorpusScope({
    venues: [
      { name: 'PRX Quantum', openalex_id: 'S1', requires_topic_filter: false },
      { name: 'Nature', openalex_id: 'S2', requires_topic_filter: true },
    ],
    corpus_topics: [
      { name: 'Quantum Computing', openalex_id: 'T1', match: 'any' },
      { name: 'Condensed Matter', openalex_id: 'T2', match: 'primary' },
    ],
  });
  assert.deepEqual(out.dedicatedVenues.map(v => v.openalex_id), ['S1']);
  assert.deepEqual(out.broadVenues.map(v => v.openalex_id), ['S2']);
  assert.deepEqual(out.coreTopics.map(t => t.openalex_id), ['T1']);
  assert.deepEqual(out.adjacentTopics.map(t => t.openalex_id), ['T2']);
});

test('shouldCaptureInlineEscape captures Escape only for open inline hints and yields after dismissal', () => {
  assert.equal(shouldCaptureInlineEscape(true, true, false, true), false);
  assert.equal(shouldCaptureInlineEscape(false, true, true, false), true);
  assert.equal(shouldCaptureInlineEscape(false, false, false, true), true);
  assert.equal(shouldCaptureInlineEscape(false, false, true, true), false);
  assert.equal(shouldCaptureInlineEscape(false, false, false, false), false);
});
