import { useEffect, useState } from 'react';
import type { FormEvent } from 'react';
import { Banner, Button, Dialog, TextField } from '@courtvision/design-system';
import { deleteAdminCustomer, setAdminCustomerActive } from '../../lib/api';
import type { AdminCustomer } from '../../lib/api';

type Pending = 'status' | 'delete' | null;

/**
 * Acciones de acceso del cliente. Desactivar es reversible y conserva todos los
 * datos; eliminar es definitivo y exige escribir el email del cliente.
 */
export function CustomerAccessActions({
  customer,
  token,
  onChanged,
  onDeleted,
}: {
  customer: AdminCustomer;
  token: string;
  onChanged: () => void;
  onDeleted: () => void;
}) {
  const [pending, setPending] = useState<Pending>(null);
  const [confirmEmail, setConfirmEmail] = useState('');
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState('');

  useEffect(() => {
    setConfirmEmail('');
    setError('');
  }, [pending]);

  const close = () => { if (!saving) setPending(null); };
  const club = customer.club?.name || 'este cliente';
  const emailMatches = confirmEmail.trim().toLocaleLowerCase('es') === customer.email.toLocaleLowerCase('es');

  async function toggleActive() {
    setSaving(true);
    setError('');
    try {
      await setAdminCustomerActive(token, customer.id, !customer.active);
      setPending(null);
      onChanged();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'No pudimos actualizar el acceso.');
    } finally {
      setSaving(false);
    }
  }

  async function remove(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!emailMatches) return;
    setSaving(true);
    setError('');
    try {
      await deleteAdminCustomer(token, customer.id, confirmEmail.trim());
      setPending(null);
      onDeleted();
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'No pudimos eliminar el cliente.');
    } finally {
      setSaving(false);
    }
  }

  return (
    <section className="admin-block admin-access-actions">
      <header>
        <div><span className="t-label">Acceso</span><h2 className="t-heading">Administrar cliente</h2></div>
      </header>
      <ul className="admin-access-actions__list">
        <li>
          <div>
            <b>{customer.active ? 'Desactivar cliente' : 'Reactivar cliente'}</b>
            <small>
              {customer.active
                ? 'Bloquea el panel, las cámaras y los QR del club. No borra ningún dato y podés reactivarlo cuando quieras.'
                : 'El club vuelve a tener acceso al panel, sus cámaras se reconectan y los QR funcionan otra vez.'}
            </small>
          </div>
          <Button
            variant={customer.active ? 'secondary' : 'primary'}
            size="sm"
            iconBefore={customer.active ? 'stop' : 'check'}
            onClick={() => setPending('status')}
          >
            {customer.active ? 'Desactivar' : 'Reactivar'}
          </Button>
        </li>
        <li>
          <div>
            <b>Eliminar definitivamente</b>
            <small>Borra la cuenta, el club, las canchas, las cámaras, los videos y la sesión de WhatsApp. No se puede deshacer.</small>
          </div>
          <Button variant="danger" size="sm" iconBefore="trash" onClick={() => setPending('delete')}>Eliminar</Button>
        </li>
      </ul>

      <Dialog
        open={pending === 'status'}
        title={customer.active ? `¿Desactivar ${club}?` : `¿Reactivar ${club}?`}
        size="sm"
        onClose={close}
        footer={(
          <>
            <Button variant="secondary" onClick={close} disabled={saving}>Cancelar</Button>
            <Button variant="primary" onClick={() => void toggleActive()} loading={saving}>
              {customer.active ? 'Desactivar' : 'Reactivar'}
            </Button>
          </>
        )}
      >
        <p className="admin-access-actions__copy">
          {customer.active
            ? 'Se cierran las sesiones abiertas, la PC del club deja de sincronizar y los jugadores no pueden iniciar partidos desde el QR. Los datos quedan guardados.'
            : `${customer.email} podrá volver a iniciar sesión y la app del club retomará la captura.`}
        </p>
        {error ? <Banner tone="error" title="No pudimos completar la acción">{error}</Banner> : null}
      </Dialog>

      <Dialog
        open={pending === 'delete'}
        title={`Eliminar ${club}`}
        size="sm"
        tone="danger"
        onClose={close}
        footer={(
          <>
            <Button variant="secondary" onClick={close} disabled={saving}>Cancelar</Button>
            <Button variant="danger" type="submit" form="admin-delete-customer" loading={saving} disabled={!emailMatches}>
              Eliminar definitivamente
            </Button>
          </>
        )}
      >
        <form id="admin-delete-customer" className="admin-access-actions__form" onSubmit={(event) => void remove(event)} noValidate>
          <Banner tone="warning" title="Esta acción no se puede deshacer">
            Se borran la cuenta, la configuración, los partidos y highlights guardados, y se cierra el WhatsApp vinculado.
          </Banner>
          <TextField
            label={`Escribí ${customer.email} para confirmar`}
            type="email"
            value={confirmEmail}
            onChange={(event) => setConfirmEmail(event.target.value)}
            autoComplete="off"
            required
          />
          {error ? <Banner tone="error" title="No pudimos eliminar el cliente">{error}</Banner> : null}
        </form>
      </Dialog>
    </section>
  );
}
