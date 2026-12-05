import React, { useRef, useState } from 'react';
import { logout, resetSubscriber, phoneUrl } from '../stand';

// Меню абонента: телефон с SMS, сброс данных на стенде, смена абонента.
export default function AccountMenu({ preview, onClose, onChanged, onLogout }) {
  const pending = useRef(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const reset = async () => {
    try { await resetSubscriber(); } catch (e) { /* покажем старые данные */ }
    onChanged();
    onClose();
  };
  const changeSubscriber = async () => {
    if (pending.current) return;
    pending.current = true;
    setBusy(true);
    setError('');
    try {
      if (!preview) await logout();
      onLogout();
    } catch (e) {
      setError(e.message);
    } finally {
      pending.current = false;
      setBusy(false);
    }
  };
  return (
    <div className="sheet-backdrop" onClick={busy ? undefined : onClose}>
      <div className="sheet" onClick={(e) => e.stopPropagation()}>
        <div className="sheet-tt">Абонент</div>
        {!preview && <a className="sheet-row" href={phoneUrl()} target="_blank" rel="noopener noreferrer" onClick={onClose}>
          📱 Телефон абонента (входящие SMS)
        </a>}
        {!preview && <button className="sheet-row" disabled={busy} onClick={reset}>↺ Вернуть данные абонента в исходное состояние</button>}
        <button className="sheet-row" disabled={busy} onClick={changeSubscriber}>⇄ Сменить абонента</button>
        {error && <p className="form-err" role="alert">{error}</p>}
        <button className="sheet-row muted" disabled={busy} onClick={onClose}>Закрыть</button>
      </div>
    </div>
  );
}
