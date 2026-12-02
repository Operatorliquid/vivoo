import { useEffect, useState } from 'react';
import { Banner, Button, Dialog, Icon, TextField } from '@courtvision/design-system';
import {
  connectAdminWhatsApp,
  disconnectAdminWhatsApp,
  getAdminWhatsApp,
  setAdminCustomerWhatsAppPaused,
  setAdminWhatsAppKey,
} from '../../lib/api';
import type { AdminWhatsApp } from '../../lib/api';

const dateTime = new Intl.DateTimeFormat('es-AR', { dateStyle: 'medium', timeStyle: 'short' });

/** vivoo's single WhatsApp number for every club, plus the clubs' pause key. */
export function AdminWhatsAppPage({ token }: { token: string }) {
  const [data, setData] = useState<AdminWhatsApp | null>(null);
  const [qr, setQr] = useState<{ image: string | null; code: string | null }>({ image: null, code: null });
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const [notice, setNotice] = useState('');
  const [keyValue, setKeyValue] = useState('');
  const [keyConfirm, setKeyConfirm] = useState('');
  const [keyError, setKeyError] = useState('');
  const [confirmLogout, setConfirmLogout] = useState(false);

  const load = async () => {
    try {
      const next = await getAdminWhatsApp(token);
      setData(next);
      if (next.status === 'connected') setQr({ image: null, code: null });
      setError('');
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'No pudimos consultar WhatsApp.');
    }
  };

  useEffect(() => { void load(); }, [token]);
  useEffect(() => {
    if (data?.status !== 'connecting' && !qr.image) return undefined;
    const interval = window.setInterval(() => void load(), 3000);
    return () => window.clearInterval(interval);
  }, [data?.status, qr.image, token]);

  const run = async (action: () => Promise<void>) => {
    setBusy(true);
    setError('');
    setNotice('');
    try { await action(); } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'No pudimos completar la operación.');
    } finally { setBusy(false); }
  };

  const connect = () => run(async () => {
    const next = await connectAdminWhatsApp(token);
    setData(next);
    setQr({ image: next.qr_base64, code: next.pairing_code });
  });

  const logout = () => run(async () => {
    setData(await disconnectAdminWhatsApp(token));
    setConfirmLogout(false);
    setNotice('El número de vivoo se desconectó. Ningún club envía WhatsApp hasta que lo vuelvas a conectar.');
  });

  const saveKey = () => run(async () => {
    setKeyError('');
    if (keyValue.trim().length < 6) { setKeyError('Usá al menos 6 caracteres.'); return; }
    if (keyValue !== keyConfirm) { setKeyError('Las claves no coinciden.'); return; }
    await setAdminWhatsAppKey(token, keyValue.trim());
    setKeyValue('');
    setKeyConfirm('');
    setNotice('Clave guardada. La anterior dejó de funcionar.');
    await load();
  });

  const resume = (customerId: string) => run(async () => {
    await setAdminCustomerWhatsAppPaused(token, customerId, false);
    await load();
  });

  const status = data?.status ?? 'loading';
  const label = status === 'connected' ? 'Conectado' : status === 'connecting' ? 'Esperando escaneo'
    : status === 'unavailable' ? 'No disponible' : status === 'loading' ? 'Consultando…' : 'Sin conectar';

  return (
    <div className="page page-enter admin-page">
      {error ? <Banner tone="error" title="WhatsApp">{error}</Banner> : null}
      {notice ? <Banner tone="success" title="Listo">{notice}</Banner> : null}

      <section className="card whatsapp-connect" aria-labelledby="adm-wsp">
        <header className="card__head">
          <div>
            <h2 className="t-heading" id="adm-wsp">Número de vivoo</h2>
            <p>Un solo WhatsApp envía los highlights de todos los clubes</p>
          </div>
          <span className={`whatsapp-connect__status whatsapp-connect__status--${status}`}><i aria-hidden="true" />{label}</span>
        </header>
        <div className="whatsapp-connect__body card__pad">
          <div className="whatsapp-connect__intro">
            <span className="whatsapp-connect__mark" aria-hidden="true"><Icon name="whatsapp" size={24} /></span>
            <div>
              <b>{status === 'connected' ? data?.profile_name || 'WhatsApp de vivoo' : 'Conectá el WhatsApp de vivoo'}</b>
              <p>
                {status === 'connected'
                  ? `${data?.phone ?? ''} · Los clubes ven este número y no pueden cambiarlo.`
                  : 'Escaneá el código desde el teléfono de vivoo. Hasta entonces, cada club usa su propio WhatsApp si lo tenía conectado.'}
              </p>
            </div>
          </div>

          {qr.image && status !== 'connected' ? (
            <div className="whatsapp-connect__pairing">
              <div className="whatsapp-connect__qr"><img src={qr.image} alt="Código QR para vincular el WhatsApp de vivoo" /></div>
              <div className="whatsapp-connect__steps">
                <span>01</span><p>Abrí WhatsApp en el teléfono de vivoo.</p>
                <span>02</span><p>Entrá en Dispositivos vinculados.</p>
                <span>03</span><p>Escaneá este código.</p>
                {qr.code ? <small>Código alternativo: <b>{qr.code}</b></small> : null}
              </div>
            </div>
          ) : null}

          <div className="config-actions">
            {status === 'connected'
              ? <Button variant="danger" size="sm" loading={busy} onClick={() => setConfirmLogout(true)}>Desconectar número</Button>
              : <Button variant="primary" size="sm" iconBefore="qr" loading={busy} disabled={status === 'unavailable'} onClick={() => void connect()}>{qr.image ? 'Generar otro QR' : 'Conectar WhatsApp'}</Button>}
            <Button variant="secondary" size="sm" iconBefore="refresh" onClick={() => void load()}>Comprobar</Button>
          </div>
        </div>
      </section>

      <section className="card" aria-labelledby="adm-wsp-key">
        <header className="card__head">
          <div>
            <h2 className="t-heading" id="adm-wsp-key">Clave para pausar WhatsApp</h2>
            <p>
              {data?.key_configured
                ? `Una sola clave para todos los clubes · actualizada ${data.key_updated_at ? dateTime.format(new Date(data.key_updated_at)) : ''}`
                : 'Todavía no hay clave: ningún club puede pausar sus envíos.'}
            </p>
          </div>
        </header>
        <form className="card__pad dialog-form" onSubmit={(event) => { event.preventDefault(); void saveKey(); }}>
          <TextField label={data?.key_configured ? 'Nueva clave' : 'Clave'} type="password" autoComplete="new-password" value={keyValue} onChange={(event) => setKeyValue(event.target.value)} hint="Mínimo 6 caracteres. Se la das al club solo cuando necesite pausar los envíos." />
          <TextField label="Repetir clave" type="password" autoComplete="new-password" value={keyConfirm} onChange={(event) => setKeyConfirm(event.target.value)} error={keyError || undefined} />
          <div className="config-actions"><Button type="submit" variant="primary" size="sm" loading={busy} disabled={!keyValue || !keyConfirm}>{data?.key_configured ? 'Cambiar clave' : 'Guardar clave'}</Button></div>
        </form>
      </section>

      <section className="admin-block">
        <header><div><span className="t-label">Clubes</span><h2 className="t-heading">Envíos pausados</h2></div><b>{data?.paused_clubs.length ?? 0}</b></header>
        {data?.paused_clubs.length ? (
          <ul className="row-list admin-paused-clubs">
            {data.paused_clubs.map((club) => (
              <li key={club.customer_id}>
                <span><b>{club.club_name}</b><small>Sus jugadores no reciben highlights por WhatsApp</small></span>
                <Button variant="secondary" size="sm" iconBefore="play" loading={busy} onClick={() => void resume(club.customer_id)}>Reanudar</Button>
              </li>
            ))}
          </ul>
        ) : <p className="admin-paused-clubs__empty">Todos los clubes envían sus highlights por WhatsApp.</p>}
      </section>

      <Dialog
        open={confirmLogout}
        onClose={() => setConfirmLogout(false)}
        size="sm"
        tone="danger"
        title="Desconectar el número de vivoo"
        footer={<><Button variant="ghost" onClick={() => setConfirmLogout(false)}>Cancelar</Button><Button variant="danger" loading={busy} onClick={() => void logout()}>Desconectar</Button></>}
      >
        <p className="dialog-copy">Todos los clubes dejan de enviar highlights por WhatsApp hasta que vuelvas a escanear el código. Los envíos pendientes se reintentan cuando se reconecte.</p>
      </Dialog>
    </div>
  );
}
