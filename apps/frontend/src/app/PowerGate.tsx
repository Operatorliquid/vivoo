import { useEffect, useRef, useState } from 'react';
import { createPortal } from 'react-dom';
import { Banner, Icon } from '@courtvision/design-system';
import { getDesktopRuntime, localAgentStatusUrl } from '../lib/api';
import type { OwnerField } from '../lib/api';

/** Courts whose computer says it is running on its battery right now. */
export function unpluggedCourts(fields: OwnerField[], localCameraIds: string[] | null = null): OwnerField[] {
  return fields.filter((field) => {
    if (!field.camera?.power?.on_battery) return false;
    return localCameraIds === null || localCameraIds.includes(field.camera.id);
  });
}

/** Under this the club cannot start matches until it plugs the computer in (the platform says the same). */
export const BATTERY_BLOCK_PERCENT = 30;

/** On battery and under BATTERY_BLOCK_PERCENT. A level the computer did not say never blocks. */
export function lowBatteryCourts(fields: OwnerField[]): OwnerField[] {
  return fields.filter((field) => {
    const percent = field.camera?.power?.battery_percent;
    return typeof percent === 'number' && percent < BATTERY_BLOCK_PERCENT;
  });
}

/** "Cancha 1", "Cancha 1 y Cancha 2", "Cancha 1, Cancha 2 y Cancha 3". */
export function courtNames(fields: OwnerField[]): string {
  const names = fields.map((field) => field.name);
  if (names.length <= 1) return names[0] ?? '';
  return `${names.slice(0, -1).join(', ')} y ${names[names.length - 1]}`;
}

/** The lowest battery among them: it is the one that runs out first. */
export function lowestBattery(fields: OwnerField[]): number | null {
  const levels = fields
    .map((field) => field.camera?.power?.battery_percent)
    .filter((value): value is number => typeof value === 'number');
  return levels.length > 0 ? Math.min(...levels) : null;
}

/** Camera ids from the local agent's status: one camera answers alone, several come as a list. */
export function localCameraIdsOf(status: unknown): string[] {
  const one = (item: unknown) => (item as { agent?: { camera_id?: unknown } } | null)?.agent?.camera_id;
  const list = (status as { cameras?: unknown } | null)?.cameras;
  const ids = Array.isArray(list) ? list.map(one) : [one(status)];
  return ids.filter((id): id is string => typeof id === 'string' && id.length > 0);
}

/**
 * The club computer must be plugged in.
 *
 * On its battery a notebook slows itself down until the gesture AI is useless
 * (3 FPS once Windows turns its battery saver on at 20%) and then switches off
 * in the middle of the match. The platform already refuses to start a match
 * there; this says why, where it can be fixed:
 *
 * - in the club app, on the computer itself, the whole screen is taken until
 *   somebody plugs it in — there is nothing useful to do before that;
 * - anywhere else (the owner's phone) it is a notice: nobody can plug a
 *   computer in from a phone, but they can call the club.
 */
export function PowerGate({ fields }: { fields: OwnerField[] }) {
  const [desktop, setDesktop] = useState(false);
  // null: this computer's cameras are not known (yet), so any court counts.
  const [localCameraIds, setLocalCameraIds] = useState<string[] | null>(null);
  const panel = useRef<HTMLDivElement>(null);

  useEffect(() => {
    let disposed = false;
    void getDesktopRuntime().then((runtime) => {
      if (disposed || !runtime) return;
      setDesktop(true);
      fetch(localAgentStatusUrl(), { cache: 'no-store' })
        .then((response) => (response.ok ? response.json() : null))
        .then((status) => {
          const ids = localCameraIdsOf(status);
          if (!disposed && ids.length > 0) setLocalCameraIds(ids);
        })
        .catch(() => undefined);
    });
    return () => { disposed = true; };
  }, []);

  const unplugged = unpluggedCourts(fields, desktop ? localCameraIds : null);
  const low = lowBatteryCourts(unplugged);
  // With charge left the club keeps working and is told to plug it in; under 30%
  // the club app is taken until somebody does (Garza, 21 Dec 2026).
  const blocking = desktop && low.length > 0;

  useEffect(() => {
    if (!blocking) return undefined;
    // The console behind is out of reach for the mouse, the keyboard and a
    // screen reader alike: the notice lives outside it, on the body.
    const app = document.getElementById('root');
    const previous = document.body.style.overflow;
    document.body.style.overflow = 'hidden';
    app?.setAttribute('inert', '');
    panel.current?.focus();
    return () => {
      document.body.style.overflow = previous;
      app?.removeAttribute('inert');
    };
  }, [blocking]);

  if (unplugged.length === 0) return null;

  const battery = lowestBattery(unplugged);
  const playing = unplugged.filter((field) => field.recording.status === 'recording' || field.recording.status === 'starting');

  if (!blocking) {
    const stopped = low.length > 0;
    return (
      <div className="power-notice">
        <Banner tone={stopped ? 'error' : 'warning'} title={`Enchufá la computadora de ${courtNames(unplugged)}`}>
          Está funcionando con la batería{battery !== null ? ` y le queda ${battery}%` : ''}.{' '}
          {stopped
            ? `No se pueden empezar partidos hasta que la enchufen${playing.length > 0 ? ', y el partido que se está grabando se pierde si se apaga.' : '.'}`
            : `Con menos de ${BATTERY_BLOCK_PERCENT}% no se van a poder empezar partidos.`}
        </Banner>
      </div>
    );
  }

  return createPortal(
    <div className="power-gate" role="alertdialog" aria-modal="true" aria-labelledby="power-gate-title" aria-describedby="power-gate-detail">
      <div className="power-gate__panel" ref={panel} tabIndex={-1}>
        <span className="power-gate__mark" aria-hidden="true"><Icon name="unplug" size={44} /></span>
        <h1 id="power-gate-title">Enchufá la computadora</h1>
        <p id="power-gate-detail" className="power-gate__lead">
          Le queda {battery}% de batería. Con menos de {BATTERY_BLOCK_PERCENT}% vivoo no funciona hasta que la enchufen.
        </p>
        <ul className="power-gate__facts">
          <li><Icon name="close" size={16} /> No se pueden empezar partidos.</li>
          <li><Icon name="close" size={16} /> Con batería baja, los gestos dejan de detectarse.</li>
          {playing.length > 0 ? (
            <li className="is-urgent"><Icon name="warning" size={16} /> Se está grabando un partido en {courtNames(playing)}: si la computadora se apaga, se pierde.</li>
          ) : null}
        </ul>
        <p className="power-gate__foot">
          <i aria-hidden="true" /> Cuando la enchufes, este aviso se cierra solo en un minuto.
        </p>
      </div>
    </div>,
    document.body,
  );
}
