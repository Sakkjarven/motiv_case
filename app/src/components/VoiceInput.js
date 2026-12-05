import React, { useEffect, useRef, useState } from 'react';

const speechErrors = {
  'not-allowed': 'Доступ к микрофону закрыт. Разрешите его в браузере или введите текст.',
  'service-not-allowed': 'Распознавание заблокировано браузером. Введите текст вручную.',
  'audio-capture': 'Микрофон недоступен. Проверьте подключение или введите текст.',
  'no-speech': 'Речь не распознана. Попробуйте ещё раз.',
  network: 'Сервис распознавания недоступен. Введите текст вручную.',
};

export default function VoiceInput({ active, disabled, onDraft }) {
  const instance = useRef(null);
  const [listening, setListening] = useState(false);
  const [notice, setNotice] = useState('');

  useEffect(() => {
    if (!active || disabled) {
      setListening(false);
      setNotice('');
      const current = instance.current;
      instance.current = null;
      current?.abort();
    }
    return () => {
      const current = instance.current;
      instance.current = null;
      current?.abort();
    };
  }, [active, disabled]);

  function toggle() {
    if (instance.current) {
      instance.current.stop();
      return;
    }
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Recognition) {
      setNotice('Этот браузер не поддерживает диктовку. Введите текст вручную.');
      return;
    }
    const speech = new Recognition();
    speech.lang = 'ru-RU';
    speech.interimResults = false;
    speech.onresult = (event) => {
      if (instance.current !== speech) return;
      const text = Array.from(event.results).slice(event.resultIndex)
        .map((result) => result[0]?.transcript).filter(Boolean).join(' ').trim();
      if (text) {
        onDraft(text);
        setNotice('Проверьте текст перед отправкой.');
      }
    };
    speech.onerror = (event) => {
      if (instance.current !== speech) return;
      if (event.error !== 'aborted') {
        setNotice(speechErrors[event.error] || 'Не удалось распознать речь. Введите текст вручную.');
      }
      instance.current = null;
      setListening(false);
    };
    speech.onend = () => {
      if (instance.current !== speech) return;
      instance.current = null;
      setListening(false);
      setNotice((current) => current === 'Слушаю…' ? 'Речь не распознана. Попробуйте ещё раз.' : current);
    };
    try {
      instance.current = speech;
      speech.start();
      setNotice('Слушаю…');
      setListening(true);
    } catch {
      instance.current = null;
      setNotice('Не удалось включить микрофон. Введите текст вручную.');
    }
  }

  return (
    <>
      {notice && <span className="voice-notice" role="status">{notice}</span>}
      <button type="button" className={'chat-icon-btn voice-btn' + (listening ? ' listening' : '')}
        aria-label={listening ? 'Остановить диктовку' : 'Голосовой ввод'}
        aria-pressed={listening} disabled={disabled} onClick={toggle}>
        <svg width="22" height="22" viewBox="0 0 24 24" fill="none" stroke="currentColor"
          strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
          {listening ? <rect x="7" y="7" width="10" height="10" rx="1" /> : (
            <><rect x="9" y="3" width="6" height="12" rx="3" /><path d="M5 11v1a7 7 0 0 0 14 0v-1M12 19v3m-3 0h6" /></>
          )}
        </svg>
      </button>
    </>
  );
}
