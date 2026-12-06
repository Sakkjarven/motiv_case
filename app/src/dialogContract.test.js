import {
  actionIdForLabel, blocksToEntries, chatRequestBody, completionMatches, findSavedTurn,
  handoffView, messagesFromSaved, newRequestId, proposalFromOffer, proposalText,
} from './dialogContract';

const offerId = '0123456789abcdef0123456789abcdef';

describe('actionIdForLabel', () => {
  test('маппит пункты меню на контрактные ActionId', () => {
    expect(actionIdForLabel('Настроить мобильный интернет')).toBe('apn');
    expect(actionIdForLabel('Настройки APN')).toBe('apn');
    expect(actionIdForLabel('Раздать интернет')).toBe('tethering');
    expect(actionIdForLabel('Закончились гигабайты')).toBe('package_exhausted');
    expect(actionIdForLabel('Закончился пакет интернета')).toBe('package_exhausted');
    expect(actionIdForLabel('Остатки ГБ, минут и SMS')).toBe('package_remaining');
    expect(actionIdForLabel('Сколько осталось ГБ, минут и SMS')).toBe('package_remaining');
    expect(actionIdForLabel('Добавить интернет')).toBe('topup');
    expect(actionIdForLabel('Пополнить баланс')).toBe('topup');
  });

  test('свободный текст и неоднозначные кнопки остаются текстовыми', () => {
    expect(actionIdForLabel('Медленно работает')).toBeNull();
    expect(actionIdForLabel('Сеть не появилась')).toBeNull();
    expect(actionIdForLabel('Помогло')).toBeNull();
    expect(actionIdForLabel('Настроить интернет / раздачу')).toBeNull();
  });
});

describe('request_id и тело /chat', () => {
  test('генерирует request_id по контрактному шаблону', () => {
    const first = newRequestId();
    const second = newRequestId();
    expect(first).toMatch(/^[A-Za-z0-9_-]{1,128}$/);
    expect(second).toMatch(/^[A-Za-z0-9_-]{1,128}$/);
    expect(first).not.toBe(second);
  });

  test('передаёт action_id без обязательного message', () => {
    expect(chatRequestBody({
      message: 'Пополнить баланс', conversationId: 'c1', requestId: 'r1', actionId: 'topup',
    })).toEqual({ action_id: 'topup', conversation_id: 'c1', request_id: 'r1' });
  });

  test('обычный текст и topic сохраняют message', () => {
    expect(chatRequestBody({ message: 'Привет', requestId: 'r1' }))
      .toEqual({ message: 'Привет', request_id: 'r1' });
    expect(chatRequestBody({ message: 'Привет', topic: 'internet' }))
      .toEqual({ topic: 'internet' });
  });

  test('completion принимается только со своим request_id и диалогом', () => {
    const turn = { conversationId: 'c1', requestId: 'r1' };
    expect(completionMatches({ type: 'completion', conversation_id: 'c1', request_id: 'r1' }, turn)).toBe(true);
    expect(completionMatches({ type: 'completion', conversation_id: 'c1', request_id: 'r2' }, turn)).toBe(false);
    expect(completionMatches({ type: 'completion', conversation_id: 'c2', request_id: 'r1' }, turn)).toBe(false);
    expect(completionMatches({ type: 'completion', conversation_id: 'c1' }, turn)).toBe(false);
    expect(completionMatches({ type: 'completion', request_id: 'r1' }, { requestId: 'r1' })).toBe(true);
  });
});

describe('handoff_offer и operation', () => {
  test('предложение валидирует 32-символьный action_id', () => {
    const proposal = proposalFromOffer({
      action_id: offerId, summary: 'Резюме', question: 'Вопрос', checked: ['Проверка', 1], intent: 'payment_missing',
    }, 'c1');
    expect(proposal).toEqual({
      actionId: offerId, conversationId: 'c1', summary: 'Резюме', question: 'Вопрос',
      checked: ['Проверка'], intent: 'payment_missing',
    });
    expect(proposalFromOffer({ action_id: 'bad' }, 'c1')).toBeNull();
    expect(proposalFromOffer({}, 'c1')).toBeNull();
  });

  test('текст предложения не дублирует вопрос в резюме', () => {
    expect(proposalText({ question: 'Верните платёж', summary: 'Верните платёж' }))
      .toBe('Передать обращение оператору?\n\nВопрос: Верните платёж');
  });

  test('offered без активного action_id считается устаревшим', () => {
    const view = handoffView({ kind: 'handoff', status: 'offered', action_id: null });
    expect(view.status).toBe('expired');
    expect(view.proposal).toBeNull();
    expect(view.resolution).toContain('устарело');
  });
});

