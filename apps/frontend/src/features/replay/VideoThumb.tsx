import { useEffect, useState } from 'react';
import { Icon } from '@courtvision/design-system';

/**
 * Still picture of a video for lists.
 *
 * Lists used to mount one `<video>` per card to show its first frame, which
 * made the browser open every 4K file at once. A list now only loads these
 * small pictures; the video itself is opened when the card is played.
 */
export function VideoThumb({ src, failedIcon = 'clip' }: { src: string | null | undefined; failedIcon?: 'clip' | 'warning' }) {
  // The address carries a short-lived ticket that changes on every refresh of
  // the list: keep the first one so the picture is not downloaded again.
  const [shown, setShown] = useState(src ?? null);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!shown && src) {
      setShown(src);
      setFailed(false);
    }
  }, [shown, src]);
  if (!shown || failed) {
    return <i className="video-thumb video-thumb--empty" aria-hidden="true"><Icon name={failedIcon} size={22} /></i>;
  }
  return <img className="video-thumb" src={shown} alt="" loading="lazy" decoding="async" onError={() => setFailed(true)} />;
}
