import { useEffect, useState } from 'react';
import { SelectField } from '@courtvision/design-system';
import { localAgentStatusUrl } from '../../lib/api';
import type { DetectorPreset, OwnerCamera } from '../../lib/api';
import type { CameraPatch } from '../../app/useOwnerConsole';

/**
 * Sensibilidad del detector de gestos y diagnóstico en vivo.
 *
 * La sensibilidad se guarda en la nube: la app de la cancha la aplica sola en
 * segundos, así puede ajustarse desde cualquier lugar. El diagnóstico se lee
 * del agente local y sólo aparece en la PC de la cancha.
 */
export const DETECTOR_PRESET_LABELS: Record<DetectorPreset, { label: string; hint: string }> = {
  balanced: {
    label: 'Equilibrada (recomendada)',
    hint: 'Brazos arriba durante 1 segundo, en toda la cancha. Ignora remates y saques.',
  },
  strict: {
    label: 'Estricta',
    hint: 'Menos highlights accidentales: pide una V más abierta y sostenida 1,4 segundos.',
  },
  sensitive: {
    label: 'Sensible',
    hint: 'No se pierde ningún gesto: alcanza con 0,8 segundos. Puede marcar algún festejo de más.',
  },
};

// Versiones anteriores a 0.9.7 informan "0.9.0" y no leen la sensibilidad de la nube.
const CLOUD_SETTINGS_VERSION = [0, 9, 7];

function supportsCloudSettings(version: string | undefined) {
  const parts = (version ?? '').split('.').map((part) => Number.parseInt(part, 10) || 0);
  for (let index = 0; index < CLOUD_SETTINGS_VERSION.length; index += 1) {
    if ((parts[index] ?? 0) !== CLOUD_SETTINGS_VERSION[index]) return (parts[index] ?? 0) > CLOUD_SETTINGS_VERSION[index];
  }
  return true;
}

type Live = { people: number; raised: boolean; fps: number; lastGestureAt: string | null; version?: string; codec?: string | null; width?: number | null; height?: number | null };

export function DetectorSensitivity({
  camera,
  local,
  onSave,
}: {
  camera: OwnerCamera;
  /** En la app de la cancha hay un agente local al que pedirle el diagnóstico en vivo. */
  local: boolean;
  onSave: (cameraId: string, payload: CameraPatch) => Promise<boolean>;
}) {
  const [saving, setSaving] = useState(false);
  const [live, setLive] = useState<Live | null>(null);
  const preset: DetectorPreset = camera.detector_preset ?? 'balanced';

  // Diagnóstico rápido mientras se prueba el gesto en la cancha.
  useEffect(() => {
    if (!local) { setLive(null); return undefined; }
    let active = true;
    const refresh = () => {
      fetch(localAgentStatusUrl(camera.id))
        .then((response) => (response.ok ? response.json() : Promise.reject(new Error('offline'))))
        .then((status) => {
          if (!active) return;
          const state = status?.state ?? {};
          setLive({
            people: state.gesture_people_count ?? 0,
            raised: Boolean(state.gesture_arms_raised),
            fps: state.gesture_inference_fps ?? 0,
            lastGestureAt: state.last_gesture_at ?? null,
            version: status?.agent?.version,
            codec: state.video_codec ?? null,
            width: state.video_width ?? null,
            height: state.video_height ?? null,
          });
        })
        .catch(() => { if (active) setLive(null); });
    };
    refresh();
    const interval = window.setInterval(refresh, 1000);
    return () => { active = false; window.clearInterval(interval); };
  }, [camera.id, local]);

  const apply = async (next: DetectorPreset) => {
    setSaving(true);
    try { await onSave(camera.id, { detector_preset: next }); } finally { setSaving(false); }
  };

  const lastGesture = live?.lastGestureAt
    ? new Intl.DateTimeFormat('es-AR', { hour: '2-digit', minute: '2-digit', second: '2-digit' }).format(new Date(live.lastGestureAt))
    : 'ninguno todavía';
  const outdated = live !== null && !supportsCloudSettings(live.version);

  return (
    <div className="detector-sensitivity">
      <SelectField
        label="Sensibilidad del gesto"
        value={preset}
        disabled={saving}
        onChange={(event) => void apply(event.target.value as DetectorPreset)}
        hint={outdated
          ? 'Se aplicará cuando vivoo termine de actualizarse en esta PC (automático, sin partidos en curso).'
          : DETECTOR_PRESET_LABELS[preset].hint}
      >
        {(Object.keys(DETECTOR_PRESET_LABELS) as DetectorPreset[]).map((key) => (
          <option key={key} value={key}>{DETECTOR_PRESET_LABELS[key].label}</option>
        ))}
      </SelectField>
      {live ? (
        <dl className="detector-live" aria-live="polite">
          <div><dt>Personas</dt><dd>{live.people}</dd></div>
          <div className={live.raised ? 'is-on' : ''}><dt>Brazos arriba</dt><dd>{live.raised ? 'Sí' : 'No'}</dd></div>
          <div className={live.fps > 0 && live.fps < 2 ? 'is-warn' : ''}><dt>Análisis</dt><dd>{live.fps.toFixed(1)} FPS</dd></div>
          <div><dt>Último gesto</dt><dd>{lastGesture}</dd></div>
        </dl>
      ) : null}
      {live?.codec === 'hevc' ? (
        <p className="detector-sensitivity__warning" role="status">
          La cámara transmite en H.265. Para que los partidos se vean en cualquier TV o celular sin esperar,
          configurala en H.264 desde su app (calidad principal, sin códec inteligente).
        </p>
      ) : null}
      {live?.width && live.height ? <p className="t-meta">Imagen de la cámara: {live.width} × {live.height}</p> : null}
    </div>
  );
}
