/**
 * Full matches from H.265 (4K) cameras are published twice: the camera's
 * original 4K file and a 1080p H.264 copy for devices that cannot play H.265.
 */

export type MatchQuality = '4k' | '1080p';

const PREFERENCE_KEY = 'vivoo.matchQuality';
let hevcSupport: boolean | null = null;

export function isHevc(codec: string | null | undefined): boolean {
  return Boolean(codec && codec.toLowerCase().startsWith('hevc'));
}

/** Whether this browser can decode the camera's H.265 (hvc1) MP4. */
export function supportsHevc(): boolean {
  if (hevcSupport !== null) return hevcSupport;
  try {
    const probe = document.createElement('video');
    hevcSupport = ['hvc1.1.6.L150.B0', 'hvc1.1.6.L153.B0', 'hvc1.2.4.L150.B0']
      .some((codec) => probe.canPlayType(`video/mp4; codecs="${codec}"`) !== '');
  } catch {
    hevcSupport = false;
  }
  return hevcSupport;
}

export function storedQuality(): MatchQuality | null {
  try {
    const value = window.localStorage.getItem(PREFERENCE_KEY);
    return value === '4k' || value === '1080p' ? value : null;
  } catch {
    return null;
  }
}

export function storeQuality(quality: MatchQuality): void {
  try {
    window.localStorage.setItem(PREFERENCE_KEY, quality);
  } catch {
    // Private mode or blocked storage: the choice simply is not remembered.
  }
}

export type MatchSources = {
  primary: string | null;
  fallback: string | null;
  codec: string | null | undefined;
};

/** The variant to start with: 4K when it can play here, otherwise 1080p. */
export function initialQuality(sources: MatchSources, canPlayHevc = supportsHevc()): MatchQuality {
  if (!isHevc(sources.codec)) return '4k';
  const preferred = storedQuality();
  if (preferred === '1080p' && sources.fallback) return '1080p';
  if (canPlayHevc || !sources.fallback) return '4k';
  return '1080p';
}

/** URL to play for ``quality`` (null when nothing playable exists yet). */
export function sourceFor(sources: MatchSources, quality: MatchQuality, canPlayHevc = supportsHevc()): string | null {
  if (quality === '1080p' && sources.fallback) return sources.fallback;
  if (isHevc(sources.codec) && !canPlayHevc && !sources.fallback) return null;
  return sources.primary;
}

/** Best URL for previews and thumbnails, without any user choice. */
export function bestSource(sources: MatchSources, canPlayHevc = supportsHevc()): string | null {
  return sourceFor(sources, initialQuality(sources, canPlayHevc), canPlayHevc);
}
