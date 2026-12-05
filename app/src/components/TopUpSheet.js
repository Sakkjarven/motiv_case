import React, { useEffect, useRef, useState } from 'react';
import { getProfile, createPaymentLink, getPaymentStatus, paymentUrl } from '../stand';

const PRESETS = [100, 300, 500, 1000];
const money = (x) => Number(x).toLocaleString('ru-RU', { minimumFractionDigits: 0, maximumFractionDigits: 2 });

// Пополнение баланса: сумма → ссылка на оплату → оплачивает человек на странице оплаты → баланс обновляется.
// Приложение само запрашивает ссылку (POST /payment/link); агент может прислать такую же кнопку { kind: 'topup', amount }.
// Суммарный лимит пополнения на аккаунт задаёт стенд (payment_limit в профиле).
export default function TopUpSheet({ amount: initial, onDone, onClose }) {
  const [amount, setAmount] = useState(initial ? String(initial).replace('.', ',') : '');
  const [limit, setLimit] = useState(null);
  const [link, setLink] = useState(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState('');
  const pending = useRef(false);

  useEffect(() => {
    const request = new AbortController();
    getProfile(request.signal).then((p) => {
      if (!request.signal.aborted) setLimit(p.payment_limit);
    }).catch(() => {});
    return () => request.abort();
  }, []);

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
      if (typeof result?.payment_id !== 'string' || !paymentUrl(result.url)) {
        throw new Error('Стенд не вернул действительную ссылку на оплату.');
      }
      setLink(result);
    } catch (e) {
      if (e.name !== 'AbortError') setError(e.message);
    } finally {
      pending.current = false;
      setBusy(false);
    }
  };

  const verifyPayment = async () => {
    if (!link || pending.current) return;
    pending.current = true;
    setBusy(true);
    setError('');
    try {
      const state = await getPaymentStatus(link.payment_id);
      if (state.status !== 'paid') {
        setError(state.status === 'expired' ? 'Срок ссылки истёк. Создайте новую ссылку.' : 'Оплата пока не подтверждена стендом.');
        if (state.status === 'expired') setLink(null);
        return;
      }
      onDone({ ...link, status: 'paid' });
    } catch (e) {
      if (e.name !== 'AbortError') setError(e.message);
    } finally {
      pending.current = false;
      setBusy(false);
    }
  };

  return (
    <div className="sheet-backdrop" onClick={busy ? undefined : onClose}>
      <div className="sheet" onClick={(e) => e.stopPropagation()}>
        {!link ? (
          <>
            <div className="sheet-tt">Пополнить баланс</div>
            <div className="presets">
              {PRESETS.map((p) => (
                <button key={p} type="button" className="btn-ghost" onClick={() => setAmount(String(p))}>{p} ₽</button>
              ))}
            </div>
            <input className="code-input" style={{ letterSpacing: 0 }} value={amount} autoFocus inputMode="decimal"
              placeholder="Сумма, ₽" onChange={(e) => setAmount(e.target.value.replace(/[^\d.,]/g, ''))}
              onKeyDown={(e) => e.key === 'Enter' && valid && !busy && create()} />
            {limit && (
              <div className="sheet-note">
                Лимит пополнения на аккаунт — {money(limit.limit_rub)} ₽, осталось {money(limit.left_rub)} ₽.
              </div>
            )}
            {(error || exceedsLimit) && <div className="form-err" role="alert">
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
            <div className="sheet-tt">Оплата {money(link.amount_rub)} ₽</div>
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
            {error && <div className="form-err">{error}</div>}
          </>
        )}
      </div>
    </div>
  );
}
