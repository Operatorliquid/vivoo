import { describe, expect, it } from 'vitest';
import { courtStateLabel, courtStateReason } from './court';
import type { OwnerField } from './api';

const field = (changes: Partial<OwnerField>) => ({
  status: 'active', camera_status: 'offline', camera: { id: 'c1' }, recording: null, ...changes,
} as unknown as OwnerField);

describe('court state words', () => {
  it('says the computer does not answer when the club PC went quiet', () => {
    const silent = field({ camera_offline_reason: 'computer' });
    expect(courtStateLabel(silent)).toBe('La computadora del club no responde');
    expect(courtStateReason(silent)).toContain('apagada, reiniciándose o sin internet');
  });

  it('keeps "Cámara sin señal" for a camera that really does not answer', () => {
    const camera = field({ camera_offline_reason: 'camera' });
    expect(courtStateLabel(camera)).toBe('Cámara sin señal');
    expect(courtStateReason(camera)).toBe('La computadora del club funciona, pero la cámara no responde.');
    expect(courtStateLabel(field({ camera_offline_reason: null }))).toBe('Cámara sin señal');
  });

  it('says the camera is being prepared right after the club app opens', () => {
    expect(courtStateLabel(field({ camera_offline_reason: 'starting' }))).toBe('Preparando la cámara');
  });

  it('does not change the other states', () => {
    expect(courtStateLabel(field({ camera: null }))).toBe('Sin cámara');
    expect(courtStateLabel(field({ camera_status: 'live' }))).toBe('Cámara lista');
  });
});
