import { describe, expect, it } from 'vitest';
import { contentBox, removePlainBackground } from './watermark';

/** A w x h picture filled with one colour; draw(x, y) may return another colour for a pixel. */
function picture(w: number, h: number, fill: number[], draw: (x: number, y: number) => number[] | null) {
  const data = new Uint8ClampedArray(w * h * 4);
  for (let y = 0; y < h; y += 1) {
    for (let x = 0; x < w; x += 1) {
      const colour = draw(x, y) ?? fill;
      data.set([colour[0], colour[1], colour[2], colour[3] ?? 255], (y * w + x) * 4);
    }
  }
  return data;
}
const alpha = (data: Uint8ClampedArray, w: number, x: number, y: number) => data[(y * w + x) * 4 + 3];

describe('club mark for the videos', () => {
  it('removes the black square around a logo but keeps the dark parts inside it', () => {
    // a white ring on black with a dark-grey disc inside (a racket face): only the outside goes
    const data = picture(40, 40, [0, 0, 0], (x, y) => {
      const d = Math.hypot(x - 20, y - 20);
      if (d < 8) return [34, 34, 34];
      if (d < 12) return [255, 255, 255];
      return null;
    });
    const share = removePlainBackground(data, 40, 40);
    expect(share).toBeGreaterThan(0.6);
    expect(alpha(data, 40, 1, 1)).toBe(0);          // background gone
    expect(alpha(data, 40, 20, 10)).toBe(255);      // the ring stays
    expect(alpha(data, 40, 20, 20)).toBe(255);      // and so does the dark face it encloses
    expect(contentBox(data, 40, 40)).toEqual({ x: 9, y: 9, width: 23, height: 23 });
  });

  it('removes a white background too', () => {
    const data = picture(20, 20, [255, 255, 255], (x, y) => (x > 6 && x < 13 && y > 6 && y < 13 ? [200, 0, 0] : null));
    expect(removePlainBackground(data, 20, 20)).toBeGreaterThan(0.8);
    expect(alpha(data, 20, 0, 0)).toBe(0);
    expect(alpha(data, 20, 9, 9)).toBe(255);
  });

  it('leaves a picture that is already transparent, or that is a photo, as it is', () => {
    const transparent = picture(10, 10, [0, 0, 0, 0], (x, y) => (x === 5 && y === 5 ? [255, 0, 0, 255] : null));
    expect(removePlainBackground(transparent, 10, 10)).toBe(0);
    expect(alpha(transparent, 10, 5, 5)).toBe(255);
    const photo = picture(10, 10, [0, 0, 0], (x) => [x * 25, 90, 200 - x * 10]);
    expect(removePlainBackground(photo, 10, 10)).toBe(0);
    expect(alpha(photo, 10, 0, 0)).toBe(255);
  });
});
