// @vitest-environment jsdom
import { describe, expect, it, vi } from 'vitest';

import { recoverVideo } from './videoRecovery';

function brokenVideo(src: string, code = 2): HTMLVideoElement {
  const video = document.createElement('video');
  video.setAttribute('src', src);
  Object.defineProperty(video, 'error', { value: { code }, configurable: true });
  Object.defineProperty(video, 'currentTime', { value: 1234, writable: true, configurable: true });
  video.load = vi.fn();
  return video;
}

describe('recoverVideo', () => {
  it('reloads the original API path so the server signs a fresh link', () => {
    const video = brokenVideo('/api/public/access/token/recording');
    expect(recoverVideo(video, 1_000)).toBe(true);
    expect(video.load).toHaveBeenCalledTimes(1);
    expect(video.getAttribute('src')).toBe('/api/public/access/token/recording');
  });

  it('stops retrying after three failures per minute', () => {
    const video = brokenVideo('/api/media/one');
    expect(recoverVideo(video, 1_000)).toBe(true);
    expect(recoverVideo(video, 2_000)).toBe(true);
    expect(recoverVideo(video, 3_000)).toBe(true);
    expect(recoverVideo(video, 4_000)).toBe(false);
    expect(recoverVideo(video, 70_000)).toBe(true);
  });

  it('leaves local replays and decode errors alone', () => {
    expect(recoverVideo(brokenVideo('http://127.0.0.1:8781/v1/replays/x.mp4'), 1_000)).toBe(false);
    expect(recoverVideo(brokenVideo('/api/media/one', 3), 1_000)).toBe(false);
  });
});
