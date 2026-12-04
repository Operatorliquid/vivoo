import { describe, expect, it } from 'vitest';
import { healthSummary } from './AdminConsole';

describe('healthSummary', () => {
  it('tells an older app apart', () => {
    expect(healthSummary('0.9.16', null)).toBe('vivoo 0.9.16 · la computadora todavía no informa su estado');
  });

  it('puts the computer, its load and the camera link in one line', () => {
    expect(healthSummary('0.9.17', {
      cpu_model: 'Intel(R) Core(TM) i5-8250U CPU @ 1.60GHz', cpu_cores: 8, cpu_percent: 61.4, cpu_peak_percent: 97.2,
      memory_percent: 54, camera_connect_ms: 3.2, camera_connect_failures: 0,
      recording_feed: { fps: 24.8, burst_share: 0.57, longest_gap_ms: 448 }, stall_count: 0,
    })).toBe('vivoo 0.9.17 · Intel Core i5-8250U CPU @ 1.60GHz (8 hilos) · procesador 61%, pico 97% · memoria 54% · cámara a 3 ms · señal a los saltos (cortes de 448 ms) · sin suspensiones');
  });

  it('names suspensions and a silent camera', () => {
    const line = healthSummary('0.9.17', {
      camera_connect_failures: 4, recording_feed: { fps: 25, burst_share: 0.02, longest_gap_ms: 80 }, stall_count: 1,
    });
    expect(line).toContain('cámara sin responder 4 veces');
    expect(line).toContain('señal pareja');
    expect(line).toContain('suspendida 1 vez');
  });
});
