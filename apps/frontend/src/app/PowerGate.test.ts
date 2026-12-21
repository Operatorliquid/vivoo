import { describe, expect, it } from 'vitest';
import { courtNames, localCameraIdsOf, lowBatteryCourts, lowestBattery, unpluggedCourts } from './PowerGate';
import type { OwnerField } from '../lib/api';

function court(id: string, power: { on_battery: boolean; battery_percent: number | null } | null | undefined): OwnerField {
  return { id, name: `Cancha ${id}`, camera: { id: `camera-${id}`, power }, recording: { status: 'idle' } } as unknown as OwnerField;
}

describe('la computadora del club desenchufada', () => {
  const courts = [
    court('1', { on_battery: true, battery_percent: 28 }),
    court('2', { on_battery: false, battery_percent: 90 }),
    court('3', null),
    court('4', undefined),
    court('5', { on_battery: true, battery_percent: null }),
  ];

  it('solo cuentan las que dicen estar a batería; lo que no se sabe no bloquea', () => {
    expect(unpluggedCourts(courts).map((field) => field.id)).toEqual(['1', '5']);
    expect(unpluggedCourts([{ ...court('6', null), camera: null } as unknown as OwnerField])).toEqual([]);
  });

  it('en la app del club solo cuentan las cámaras de esa computadora', () => {
    expect(unpluggedCourts(courts, ['camera-5', 'camera-2']).map((field) => field.id)).toEqual(['5']);
    expect(unpluggedCourts(courts, ['camera-2'])).toEqual([]);
  });

  it('muestra la batería más baja y nombra las canchas', () => {
    expect(lowestBattery(unpluggedCourts(courts))).toBe(28);
    expect(lowestBattery([court('5', { on_battery: true, battery_percent: null })])).toBeNull();
    expect(courtNames(courts.slice(0, 1))).toBe('Cancha 1');
    expect(courtNames(courts.slice(0, 2))).toBe('Cancha 1 y Cancha 2');
    expect(courtNames(courts.slice(0, 3))).toBe('Cancha 1, Cancha 2 y Cancha 3');
  });

  it('lee las cámaras de esta computadora, sea una o varias', () => {
    expect(localCameraIdsOf({ agent: { camera_id: 'camera-a' } })).toEqual(['camera-a']);
    expect(localCameraIdsOf({ cameras: [{ agent: { camera_id: 'camera-a' } }, { agent: { camera_id: 'camera-b' } }, { agent: {} }] })).toEqual(['camera-a', 'camera-b']);
    expect(localCameraIdsOf(null)).toEqual([]);
    expect(localCameraIdsOf({ agent: { camera_id: '' } })).toEqual([]);
  });
});

describe('con batería: avisa; con menos de 30%: frena', () => {
  it('solo frena por debajo de 30% y si se sabe el nivel', () => {
    const levels = [court('a', { on_battery: true, battery_percent: 90 }), court('b', { on_battery: true, battery_percent: 30 }),
      court('c', { on_battery: true, battery_percent: 29 }), court('d', { on_battery: true, battery_percent: null })];
    expect(lowBatteryCourts(unpluggedCourts(levels)).map((field) => field.id)).toEqual(['c']);
  });
});
