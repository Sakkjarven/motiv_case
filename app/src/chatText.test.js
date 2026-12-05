import {
  hasSecret, knownButtons, parseSavedAnswer, stripCardRows, stripCardSentences,
} from './chatText';

describe('parseSavedAnswer', () => {
  test('восстанавливает карточку из серверного текста', () => {
    const saved = 'На вашем счёте 212,40 ₽.\n\nДанные по вашему номеру\nБаланс: 212,40 ₽';
    const parsed = parseSavedAnswer(saved);
    expect(parsed.card).toEqual({ title: 'Данные по вашему номеру', rows: [{ label: 'Баланс', value: '212,40 ₽' }] });
    expect(parsed.text).toBe('На вашем счёте 212,40 ₽.');
  });

  test('убирает из текста строку, которая повторяет карточку', () => {
    const saved = 'Баланс: 212,40 ₽\n\nДанные по вашему номеру\nБаланс: 212,40 ₽';
    const parsed = parseSavedAnswer(saved);
    expect(parsed.card.rows).toHaveLength(1);
    expect(parsed.text).toBe('');
  });

  test('обычный текст без карточки не ломается', () => {
    expect(parseSavedAnswer('Здравствуйте! Что случилось?')).toEqual({
      text: 'Здравствуйте! Что случилось?', card: null,
    });
  });
});

describe('stripCardSentences', () => {
  const rows = [
    { label: 'Баланс', value: '405,30 ₽' },
    { label: 'Мобильный интернет', value: '0,00 ₽' },
    { label: 'Условия', value: 'Базовая услуга доступа в интернет.' },
  ];

  test('убирает повтор фактов, но оставляет причину и совет', () => {
    const text = 'Остаток интернета: 38 ГБ. Баланс: 405,30 ₽. '
      + 'Услуга «Мобильный интернет» не активна. Стоимость услуги: 0,00 ₽. '
      + 'Условия услуги: Базовая услуга доступа в интернет. Пополните на 193,01 ₽.';
    const result = stripCardSentences(text, rows);
    expect(result).not.toContain('405,30');
    expect(result).not.toContain('0,00');
    expect(result).toContain('не активна');
    expect(result).toContain('Пополните на 193,01 ₽');
  });

  test('не трогает расчёт суммы', () => {
    const text = 'Расчёт: 313,00 − 120,00 + 0,01 = 193,01 ₽.';
    expect(stripCardSentences(text, rows)).toBe(text);
  });
});

describe('stripCardRows', () => {
  test('удаляет только совпавшие строки', () => {
    const text = 'Остаток интернета: 38 ГБ\nВажное: проверьте APN';
    expect(stripCardRows(text, [{ label: 'Остаток интернета', value: '38 ГБ' }]))
      .toBe('Важное: проверьте APN');
  });
});

describe('knownButtons', () => {
  test('пропускает валидные серверные кнопки и отбрасывает опасные', () => {
    const result = knownButtons([
      { kind: 'reply', label: 'Помогло', text: 'Спасибо' },
      { kind: 'link', label: 'Список', url: 'https://whitelist.motivtelecom.ru/' },
      { kind: 'link', label: 'Фишинг', url: 'https://evil.invalid/pay' },
      { kind: 'service', label: 'Подключить', service_id: 1244, action: 'activate' },
      { kind: 'service', label: 'Кривая', service_id: 1.5, action: 'activate' },
      { kind: 'topup', label: 'Пополнить', amount: 193.01 },
      { kind: 'handoff', label: 'Оператор', summary: 'Резюме' },
      { kind: 'handoffConfirm', label: 'Локальная кнопка' },
      { kind: 'retry', label: 'Локальная кнопка', text: 'ещё раз' },
      { kind: 'nonsense', label: 'x' },
    ]);
    expect(result.map((button) => button.label)).toEqual([
      'Помогло', 'Список', 'Подключить', 'Пополнить', 'Оператор',
    ]);
  });
});

describe('hasSecret', () => {
  test('распознаёт коды, токены и JWT', () => {
    expect(hasSecret('123456')).toBe(true);
    expect(hasSecret('Bearer abc.def')).toBe(true);
    expect(hasSecret('https://x/?token=secret')).toBe(true);
    expect(hasSecret('eyJhbGciOi.abc.def')).toBe(true);
  });

  test('обычный текст секретом не считается', () => {
    expect(hasSecret('Не работает интернет')).toBe(false);
    expect(hasSecret('Пополните на 193,01 ₽')).toBe(false);
  });
});
