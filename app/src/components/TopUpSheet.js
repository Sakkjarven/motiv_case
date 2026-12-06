import React, { useEffect, useRef, useState } from 'react';
import { getProfile, createPaymentLink, getPaymentStatus, paymentUrl } from '../stand';
import useDialogFocus from '../useDialogFocus';

const PRESETS = [100, 300, 500, 1000];
const money = (x) => Number(x).toLocaleString('ru-RU', { minimumFractionDigits: 0, maximumFractionDigits: 2 });

// Пополнение баланса: сумма → ссылка на оплату → оплачивает человек на странице оплаты → баланс обновляется.
// Приложение само запрашивает ссылку (POST /payment/link); агент может прислать такую же кнопку { kind: 'topup', amount }.
// Суммарный лимит пополнения на аккаунт задаёт стенд (payment_limit в профиле).
export default function TopUpSheet({ amount: initial, onDone, onClose, onSessionExpired }) {
  const [amount, setAmount] = useState(initial ? String(initial).replace('.', ',') : '');
  const [limit, setLimit] = useState(null);
  const [link, setLink] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = useRef(false);
  const alive = useRef(true);
  const dialogRef = useDialogFocus(onClose);
  useEffect(() => () => { alive.current = false; }, []);

  useEffect(() => {
    const request = new AbortController();
    getProfile(request.signal).then((p) => {
      if (!request.signal.aborted && alive.current) setLimit(p.payment_limit);
    }).catch((e) => { if (e.status === 401) onSessionExpired?.(); });
    return () => request.abort();
  }, [onSessionExpired]);

  const value = Number(String(amount).replace(',', '.'));
  const exceedsLimit = Number.isFinite(limit?.left_rub) && value > limit.left_rub;
  const valid = Number.isFinite(value) && value >= 1 && !exceedsLimit
    && Math.abs(value * 100 - Math.round(value * 100)) < 1e-6;
  const payHref = link && paymentUrl(link.url);

  const create = async () => {
    if (!valid || pending.current) return;
    pending.current = true;
    setError('');
    setBusy(true);
    try {
      const result = await createPaymentLink(Math.round(value * 100) / 100);
      if (!alive.current) return;
      if (typeof result?.payment_id !== 'string' || !paymentUrl(result.url)) {
        throw new Error('Не удалось получить ссылку на оплату.');
      }
      setLink(result);
    } catch (e) {
      if (!alive.current) return;
      if (e.status === 401) onSessionExpired?.();
      else if (e.code === 10301 && e.body) {
        setLimit({ limit_rub: e.body.limit_rub, left_rub: e.body.left_rub, topped_up_rub: e.body.topped_up_rub });
        setError(e.message);
      } else if (e.name !== 'AbortError') setError(e.message);
    } finally {
      pending.current = false;
      if (alive.current) setBusy(false);
    }
  };

  const verifyPayment = async () => {
    if (!link || pending.current) return;
    pending.current = true;
    setBusy(true);
    setError('');
    try {
      const state = await getPaymentStatus(link.payment_id);
      if (!alive.current) return;
      if (state.status !== 'paid') {
        setError(state.status === 'expired' ? 'Срок ссылки истёк. Создайте новую ссылку.' : 'Оплата пока не подтверждена.');
        if (state.status === 'expired') setLink(null);
        return;
      }
      onDone({ ...link, status: 'paid' });
    } catch (e) {
      if (!alive.current) return;
      if (e.status === 401) onSessionExpired?.();
      else if (e.name !== 'AbortError') setError(e.message);
    } finally {
      pending.current = false;
      if (alive.current) setBusy(false);
    }
  };

  return (
    <div className="sheet-backdrop" onClick={busy ? undefined : onClose}>
      <div className="sheet" role="dialog" aria-modal="true" aria-labelledby="topup-sheet-title"
        ref={dialogRef} tabIndex={-1} onClick={(e) => e.stopPropagation()}>
        {!link ? (
          <>
            <div className="sheet-tt" id="topup-sheet-title">Пополнить баланс</div>
            <div className="presets">
              {PRESETS.map((p) => (
                <button key={p} type="button" className="btn-ghost" onClick={() => setAmount(String(p))}>{p} ₽</button>
              ))}
            </div>
            <input className="code-input" style={{ letterSpacing: 0 }} value={amount} autoFocus inputMode="decimal"
              placeholder="Сумма, ₽" aria-label="Сумма пополнения, рублей"
              aria-invalid={Boolean(error || exceedsLimit)}
              aria-describedby={error || exceedsLimit ? 'topup-error' : undefined}
              onChange={(e) => setAmount(e.target.value.replace(/[^\d.,]/g, ''))}
              onKeyDown={(e) => e.key === 'Enter' && valid && !busy && create()} />
            {limit && (
              <div className="sheet-note">
                Лимит пополнения на аккаунт — {money(limit.limit_rub)} ₽, осталось {money(limit.left_rub)} ₽.
              </div>
            )}
            {(error || exceedsLimit) && <div className="form-err" id="topup-error" role="alert">
              {error || 'Сумма превышает оставшийся лимит пополнения.'}
            </div>}
            <div className="sheet-btns">
              <button className="btn-fill" disabled={!valid || busy} onClick={create}>
                {busy ? 'Готовим ссылку…' : 'Продолжить'}
              </button>
              <button className="btn-ghost" disabled={busy} onClick={onClose}>Отмена</button>
            </div>
          </>
        ) : (
          <>
            <div className="sheet-tt" id="topup-sheet-title">Оплата {money(link.amount_rub)} ₽</div>
            <div className="sheet-note">
              Откройте страницу оплаты и нажмите «Оплатить». Это делает человек, не агент. Потом вернитесь сюда.
            </div>
            {payHref && <a className="btn-fill btn-block" style={{ textAlign: 'center', textDecoration: 'none' }}
              href={payHref} target="_blank" rel="noopener noreferrer">Перейти к оплате</a>}
            <div className="sheet-btns">
              <button className="btn-ghost" style={{ flex: 1 }} disabled={busy} onClick={verifyPayment}>
                {busy ? 'Проверяем оплату…' : 'Проверить оплату'}
              </button>
              <button className="btn-ghost" disabled={busy} onClick={onClose}>Закрыть</button>
            </div>
            {error && <div className="form-err" id="topup-error" role="alert">{error}</div>}
          </>
        )}
      </div>
    </div>
  );
}
