// Чистые помощники контракта диалога V2: тело /chat, типизированные
// action_id, восстановление blocks/operation из истории и проверка completion.
import { parseSavedAnswer, stripCardRows, stripCardSentences } from './chatText';

export const ACTION_IDS = Object.freeze([
  'apn', 'tethering', 'package_exhausted', 'package_remaining', 'topup',
]);
const ACTION_ID_SET = new Set(ACTION_IDS);
const HANDOFF_STATUSES = new Set(['offered', 'sending', 'confirmed', 'failed', 'unknown', 'expired']);

export const HANDOFF_PROMPT = 'Передать обращение оператору?';
export const HANDOFF_BUTTONS = Object.freeze([
  Object.freeze({ kind: 'handoffConfirm', label: 'Передать оператору' }),
  Object.freeze({ kind: 'handoffDecline', label: 'Не сейчас' }),
]);

const normalize = (value) => String(value || '')
  .replace(/\u00a0/g, ' ')
  .replace(/ё/gi, 'е')
  .replace(/\s+/g, ' ')
  .trim()
  .toLocaleLowerCase('ru');

const ACTION_LABELS = new Map([
  ['настроить мобильный интернет', 'apn'],
  ['настройки apn', 'apn'],
  ['настроить интернет', 'apn'],
  ['раздать интернет', 'tethering'],
  ['настроить раздачу интернета', 'tethering'],
  ['закончились гигабайты', 'package_exhausted'],
  ['закончился пакет интернета', 'package_exhausted'],
  ['остатки гб, минут и sms', 'package_remaining'],
  ['сколько осталось гб, минут и sms', 'package_remaining'],
  ['добавить интернет', 'topup'],
  ['пополнить баланс', 'topup'],
]);

// Пункты меню и типизированные команды, которым соответствует ActionId.
// Свободный текст и неоднозначные кнопки остаются текстовыми.
export function actionIdForLabel(label) {
  const key = normalize(label);
  if (!key) return null;
  if (ACTION_LABELS.has(key)) return ACTION_LABELS.get(key);
  if (/\bapn\b|точк\w* доступа/.test(key)) return 'apn';
  if (/(?:^|\s)раздат\w*\s+(?:интернет|трафик)|раздач\w*\s+интернет|режим\w* модема|настроить модем/.test(key)) {
    return 'tethering';
  }
  if (/закончил\w*.*(?:гигабайт|пакет)|исчерпа\w*.*(?:гигабайт|пакет|трафик)/.test(key)) {
    return 'package_exhausted';
  }
  if (/остат(?:ок|ки|ков)\b.*(?:гб|гигабайт|минут|sms)|сколько осталось/.test(key)) {
    return 'package_remaining';
  }
  if (/^пополнить(?: баланс)?$/.test(key)) return 'topup';
  return null;
}

let requestSeq = 0;

// request_id: ^[A-Za-z0-9_-]{1,128}$ по контракту /chat.
export function newRequestId() {
  try {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
      const id = crypto.randomUUID().replace(/-/g, '');
      if (/^[A-Za-z0-9_-]{1,128}$/.test(id)) return id;
    }
  } catch {
    // crypto может быть недоступен в старом WebView.
  }
  requestSeq += 1;
  return `req${Date.now().toString(36)}${requestSeq.toString(36)}${Math.random().toString(36).slice(2, 14)}`;
}

export function isActionId(value) {
  return typeof value === 'string' && /^[a-f0-9]{32}$/.test(value);
}

// Если передан action_id, message не обязателен; topic с action_id не совместим.
export function chatRequestBody({ message, topic, conversationId, requestId, actionId } = {}) {
  const body = {};
  if (ACTION_ID_SET.has(actionId)) body.action_id = actionId;
  else if (topic) body.topic = topic;
  else body.message = String(message == null ? '' : message);
  if (conversationId) body.conversation_id = conversationId;
  if (requestId) body.request_id = requestId;
  return body;
}

// Финализируем ход только по completion своего request_id и диалога.
export function completionMatches(event, { conversationId, requestId } = {}) {
  return Boolean(event && event.type === 'completion')
    && typeof requestId === 'string' && requestId.length > 0
    && event.request_id === requestId
    && (!conversationId || event.conversation_id === conversationId);
}

export function proposalFromOffer(event, conversationId) {
  if (!event || !isActionId(event.action_id)) return null;
  return {
    actionId: event.action_id,
    conversationId: conversationId || null,
    summary: typeof event.summary === 'string' ? event.summary : '',
    question: typeof event.question === 'string' ? event.question : '',
    checked: Array.isArray(event.checked) ? event.checked.filter((item) => typeof item === 'string') : [],
    intent: typeof event.intent === 'string' ? event.intent : null,
  };
}

export function proposalText(proposal) {
  const question = typeof proposal?.question === 'string' ? proposal.question.trim() : '';
  const summary = typeof proposal?.summary === 'string' ? proposal.summary.trim() : '';
  return [
    HANDOFF_PROMPT,
    question ? `Вопрос: ${question}` : '',
    summary && summary !== question ? summary : '',
  ].filter(Boolean).join('\n\n');
}

export function isHandoffPrompt(text) {
  return String(text || '').trim() === HANDOFF_PROMPT;
}

function handoffProposal(operation, actionId) {
  return {
    actionId,
    conversationId: null,
    summary: typeof operation.summary === 'string' ? operation.summary : '',
    question: typeof operation.question === 'string' ? operation.question : '',
    checked: Array.isArray(operation.checked)
      ? operation.checked.filter((item) => typeof item === 'string') : [],
    intent: typeof operation.intent === 'string' ? operation.intent : null,
  };
}

