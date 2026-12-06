// Чистые функции разбора и проверки текста чата. Вынесены из ChatScreen,
// чтобы их можно было покрыть юнит-тестами без рендера приложения.
import { safeChatUrl, paymentUrl } from './stand';

export const CARD_LINE = /^([^:\n]{1,80}):\s*(.+)$/;
const FACT_LABELS = /^(?:стоимость|цена|условия|баланс|остаток|абонплата|период|статус|дата)/i;

const normalize = (value) => String(value).replace(/\u00a0/g, ' ').replace(/[.\s]+$/, '').toLocaleLowerCase('ru');

// Убираем из текста строки, которые уже показаны в карточке.
export function stripCardRows(text, rows) {
  if (!text || !rows?.length) return text;
  const keys = new Set(rows.map((row) => `${row.label}\u0000${String(row.value).replace(/[.\s]+$/, '')}`));
  const kept = [];
  for (const line of String(text).split('\n')) {
    const match = line.trim().match(CARD_LINE);
    if (match && keys.has(`${match[1].trim()}\u0000${match[2].trim().replace(/[.\s]+$/, '')}`)) continue;
    kept.push(line);
  }
  return kept.join('\n').replace(/\n{3,}/g, '\n\n').trim();
}

// Убираем из объяснения предложения, которые дословно повторяют значения карточки.
// Советы и расчёты («Пополните на …») не трогаем: это не строки карточки.
export function stripCardSentences(text, rows) {
  if (!text || !rows?.length) return text;
  const pairs = rows.map((row) => ({ label: normalize(row.label), value: normalize(row.value) }))
    .filter((row) => row.label || row.value);
  if (!pairs.length) return text;
  const sentences = String(text).match(/[^.!?]+[.!?]*/g) || [text];
  const kept = sentences.filter((sentence) => {
    const match = sentence.trim().match(CARD_LINE);
    if (!match) return true;
    const label = normalize(match[1]);
    const value = normalize(match[2]);
    if (pairs.some((row) => row.label && row.label === label)) return false;
    return !(FACT_LABELS.test(label) && pairs.some(
      (row) => row.value && (value === row.value || value.startsWith(row.value + ' ')),
    ));
  });
  return kept.join('').replace(/\.\.(?!\.)/g, '.').trim();
}

export function dedupeWithCard(text, card) {
  if (!text || !card?.rows?.length) return text;
  return stripCardSentences(stripCardRows(text, card.rows), card.rows);
}

// Сервер сохраняет ответ как текст: объяснение и строки карточки через пустую строку.
// Возвращаем карточку в структурированном виде, чтобы история выглядела как в чате.
export function parseSavedAnswer(content) {
  const blocks = String(content || '').split(/\n{2,}/).map((part) => part.trim()).filter(Boolean);
  const texts = [];
  let card = null;
  for (const block of blocks) {
    const lines = block.split('\n').map((line) => line.trim()).filter(Boolean);
    if (lines.length >= 2 && !CARD_LINE.test(lines[0])) {
      const rows = [];
      for (const line of lines.slice(1)) {
        const match = line.match(CARD_LINE);
        if (!match) { rows.length = 0; break; }
        rows.push({ label: match[1].trim(), value: match[2].trim() });
      }
      if (rows.length) {
        if (!card) card = { title: lines[0], rows };
        else texts.push(block); // несколько карточек не склеиваем в одну
        continue;
      }
    }
    texts.push(block);
  }
  return { text: dedupeWithCard(texts.join('\n\n'), card), card };
}

export function knownButtons(value) {
  return (Array.isArray(value) ? value : []).filter((button) => {
    if (!button || typeof button.label !== 'string' || !button.label.trim()) return false;
    switch (button.kind) {
      case 'reply': return button.text === undefined || typeof button.text === 'string';
      case 'link': return Boolean(safeChatUrl(button.url) || paymentUrl(button.url));
      case 'service': return Number.isSafeInteger(button.service_id)
        && ['activate', 'deactivate', 'auto'].includes(button.action);
      case 'topup': return button.amount == null || (Number.isFinite(button.amount) && button.amount >= 1);
      case 'handoff': return typeof button.summary === 'string';
      default: return false;
    }
  });
}

export function hasSecret(text) {
  return /^\d{6}$/.test(text)
    || /(?:код(?:\s+(?:из\s+sms|подтверждения))?|\botp\b|\bsms\b)\s*[:=]?\s*\d{6}\b/iu.test(text)
    || /\bbearer\s+\S+|[?&#](?:access_|refresh_)?token=|\beyJ[\w-]+\.[\w-]+\.[\w-]+/i.test(text);
}
