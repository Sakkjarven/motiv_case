import React, { useEffect, useRef, useState } from 'react';
import { getProfile, checkService, confirmService, phoneUrl } from '../stand';
import useDialogFocus from '../useDialogFocus';

// Подтверждение действия с услугой: цена и условия → нажатие абонента → SMS-код → готово.
// Это единственное место, где приложение меняет услуги на стенде. Агент сюда не ходит:
// он только присылает кнопку { kind: 'service', service_id, action }.
export default function ServiceSheet({ button, onDone, onClose, onSessionExpired }) {
  const [step, setStep] = useState('loading'); // loading | confirm | sending | code | confirming
  const [item, setItem] = useState(null);
  const [action, setAction] = useState(button.action);
  const [query, setQuery] = useState(null);
  const [code, setCode] = useState('');
  const [error, setError] = useState('');
  const pending = useRef(false);
  const dialogRef = useDialogFocus(onClose);

  useEffect(() => {
    const request = new AbortController();
    getProfile(request.signal)
      .then((p) => {
        if (request.signal.aborted) return;
        const it = (p.available_services || []).find((s) => Number(s.id) === Number(button.service_id));
        const operation = button.action === 'auto' ? (it?.is_active ? 'deactivate' : 'activate') : button.action;
        const allowed = operation === 'deactivate' ? it?.can_deactivate : operation === 'activate' && it?.can_activate;
        if (!allowed) {
          setError('Эта услуга не подключается и не отключается самостоятельно.');
        } else {
          setItem(it);
          setAction(operation);
        }
        setStep('confirm');
      })
      .catch((e) => {
        if (request.signal.aborted || e.name === 'AbortError') return;
        if (e.status === 401) { onSessionExpired?.(); return; }
        setError(e.message);
        setStep('confirm');
      });
    return () => request.abort();
  }, [button]);

  const verb = action === 'deactivate' ? 'Отключить' : 'Подключить';
  const busy = step === 'sending' || step === 'confirming';

  const send = async () => {
    if (!item || pending.current || step !== 'confirm') return;
    pending.current = true;
    setError('');
    setStep('sending');
    try {
      const r = await checkService(item.id, action);
      if (typeof r?.query_id !== 'string' || !r.query_id) throw new Error('Не удалось подготовить подтверждение.');
      setQuery(r);
      setCode('');
      setStep('code');
    } catch (e) {
      if (e.name !== 'AbortError') {
        if (e.status === 401) onSessionExpired?.();
        else if (e.code === 10203) {
          // Уже подключена/отключена: показываем фактический статус из профиля
          // и предлагаем обратное действие, если оно доступно.
          try {
            const profile = await getProfile();
            const actual = (profile.available_services || [])
              .find((s) => Number(s.id) === Number(item.id));
            if (actual) {
              setItem(actual);
              const nowActive = actual.is_active === true;
              const canSwitch = nowActive ? actual.can_deactivate : actual.can_activate;
              if (canSwitch) setAction(nowActive ? 'deactivate' : 'activate');
              setError(`${e.message} Сейчас услуга ${nowActive ? 'подключена' : 'отключена'}.`);
            } else {
              setError(e.message);
            }
          } catch {
            setError(e.message);
          }
        } else if (e.code === 10201) {
          setError('Услуга снимается только проверкой. Пройдите проверку по ссылке из SMS от МОТИВ.');
        } else {
          const extra = e.body && e.body.required_rub ? ` Нужно ${e.body.required_rub} ₽, на балансе ${e.body.balance_rub} ₽.` : '';
          setError(e.message + extra);
        }
      }
      setStep('confirm');
    } finally {
      pending.current = false;
    }
  };

  const confirm = async () => {
    if (!query || !/^\d{6}$/.test(code) || pending.current || step !== 'code') return;
    pending.current = true;
    setError('');
    setStep('confirming');
    try {
      const r = await confirmService(query.query_id, code.trim());
      if (r?.ok !== true) throw new Error('Не удалось подтвердить изменение услуги.');
      setCode('');
      onDone({ ...r, service: item, action });
    } catch (e) {
      if (e.name !== 'AbortError') {
        if (e.status === 401) onSessionExpired?.();
        else setError(e.message);
      }
      // Код истёк, попытки кончились, запрос не найден — нужен новый код.
      setStep([10210, 10211, 10212].includes(e.code) ? 'confirm' : 'code');
    } finally {
      pending.current = false;
    }
  };

  const price = item && (item.price_rub ? `${item.price_rub} ₽, ${item.period}` : 'бесплатно');

  return (
    <div className="sheet-backdrop" onClick={busy ? undefined : onClose}>
      <div className="sheet" role="dialog" aria-modal="true" aria-labelledby="service-sheet-title"
        ref={dialogRef} tabIndex={-1} onClick={(e) => e.stopPropagation()}>
        {step === 'loading' && <div className="typing"><span /><span /><span /></div>}

        {(step === 'confirm' || step === 'sending') && (
          <>
            <div className="sheet-tt" id="service-sheet-title">{item ? `${verb} «${item.name}»?` : 'Действие с услугой'}</div>
            {item && (
              <>
                <div className="sheet-kv"><span>Стоимость</span><b>{action === 'deactivate' ? 'бесплатно' : price}</b></div>
                <div className="sheet-note">{item.conditions}</div>
                <div className="sheet-note">Мы отправим SMS с кодом подтверждения на ваш номер.</div>
              </>
            )}
            {error && <div className="form-err" id="service-error" role="alert">{error}</div>}
            <div className="sheet-btns">
              {item && (
                <button className="btn-fill" disabled={step === 'sending'} onClick={send}>
                  {step === 'sending' ? 'Отправляем код…' : verb}
                </button>
              )}
              <button className="btn-ghost" disabled={busy} onClick={onClose}>Отмена</button>
            </div>
          </>
        )}

        {(step === 'code' || step === 'confirming') && (
          <>
            <div className="sheet-tt" id="service-sheet-title">Введите код из SMS</div>
            <div className="sheet-note">
              Код отправлен на ваш номер. Откройте{' '}
              <a href={phoneUrl()} target="_blank" rel="noopener noreferrer">телефон абонента</a>.
            </div>
            <input className="code-input" value={code} autoFocus inputMode="numeric" maxLength={6}
              placeholder="••••••" autoComplete="one-time-code" aria-label="Код из SMS"
              aria-invalid={Boolean(error)} aria-describedby={error ? 'service-error' : undefined}
              disabled={busy} onChange={(e) => setCode(e.target.value.replace(/\D/g, ''))}
              onKeyDown={(e) => e.key === 'Enter' && confirm()} />
            {error && <div className="form-err" id="service-error" role="alert">{error}</div>}
            <div className="sheet-btns">
              <button className="btn-fill" disabled={code.length !== 6 || step === 'confirming'} onClick={confirm}>
                {step === 'confirming' ? 'Проверяем…' : 'Подтвердить'}
              </button>
              <button className="btn-ghost" disabled={busy} onClick={onClose}>Отмена</button>
            </div>
          </>
        )}
      </div>
    </div>
  );
}
