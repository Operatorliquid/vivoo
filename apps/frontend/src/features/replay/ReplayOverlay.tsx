import { useEffect, useRef } from 'react';
import { createPortal } from 'react-dom';
import { Button } from '@courtvision/design-system';

/**
 * Full-screen replay for the club TV. The video plays straight from the club
 * computer, so it is ready the moment the match ends.
 */
export function ReplayOverlay({ src, title, onClose }: { src: string; title: string; onClose: () => void }) {
  const root = useRef<HTMLDivElement>(null);

  useEffect(() => {
    const element = root.current;
    if (element?.requestFullscreen && !document.fullscreenElement) {
      element.requestFullscreen().catch(() => undefined);
    }
    const onKey = (event: KeyboardEvent) => { if (event.key === 'Escape') onClose(); };
    // Leaving full screen (Esc on the TV remote/keyboard) closes the replay, but
    // only after it was actually entered: some displays refuse full screen.
    let entered = false;
    const onFullscreen = () => {
      if (document.fullscreenElement) entered = true;
      else if (entered) onClose();
    };
    window.addEventListener('keydown', onKey);
    document.addEventListener('fullscreenchange', onFullscreen);
    return () => {
      window.removeEventListener('keydown', onKey);
      document.removeEventListener('fullscreenchange', onFullscreen);
      if (document.fullscreenElement) void document.exitFullscreen().catch(() => undefined);
    };
  }, [onClose]);

  // Portal: animated page containers create a containing block that would trap
  // a fixed element inside the content column instead of the whole screen.
  return createPortal(
    <div ref={root} className="replay-overlay" role="dialog" aria-modal="true" aria-label={title}>
      <video className="replay-overlay__video" src={src} controls autoPlay playsInline preload="auto" />
      <img className="video-mark" src="/vivoo-logo.svg" alt="" aria-hidden="true" />
      <div className="replay-overlay__bar">
        <b>{title}</b>
        <Button variant="secondary" size="sm" iconBefore="close" onClick={onClose}>Cerrar</Button>
      </div>
    </div>,
    document.body,
  );
}
