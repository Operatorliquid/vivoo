// @vitest-environment jsdom

import { act } from 'react';
import { createRoot } from 'react-dom/client';
import { afterEach, describe, expect, it } from 'vitest';
import type { OwnerField } from '../../lib/api';
import { CameraDialog } from './CameraDialog';

Object.assign(globalThis, { IS_REACT_ACT_ENVIRONMENT: true });

const mounted: Array<() => void> = [];

afterEach(() => {
  mounted.splice(0).forEach((cleanup) => cleanup());
  document.body.innerHTML = '';
});

function hostInput(): HTMLInputElement {
  const label = Array.from(document.querySelectorAll<HTMLLabelElement>('.cv-field__label'))
    .find((item) => item.textContent?.includes('Host o IP'));
  if (!label) throw new Error('No se encontró el campo Host o IP');
  return document.getElementById(label.htmlFor) as HTMLInputElement;
}

function type(input: HTMLInputElement, value: string) {
  const setter = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')?.set;
  setter?.call(input, value);
  input.dispatchEvent(new Event('input', { bubbles: true }));
}

describe('CameraDialog', () => {
  it('keeps what the operator typed when the dashboard refreshes the field', () => {
    const container = document.createElement('div');
    document.body.appendChild(container);
    const root = createRoot(container);
    mounted.push(() => act(() => root.unmount()));

    // Cada refresco del panel entrega un objeto nuevo con los mismos datos.
    const field = () => ({ id: 'field-1', name: 'Cancha 1' }) as OwnerField;
    const render = () => (
      <CameraDialog
        open
        field={field()}
        camera={null}
        onClose={() => undefined}
        onCreate={async () => true}
        onUpdate={async () => true}
      />
    );

    act(() => root.render(render()));
    act(() => type(hostInput(), '192.168.1.108'));
    expect(hostInput().value).toBe('192.168.1.108');

    act(() => root.render(render()));
    expect(hostInput().value).toBe('192.168.1.108');
  });
});
