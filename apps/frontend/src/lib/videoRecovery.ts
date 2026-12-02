/**
 * Recovers <video> playback when a signed storage link expires mid-match.
 *
 * Players point at an API path (for example /api/public/.../recording) that
 * answers with a short-lived redirect to private storage. If the signature
 * expires while someone is watching or seeking, the browser reports a media
 * error. Re-assigning the original API path asks the server for a fresh link;
 * playback then resumes from the same second.
 */

const MAX_RETRIES = 3;
const RETRY_WINDOW_MS = 60_000;
// MediaError codes: 2 = network failure (expired link), 4 = source unusable (403 on reload).
const RECOVERABLE_CODES = new Set([2, 4]);

type RecoveryState = { attempts: number[] };

const states = new WeakMap<HTMLVideoElement, RecoveryState>();

function isRecoverable(video: HTMLVideoElement): boolean {
  const original = video.getAttribute('src');
  if (!original || original.startsWith('blob:') || original.startsWith('data:')) return false;
  // Local replays (desktop agent) and same-origin files are not signed links.
  if (/^https?:\/\/(127\.0\.0\.1|localhost)(:\d+)?\//.test(original)) return false;
  const code = video.error?.code;
  return code !== undefined && RECOVERABLE_CODES.has(code);
}

export function recoverVideo(video: HTMLVideoElement, now: number = Date.now()): boolean {
  if (!isRecoverable(video)) return false;
  const state = states.get(video) ?? { attempts: [] };
  state.attempts = state.attempts.filter((time) => now - time < RETRY_WINDOW_MS);
  if (state.attempts.length >= MAX_RETRIES) return false;
  state.attempts.push(now);
  states.set(video, state);

  const resumeAt = Number.isFinite(video.currentTime) ? video.currentTime : 0;
  const wasPlaying = !video.paused && !video.ended;
  const original = video.getAttribute('src')!;

  const restore = () => {
    if (resumeAt > 0) {
      try {
        video.currentTime = resumeAt;
      } catch {
        // Some browsers reject seeks before enough data is buffered.
      }
    }
    if (wasPlaying) void video.play().catch(() => undefined);
  };
  video.addEventListener('loadedmetadata', restore, { once: true });
  video.src = original;
  video.load();
  return true;
}

let installed = false;

export function installVideoRecovery(target: Document = document): void {
  if (installed) return;
  installed = true;
  // Media "error" events do not bubble, so listen during the capture phase.
  target.addEventListener(
    'error',
    (event) => {
      if (event.target instanceof HTMLVideoElement) recoverVideo(event.target);
    },
    true,
  );
}
