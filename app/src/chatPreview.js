export const chatPreview = process.env.NODE_ENV === 'development'
  && process.env.REACT_APP_CHAT_PREVIEW === '1'
  && ['localhost', '127.0.0.1'].includes(window.location.hostname);

export function previewProfile(msisdn) {
  return { owner: { msisdn } };
}

const wait = (ms) => new Promise((resolve) => setTimeout(resolve, ms));
const responseId = 'a1b2c3d4e5f60718293a4b5c6d7e8f90';

// Локальный предпросмотр UI без агента: те же типы событий, что у сервера.
export async function* previewEvents({ message, topic, conversationId } = {}) {
  const text = String(message || '').toLowerCase();
  const id = conversationId || 'preview';
  const done = { type: 'completion', response_id: responseId, conversation_id: id,
    outcome: 'answered', feedback_eligible: true };

  yield { type: 'status', label: 'Разбираю запрос' };
  await wait(450);

  if (topic === 'internet' || /интернет|инет|связ|сеть/.test(text)) {
    yield { type: 'status', label: 'Проверяю данные текущего номера' };
    await wait(700);
    yield { type: 'message', text: 'В вашем регионе действует ограничение мобильного интернета. '
      + 'Доступны только ресурсы из белого списка МОТИВ.' };
    yield { type: 'card', title: 'Проверка интернета', rows: [
      { label: 'Остаток интернета', value: '38 ГБ' },
      { label: 'Баланс', value: '405,30 ₽' },
    ], buttons: [{ kind: 'link', label: 'Список доступных ресурсов', url: 'https://whitelist.motivtelecom.ru/' }] };
    yield done;
    return;
  }

  if (/пополн|баланс/.test(text)) {
    yield { type: 'status', label: 'Проверяю баланс' };
    await wait(500);
    yield { type: 'message', text: 'На вашем счёте 405,30 ₽.' };
    yield { type: 'card', title: 'Данные по вашему номеру', rows: [{ label: 'Баланс', value: '405,30 ₽' }],
      buttons: [{ kind: 'topup', label: 'Пополнить на 193,01 ₽', amount: 193.01 }] };
    yield done;
    return;
  }

  if (/услуг|подключ|интернет-пакет|гигабайт/.test(text)) {
    yield { type: 'status', label: 'Проверяю доступные услуги' };
    await wait(500);
    yield { type: 'message', text: 'Услуга «Мобильный интернет» не активна. Доступно подключение с подтверждением.' };
    yield { type: 'card', title: 'Проверка интернета', rows: [
      { label: 'Остаток интернета', value: '38 ГБ' },
      { label: 'Мобильный интернет', value: '0,00 ₽' },
    ], buttons: [{ kind: 'service', label: 'Подключить «Мобильный интернет»', service_id: 1244, action: 'activate' }] };
    yield done;
    return;
  }

  if (/оператор|платёж|платеж|перенести|возврат/.test(text)) {
    yield { type: 'status', label: 'Готовлю обращение' };
    await wait(500);
    yield { type: 'handoff', summary: 'Абонент просит вернуть ошибочный платёж.',
      question: 'Верните ошибочный платёж', checked: ['История платежей'], intent: 'payment_missing' };
    yield done;
    return;
  }

  yield { type: 'message', text: 'Я ассистент поддержки МОТИВ. Могу помочь с интернетом, тарифом, '
    + 'балансом и списаниями — напишите, что случилось.' };
  yield done;
}
