import { describe, expect, it } from 'vitest';
import { dayOf, filterHighlights } from './filterHighlights';

const at = (day: number, hour: number) => new Date(2026, 11, day, hour, 30).toISOString();
const clips = [
  { id: 'a', occurred_at: at(3, 20), players: ['Juan Manuel Ferzzola'] },
  { id: 'b', occurred_at: at(3, 23), players: ['José Pérez', 'Mariano'] },
  { id: 'c', occurred_at: at(4, 9), players: [] },
];
const ids = (list: { id: string }[]) => list.map((item) => item.id);

describe('filterHighlights', () => {
  it('keeps everything without filters', () => {
    expect(ids(filterHighlights(clips, '', '  '))).toEqual(['a', 'b', 'c']);
  });

  it('filters by the local calendar day, also late at night', () => {
    expect(dayOf(at(3, 23))).toBe('2026-12-03');
    expect(ids(filterHighlights(clips, '2026-12-03', ''))).toEqual(['a', 'b']);
    expect(ids(filterHighlights(clips, '2026-12-04', ''))).toEqual(['c']);
    expect(filterHighlights(clips, '2026-12-05', '')).toEqual([]);
  });

  it('finds a player without accents or capitals, in any position', () => {
    expect(ids(filterHighlights(clips, '', 'jose'))).toEqual(['b']);
    expect(ids(filterHighlights(clips, '', 'FERZZ'))).toEqual(['a']);
    expect(ids(filterHighlights(clips, '', 'mariano'))).toEqual(['b']);
    expect(filterHighlights(clips, '', 'nadie')).toEqual([]);
  });

  it('combines both filters', () => {
    expect(ids(filterHighlights(clips, '2026-12-03', 'juan'))).toEqual(['a']);
    expect(filterHighlights(clips, '2026-12-04', 'juan')).toEqual([]);
  });

  it('ignores a moment without a valid date when a day is asked for', () => {
    expect(filterHighlights([{ occurred_at: 'x', players: [] }], '2026-12-03', '')).toEqual([]);
  });
});
