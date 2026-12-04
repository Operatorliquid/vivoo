import type { OwnerHighlight } from '../../lib/api';

/** Calendar day of a moment in the viewer's own time zone, as a date input gives it (YYYY-MM-DD). */
export function dayOf(value: string): string {
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return '';
  const two = (part: number) => String(part).padStart(2, '0');
  return `${date.getFullYear()}-${two(date.getMonth() + 1)}-${two(date.getDate())}`;
}

const plain = (text: string) => text.normalize('NFD').replace(/[̀-ͯ]/g, '').toLocaleLowerCase('es').trim();

/**
 * Highlights of one day and/or of one player.
 *
 * The name is matched without accents or capitals, so "jose" finds "José".
 */
export function filterHighlights<T extends Pick<OwnerHighlight, 'occurred_at' | 'players'>>(
  highlights: T[], day: string, player: string,
): T[] {
  const wanted = plain(player);
  return highlights.filter((highlight) => (
    (!day || dayOf(highlight.occurred_at) === day)
    && (!wanted || highlight.players.some((name) => plain(name).includes(wanted)))
  ));
}
