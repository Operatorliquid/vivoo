import { useEffect, useRef, useState } from 'react';

import {
  type MatchQuality,
  type MatchSources,
  initialQuality,
  isHevc,
  sourceFor,
  storeQuality,
  supportsHevc,
} from './matchQuality';

type Props = MatchSources & {
  className?: string;
  autoPlay?: boolean;
  preload?: 'auto' | 'metadata' | 'none';
};

/**
 * Full-match player: starts in 4K when the device plays H.265, falls back to
 * the 1080p copy automatically, and offers a 4K / 1080p switch that keeps the
 * current second.
 */
export function MatchVideo({ primary, fallback, codec, className, autoPlay, preload = 'metadata' }: Props) {
  const sources = { primary, fallback, codec };
  const [quality, setQuality] = useState<MatchQuality>(() => initialQuality(sources));
  const [notice, setNotice] = useState<string | null>(null);
  const videoRef = useRef<HTMLVideoElement>(null);
  const resume = useRef<{ time: number; playing: boolean } | null>(null);
  const hevc = isHevc(codec);
  const src = sourceFor(sources, quality);

  // A 1080p copy that becomes ready while 4K cannot play here takes over.
  useEffect(() => {
    if (hevc && quality === '4k' && !supportsHevc() && fallback) setQuality('1080p');
  }, [fallback, hevc, quality]);

  const switchTo = (next: MatchQuality, remember = true) => {
    if (next === quality) return;
    const video = videoRef.current;
    if (video) resume.current = { time: video.currentTime, playing: !video.paused && !video.ended };
    if (remember) storeQuality(next);
    setNotice(null);
    setQuality(next);
  };

  if (!src) {
    return (
      <p className="match-video__notice" role="status">
        Este equipo no reproduce el video en 4K. La versión 1080p se está preparando; volvé en un rato.
      </p>
    );
  }

  return (
    <div className="match-video">
      <video
        ref={videoRef}
        key={src}
        className={className}
        controls
        playsInline
        autoPlay={autoPlay || Boolean(resume.current?.playing)}
        preload={preload}
        src={src}
        onLoadedMetadata={(event) => {
          const saved = resume.current;
          if (!saved) return;
          resume.current = null;
          const video = event.currentTarget;
          if (saved.time > 0) video.currentTime = saved.time;
          if (saved.playing) void video.play().catch(() => undefined);
        }}
        onError={(event) => {
          // 4K could not be decoded here: move to the 1080p copy on its own.
          const code = event.currentTarget.error?.code;
          if (hevc && quality === '4k' && fallback && (code === 3 || code === 4)) {
            switchTo('1080p', false);
            setNotice('Este equipo no reproduce el 4K: se muestra la versión 1080p.');
          }
        }}
      />
      {hevc ? (
        <div className="match-video__quality" role="group" aria-label="Calidad del video">
          <button
            type="button"
            className={quality === '4k' ? 'is-active' : undefined}
            aria-pressed={quality === '4k'}
            onClick={() => switchTo('4k')}
          >
            4K
          </button>
          <button
            type="button"
            className={quality === '1080p' ? 'is-active' : undefined}
            aria-pressed={quality === '1080p'}
            disabled={!fallback}
            title={fallback ? undefined : 'La versión 1080p se está preparando'}
            onClick={() => switchTo('1080p')}
          >
            1080p{fallback ? '' : ' · preparando'}
          </button>
        </div>
      ) : null}
      {notice ? <p className="match-video__notice" role="status">{notice}</p> : null}
    </div>
  );
}
