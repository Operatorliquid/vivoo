import { useEffect, useState } from 'react';
import { localAgentReplaysUrl, localReplayMediaUrl } from '../../lib/api';
import type { LocalReplay, OwnerCamera } from '../../lib/api';

export type LocalReplayItem = LocalReplay & { camera_id: string; field_id: string; url: string };

/**
 * Finished matches stored on this computer by the capture agent.
 *
 * Only the vivoo app at the club can reach the agent: anywhere else every
 * request fails quickly and the list stays empty, so callers fall back to the
 * cloud copy without special cases.
 */
export function useLocalReplays(cameras: OwnerCamera[], enabled = true): LocalReplayItem[] {
  const [items, setItems] = useState<LocalReplayItem[]>([]);
  const key = cameras.map((camera) => `${camera.id}:${camera.field_id}`).join('|');

  useEffect(() => {
    if (!enabled || cameras.length === 0) { setItems([]); return undefined; }
    let active = true;
    const load = async () => {
      const lists = await Promise.all(cameras.map(async (camera) => {
        const controller = new AbortController();
        const timeout = window.setTimeout(() => controller.abort(), 1500);
        try {
          const response = await fetch(localAgentReplaysUrl(camera.id), { signal: controller.signal });
          if (!response.ok) return [];
          const body = await response.json() as { replays?: LocalReplay[] };
          return (body.replays ?? []).map((replay) => ({
            ...replay,
            camera_id: camera.id,
            field_id: camera.field_id,
            url: localReplayMediaUrl(replay.session_id, camera.id),
          }));
        } catch {
          return [];
        } finally {
          window.clearTimeout(timeout);
        }
      }));
      if (active) {
        const unique = new Map<string, LocalReplayItem>();
        for (const item of lists.flat()) if (!unique.has(item.session_id)) unique.set(item.session_id, item);
        setItems([...unique.values()].sort((a, b) => b.finished_at.localeCompare(a.finished_at)));
      }
    };
    void load();
    const interval = window.setInterval(() => void load(), 10_000);
    return () => { active = false; window.clearInterval(interval); };
    // eslint-disable-next-line react-hooks/exhaustive-deps -- cameras are compared by id
  }, [key, enabled]);

  return items;
}
