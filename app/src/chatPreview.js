export const chatPreview = process.env.NODE_ENV === 'development'
  && process.env.REACT_APP_CHAT_PREVIEW === '1'
  && ['localhost', '127.0.0.1'].includes(window.location.hostname);

export function previewProfile(msisdn) {
  return { owner: { msisdn } };
}

export async function* previewEvents() {
  yield {
    type: 'message',
    text: 'Вопрос выбран. Ответ появится после подключения сервера поддержки.',
  };
}