describe('история: blocks и operation', () => {
  test('blocks восстанавливают карточку и скрывают повторяющий её текст', () => {
    const entries = blocksToEntries([
      { type: 'message', text: 'Баланс: 100 ₽. Остаток интернета: 5 ГБ.' },
      { type: 'card', title: 'Проверка', rows: [
        { label: 'Баланс', value: '100 ₽' },
        { label: 'Остаток интернета', value: '5 ГБ' },
      ] },
    ]);
    expect(entries).toHaveLength(2);
    expect(entries[0].hidden).toBe(true);
    expect(entries[1].card).toEqual({ title: 'Проверка', rows: [
      { label: 'Баланс', value: '100 ₽' },
      { label: 'Остаток интернета', value: '5 ГБ' },
    ] });
  });

  test('без blocks используется parseSavedAnswer', () => {
    const entries = messagesFromSaved({
      role: 'assistant', content: 'На счёте 100 ₽.\n\nБаланс\nБаланс: 100 ₽',
      response_id: 'resp', feedback_eligible: true,
    }, 'c1');
    expect(entries).toHaveLength(1);
    expect(entries[0].card).toEqual({ title: 'Баланс', rows: [{ label: 'Баланс', value: '100 ₽' }] });
    expect(entries[0].responseId).toBe('resp');
    expect(entries[0].feedbackEligible).toBe(true);
  });

  test('offered с action_id восстанавливает рабочее предложение', () => {
    const entries = messagesFromSaved({
      role: 'assistant', content: 'Передать обращение оператору?',
      blocks: [{ type: 'message', text: 'Передать обращение оператору?' }],
      operation: { kind: 'handoff', status: 'offered', action_id: offerId,
        summary: 'Резюме', question: 'Вопрос', checked: ['Проверка'], intent: 'payment_missing' },
    }, 'c1');
    expect(entries).toHaveLength(1);
    expect(entries[0].proposal).toEqual({
      actionId: offerId, conversationId: 'c1', summary: 'Резюме', question: 'Вопрос',
      checked: ['Проверка'], intent: 'payment_missing',
    });
    expect(entries[0].buttons.map((button) => button.kind)).toEqual(['handoffConfirm', 'handoffDecline']);
    expect(entries[0].text).toContain('Вопрос: Вопрос');
  });

  test('expired убирает кнопки и помечает предложение устаревшим', () => {
    const entries = messagesFromSaved({
      role: 'assistant', content: 'Передать обращение оператору?',
      blocks: [{ type: 'message', text: 'Передать обращение оператору?' }],
      operation: { kind: 'handoff', status: 'expired', action_id: null },
    }, 'c1');
    expect(entries[0].proposal).toBeUndefined();
    expect(entries[0].buttons).toBeUndefined();
    expect(entries[0].resolution).toContain('устарело');
  });

  test('confirmed добавляет system-строку с номером обращения', () => {
    const entries = messagesFromSaved({
      role: 'assistant', content: 'Передать обращение оператору?',
      blocks: [{ type: 'message', text: 'Передать обращение оператору?' }],
      operation: { kind: 'handoff', status: 'confirmed', ticket_id: 'T-42' },
    }, 'c1');
    expect(entries).toHaveLength(2);
    expect(entries[1]).toMatchObject({ system: true });
    expect(entries[1].text).toContain('T-42');
  });

  test.each([null, ' ', {}])('confirmed без действительного тикета показывает неизвестный результат: %p', (ticket_id) => {
    const view = handoffView({ kind: 'handoff', status: 'confirmed', ticket_id });
    expect(view.status).toBe('unknown');
    expect(view.notice).toMatchObject({ error: true });
  });

  test('failed и unknown показывают видимое состояние', () => {
    const failed = messagesFromSaved({
      role: 'assistant', content: 'Передать обращение оператору?',
      operation: { kind: 'handoff', status: 'failed', ticket_id: null },
    }, 'c1');
    expect(failed[failed.length - 1]).toMatchObject({ error: true });
    expect(failed[failed.length - 1].text).toContain('не удалась');
    expect(failed[failed.length - 1].buttons[0].kind).toBe('retry');

    const unknown = messagesFromSaved({
      role: 'assistant', content: 'Передать обращение оператору?',
      operation: { kind: 'handoff', status: 'unknown', ticket_id: null },
    }, 'c1');
    expect(unknown[unknown.length - 1].text).toContain('неизвестен');
  });

  test('sending показывает промежуточное состояние', () => {
    const entries = messagesFromSaved({
      role: 'assistant', content: 'Передать обращение оператору?',
      operation: { kind: 'handoff', status: 'sending', ticket_id: null },
    }, 'c1');
    expect(entries[0].resolution).toContain('выполняется');
  });

  test('findSavedTurn находит сохранённый ход по request_id', () => {
    const list = [
      { role: 'user', request_id: null },
      { role: 'assistant', request_id: 'rq-1', blocks: [] },
      { role: 'assistant', request_id: 'rq-2', blocks: [] },
    ];
    expect(findSavedTurn(list, 'rq-1')).toBe(list[1]);
    expect(findSavedTurn(list, 'missing')).toBeNull();
    expect(findSavedTurn([], 'rq-1')).toBeNull();
  });
});