export function confirmedHandoffTicket(operation) {
  const ticket = operation?.ticket_id;
  return operation?.status === 'confirmed' && ['number', 'string'].includes(typeof ticket)
    ? String(ticket).trim().slice(0, 80) : '';
}

// Состояние передачи оператору из message.operation для истории.
export function handoffView(operation) {
  if (!operation || operation.kind !== 'handoff') return null;
  const status = HANDOFF_STATUSES.has(operation.status) ? operation.status : 'unknown';
  const actionId = isActionId(operation.action_id) ? operation.action_id : null;
  const ticket = confirmedHandoffTicket(operation);
  if (status === 'offered') {
    if (!actionId) return { status: 'expired', actionId: null, proposal: null,
      resolution: 'Предложение устарело: передача оператору больше недоступна.' };
    return { status, actionId, proposal: handoffProposal(operation, actionId) };
  }
  if (status === 'sending') {
    return { status, actionId, resolution: 'Передача оператору выполняется… Если статус не обновится, откройте историю.' };
  }
  if (status === 'confirmed' && ticket) {
    return { status, actionId, notice: {
      system: true,
      text: `Обращение передано оператору. Номер обращения: **${ticket}**.`,
    } };
  }
  if (status === 'failed') {
    return { status, actionId, retry: true, notice: {
      error: true,
      text: 'Передача оператору не удалась. Проверьте историю обращений или попробуйте ещё раз.',
    } };
  }
  if (status === 'expired') {
    return { status, actionId: null,
      resolution: 'Предложение устарело: передача оператору больше недоступна.' };
  }
  return { status: 'unknown', actionId, notice: {
    error: true,
    text: 'Результат передачи оператору неизвестен — проверьте историю обращений.',
  } };
}

// blocks: [{type:"message",text} | {type:"card",title,rows}] в порядке показа.
// Текст, дословно повторяющий карточку, скрываем как в живом чате.
export function blocksToEntries(blocks) {
  if (!Array.isArray(blocks)) return null;
  const entries = [];
  for (const block of blocks) {
    if (!block || typeof block !== 'object') continue;
    if (block.type === 'message' && typeof block.text === 'string' && block.text.trim()) {
      entries.push({ text: block.text });
    } else if (block.type === 'card' && typeof block.title === 'string') {
      const rows = (Array.isArray(block.rows) ? block.rows : [])
        .filter((row) => row && typeof row.label === 'string'
          && (typeof row.value === 'string' || typeof row.value === 'number'))
        .map((row) => ({ label: row.label, value: String(row.value) }));
      if (!rows.length) continue;
      for (const entry of entries) {
        if (typeof entry.text !== 'string') continue;
        const text = stripCardSentences(stripCardRows(entry.text, rows), rows);
        entry.text = text;
        if (!text) entry.hidden = true;
      }
      entries.push({ card: { title: block.title, rows } });
    }
  }
  return entries.length ? entries : null;
}

function contentEntries(blocks, content) {
  const fromBlocks = blocksToEntries(blocks);
  if (fromBlocks) return fromBlocks;
  const parsed = parseSavedAnswer(content);
  const entry = {};
  if (parsed.text) entry.text = parsed.text;
  if (parsed.card) entry.card = parsed.card;
  if (!entry.text && !entry.card && content) entry.text = String(content);
  return entry.text || entry.card ? [entry] : [];
}

// История: blocks — основное представление, parseSavedAnswer — fallback
// для старых сообщений без blocks. operation добавляет состояние handoff.
export function messagesFromSaved(message, conversationId) {
  if (!message || typeof message !== 'object') return [];
  if (message.role === 'user') {
    return [{ role: 'user', text: String(message.content || '') }];
  }
  const entries = contentEntries(message.blocks, message.content);
  const view = handoffView(message.operation);
  if (view?.proposal) {
    let index = entries.findIndex((entry) => isHandoffPrompt(entry.text));
    if (index < 0 && entries.length) index = entries.length - 1;
    if (index >= 0) {
      const entry = entries[index];
      entry.text = proposalText(view.proposal);
      entry.proposal = { ...view.proposal, conversationId: conversationId || null };
      entry.buttons = HANDOFF_BUTTONS.map((button) => ({ ...button }));
      delete entry.hidden;
    }
  } else if (view?.resolution) {
    const last = entries[entries.length - 1];
    if (last) last.resolution = view.resolution;
  }
  const result = entries.map((entry, index) => ({
    role: 'assistant',
    ...entry,
    ...(index === entries.length - 1 ? {
      responseId: message.response_id || undefined,
      conversationId,
      feedbackEligible: message.feedback_eligible === true,
      feedback: message.feedback || undefined,
    } : {}),
  }));
  if (view?.notice) {
    result.push({
      role: 'assistant',
      system: view.notice.system === true,
      error: view.notice.error === true,
      text: view.notice.text,
    });
  }
  if (view?.retry) {
    const target = result[result.length - 1];
    if (target) {
      if (view.proposal) {
        target.error = true;
        target.proposal = { ...view.proposal, conversationId: conversationId || null };
        target.buttons = [{ kind: 'handoffConfirm', label: 'Попробовать снова' }];
      } else {
        // У завершённого действия action_id уже нет: повторяем вопрос новым ходом.
        target.buttons = [{ kind: 'retry', label: 'Попробовать снова' }];
      }
    }
  }
  return result;
}

export function findSavedTurn(messages, requestId) {
  if (!requestId) return null;
  return (Array.isArray(messages) ? messages : []).find((message) => message
    && message.role === 'assistant' && message.request_id === requestId) || null;
}
