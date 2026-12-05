import React from 'react';

const currencies = new Intl.NumberFormat('ru-RU', { style: 'currency', currency: 'RUB' });
const displayAmount = (value) => value != null && value !== '' && Number.isFinite(Number(value))
  ? currencies.format(Number(value)) : '—';
const operationNames = { fee: 'Списание', call: 'Звонок', sms: 'SMS' };

export default function ProfileDetailsScreen({ section, profile, error, onRetry, onAsk }) {
  const tariff = section === 'tariff';
  return (
    <div className="screen-body">
      <div className="topbar"><h1 className="topbar-title profile-detail-title">{tariff ? 'Тариф' : 'Расходы'}</h1></div>
      {error ? (
        <div className="card">
          <p role="alert" className="form-err">{error}</p>
          <button type="button" className="btn-fill" onClick={onRetry}>Повторить</button>
        </div>
      ) : !profile ? (
        <div className="card" role="status">Загружаю данные абонента…</div>
      ) : tariff ? <Tariff profile={profile} /> : <Charges profile={profile} />}
      <div className="card">
        <button type="button" className="btn-fill btn-block" onClick={onAsk}>Спросить ассистента</button>
      </div>
    </div>
  );
}

function Tariff({ profile }) {
  const billing = profile.billing;
  const plan = billing?.tariff?.tariffPlan;
  const packs = billing?.resourcePack || [];
  const services = (billing?.services?.service || []).filter((service) => !service.is_blocked);
  return (
    <>
      <section className="card">
        <h2 className="t-name">{plan?.name || 'Текущий тариф'}</h2>
        <div className="kv-row"><span>Абонплата</span><b>{displayAmount(profile.roaming?.tariff?.constructor?.abon)}</b></div>
        <div className="kv-row"><span>Следующее списание</span><b>{plan?.nextChargeDate || '—'}</b></div>
      </section>
      <section className="card">
        <h2 className="t-name">Остатки пакетов</h2>
        {packs.length ? packs.map((pack, index) => (
          <div className="kv-row" key={index}><span>{pack.unit_name || 'Пакет'}</span>
            <b>{pack.volume ?? '—'}{pack.nominal != null ? ` из ${pack.nominal}` : ''}</b></div>
        )) : <p className="bal-sub">Данные об остатках недоступны.</p>}
      </section>
      <section className="card">
        <h2 className="t-name">Подключённые услуги</h2>
        {services.length ? services.map((service, index) => (
          <div className="kv-row" key={service.id ?? index}><span>{service.fullName || service.name || 'Услуга'}</span></div>
        )) : <p className="bal-sub">Нет данных о подключённых услугах.</p>}
      </section>
    </>
  );
}

function Charges({ profile }) {
  const operations = profile.detalization?.operations;
  return (
    <section className="card">
      <h2 className="t-name">Последние операции</h2>
      {operations?.length ? operations.map((operation, index) => (
        <div className="kv-row" key={operation.id ?? index}>
          <div><b>{operation.name || operationNames[operation.type] || 'Операция'}</b>
            {operation.date && <div className="bal-sub">{operation.date}</div>}</div>
          <b>{displayAmount(operation.price)}</b>
        </div>
      )) : <p className="bal-sub">{operations ? 'Операций пока нет.' : 'Детализация недоступна.'}</p>}
    </section>
  );
}
