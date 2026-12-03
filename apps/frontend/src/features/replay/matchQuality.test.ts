// @vitest-environment jsdom
import { beforeEach, describe, expect, it } from 'vitest';

import { bestSource, initialQuality, sourceFor, storeQuality } from './matchQuality';

const hevc = { primary: '/4k.mp4', fallback: '/1080p.mp4', codec: 'hevc' };

describe('match quality', () => {
  beforeEach(() => window.localStorage.clear());

  it('plays 4K where H.265 is supported', () => {
    expect(initialQuality(hevc, true)).toBe('4k');
    expect(bestSource(hevc, true)).toBe('/4k.mp4');
  });

  it('falls back to 1080p where H.265 cannot play', () => {
    expect(initialQuality(hevc, false)).toBe('1080p');
    expect(bestSource(hevc, false)).toBe('/1080p.mp4');
  });

  it('has nothing to play until the 1080p copy exists on devices without H.265', () => {
    const pending = { ...hevc, fallback: null };
    expect(bestSource(pending, false)).toBeNull();
    expect(bestSource(pending, true)).toBe('/4k.mp4');
  });

  it('remembers a manual 1080p choice', () => {
    storeQuality('1080p');
    expect(initialQuality(hevc, true)).toBe('1080p');
    expect(sourceFor(hevc, '1080p', true)).toBe('/1080p.mp4');
  });

  it('leaves H.264 matches untouched', () => {
    const h264 = { primary: '/match.mp4', fallback: null, codec: 'h264' };
    expect(bestSource(h264, false)).toBe('/match.mp4');
    expect(initialQuality({ ...h264, codec: null }, false)).toBe('4k');
  });
});
