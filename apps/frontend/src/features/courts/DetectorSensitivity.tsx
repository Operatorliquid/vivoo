import { useEffect, useState } from 'react';
import { SelectField } from '@courtvision/design-system';
import { getLocalDetectorConfig, localAgentStatusUrl, updateLocalDetectorConfig } from '../../lib/api';
import type { LocalDetectorConfig, LocalDetectorPatch, OwnerCamera } from '../../lib/api';

/**
 * Sensibilidad del detector de gestos y diagnóstico en vivo. Los valores viven
 * en el agente local de la PC del club: el panel sólo los aplica por loopback,
 * igual que la calibración de zona.
 */
type Preset = 'normal' | 'high' | 'max';

export const DETECTOR_PRESETS: Record<Preset, { label: string; hint: string; values: Required<Omit<LocalDetectorPatch, 'pose_roi'>> }> = {
  normal: {
    label: 'Normal',
    hint: 'Pocos falsos positivos. Exige una V amplia y cerca de la cámara.',
    values: {
      pose_image_size: 960,
      pose_person_confidence: 0.30,
      pose_keypoint_confidence: 0.35,
      pose_min_person_height_ratio: 0.06,
      pose_min_wrist_spread_ratio: 0.45,
      gesture_min_local_motion: 0.10,
      gesture_min_wrist_lift_ratio: 0.15,
    },
  },
  high: {
    label: 'Alta',
    hint: 'Acepta una V más cerrada y personas más lejos. Puede marcar algún remate.',
    values: {
      pose_image_size: 960,
      pose_person_confidence: 0.20,
      pose_keypoint_confidence: 0.25,
      pose_min_person_height_ratio: 0.03,
      pose_min_wrist_spread_ratio: 0.30,
      gesture_min_local_motion: 0.04,
      gesture_min_wrist_lift_ratio: 0.10,
    },
  },
  max: {
    label: 'Máxima (cancha completa)',
    hint: 'Analiza la imagen en mayor resolución para ver el fondo de la cancha. Usa más CPU.',
    values: {
      pose_image_size: 1280,
      pose_person_confidence: 0.15,
      pose_keypoint_confidence: 0.20,
      pose_min_person_height_ratio: 0.02,
      pose_min_wrist_spread_ratio: 0.25,
      gesture_min_local_motion: 0.02,
      gesture_min_wrist_lift_ratio: 0.08,
    },
  },
};

function presetFor(config: LocalDetectorConfig): Preset | 'custom' {
  const detector = config.detector;
  const match = (Object.keys(DETECTOR_PRESETS) as Preset[]).find((key) => {
    const values = DETECTOR_PRESETS[key].values;
    return detector.image_size === values.pose_image_size
      && Math.abs(detector.person_confidence - values.pose_person_confidence) < 0.001
      && Math.abs(detector.min_wrist_spread_ratio - values.pose_min_wrist_spread_ratio) < 0.001;
  });
  return match ?? 'custom';
}

type Live = { people: number; tracked: number; raised: boolean; fps: number; lastGestureAt: string | null; status: string };

export function DetectorSensitivity({
  camera,
  onNotice,
}: {
  camera: OwnerCamera;
  onNotice: (tone: 'success' | 'error', message: string) => void;
}) {
  const [preset, setPreset] = useState<Preset | 'custom' | null>(null);
  const [saving, setSaving] = useState(false);
  const [live, setLive] = useState<Live | null>(null);

  useEffect(() => {
    let active = true;
    getLocalDetectorConfig(camera.id)
      .then((config) => { if (active) setPreset(presetFor(config)); })
      .catch(() => { if (active) setPreset(null); });
    return () => { active = false; };
  }, [camera.id]);

  // Diagnóstico rápido mientras se prueba el gesto en la cancha.
  useEffect(() => {
    let active = true;
    const refresh = () => {
      fetch(localAgentStatusUrl(camera.id))
        .then((response) => (response.ok ? response.json() : Promise.reject(new Error('offline'))))
        .then((status) => {
          if (!active) return;
          const state = status?.state ?? {};
          setLive({
            people: state.gesture_people_count ?? 0,
            tracked: state.gesture_tracked_people ?? 0,
            raised: Boolean(state.gesture_arms_raised),
            fps: state.gesture_inference_fps ?? 0,
            lastGestureAt: state.last_gesture_at ?? null,
            status: state.gesture_detector_status ?? 'idle',
          });
        })
        .catch(() => { if (active) setLive(null); });
    };
    refresh();
    const interval = window.setInterval(refresh, 1000);
    return () => { active = false; window.clearInterval(interval); };
  }, [camera.id]);

  const apply = async (next: Preset) => {
    const previous = preset;
    setPreset(next);
    setSaving(true);
    try {
      await updateLocalDetectorConfig(camera.id, DETECTOR_PRESETS[next].values);
      onNotice('success', `Sensibilidad ${DETECTOR_PRESETS[next].label.toLowerCase()} aplicada en el equipo local.`);
    } catch (reason) {
      setPreset(previous);
      onNotice('error', reason instanceof Error ? reason.message : 'No pudimos aplicar la sensibilidad.');
    } finally {
      setSaving(false);
    }
  };

  const lastGesture = live?.lastGestureAt
    ? new Intl.DateTimeFormat('es-AR', { hour: '2-digit', minute: '2-digit', second: '2-digit' }).format(new Date(live.lastGestureAt))
    : 'ninguno todavía';

  return (
    <div className="detector-sensitivity">
      <SelectField
        label="Sensibilidad del gesto"
        value={preset ?? ''}
        disabled={saving || preset === null}
        onChange={(event) => void apply(event.target.value as Preset)}
        hint={preset && preset !== 'custom' ? DETECTOR_PRESETS[preset].hint : preset === 'custom' ? 'Valores personalizados en el equipo local.' : 'Disponible en la PC de la cancha.'}
      >
        {preset === 'custom' ? <option value="custom" disabled>Personalizada</option> : null}
        {preset === null ? <option value="" disabled>—</option> : null}
        {(Object.keys(DETECTOR_PRESETS) as Preset[]).map((key) => (
          <option key={key} value={key}>{DETECTOR_PRESETS[key].label}</option>
        ))}
      </SelectField>
      {live ? (
        <dl className="detector-live" aria-live="polite">
          <div><dt>Personas</dt><dd>{live.tracked}/{live.people}</dd></div>
          <div className={live.raised ? 'is-on' : ''}><dt>Brazos arriba</dt><dd>{live.raised ? 'Sí' : 'No'}</dd></div>
          <div className={live.fps > 0 && live.fps < 2.5 ? 'is-warn' : ''}><dt>Análisis</dt><dd>{live.fps.toFixed(1)} FPS</dd></div>
          <div><dt>Último gesto</dt><dd>{lastGesture}</dd></div>
        </dl>
      ) : null}
    </div>
  );
}
