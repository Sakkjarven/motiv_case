import React, { useState, useEffect, useRef, useCallback } from 'react';
import { runAgent } from '../agent';
import {
  handoff, safeChatUrl, listConversations, createConversation, getConversation,
  renameConversation, deleteConversation, getProfile,
} from '../stand';
import { IconBack, IconSend } from '../icons';
import Hourglass from '../components/Hourglass';
import { MotivAvatar } from '../components/MotivCompanion';
import ServiceSheet from '../components/ServiceSheet';
import TopUpSheet from '../components/TopUpSheet';

import ChatHistoryPanel from '../components/ChatHistoryPanel';
import VoiceInput from '../components/VoiceInput';
import AnswerFeedback from '../components/AnswerFeedback';
import { chatPreview } from '../chatPreview';

import {
  chatSections, questionCommands, questionMenus, questionPrompts, greeting as GREETING,
} from '../chatMenu';

const now = () => new Date().toLocaleTimeString('ru', { hour: '2-digit', minute: '2-digit' });
let seq = 0;
const nid = () => `${Date.now()}-${seq++}`;

// **жирный** и [текст](https://…) без HTML-инъекций
function renderInline(text, keyBase, allowLinks) {
  const nodes = [];
  const re = /\*\*(.+?)\*\*|`([^`]+)`|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g;
  let last = 0; let m; let i = 0;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) nodes.push(text.slice(last, m.index));
    if (m[1] !== undefined) nodes.push(<strong key={`${keyBase}-${i}`}>{m[1]}</strong>);
    else if (m[2] !== undefined) nodes.push(<code key={`${keyBase}-${i}`}>{m[2]}</code>);
    else {
      const url = allowLinks && safeChatUrl(m[4]);
      nodes.push(url ? <a key={`${keyBase}-${i}`} href={url} target="_blank" rel="noopener noreferrer">{m[3]}</a> : m[3]);
    }
    last = re.lastIndex; i++;
  }
  if (last < text.length) nodes.push(text.slice(last));
  return nodes;
}
const formatText = (t, allowLinks) => String(t || '').split('\n').map((line, i) => <p key={i}>{renderInline(line, i, allowLinks)}</p>);

const CARD_LINE = /^([^:\n]{1,80}):\s*(.+)$/;

// Сервер сохраняет ответ как текст: объяснение и строки карточки через пустую строку.
// Возвращаем карточку в структурированном виде, чтобы история выглядела как в чате.
function parseSavedAnswer(content) {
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
        card = card ? { title: card.title, rows: [...card.rows, ...rows] } : { title: lines[0], rows };
        continue;
      }
    }
    texts.push(block);
  }
  return { text: dedupeWithCard(texts.join('\n\n'), card), card };
}

// Убираем из текста строки, которые уже показаны в карточке.
function stripCardRows(text, rows) {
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

function dedupeWithCard(text, card) {
  if (!text || !card?.rows?.length) return text;
  return stripCardSentences(stripCardRows(text, card.rows), card.rows);
}

// Убираем из объяснения предложения, которые дословно повторяют значения карточки.
const FACT_LABELS = /^(?:стоимость|цена|условия|баланс|остаток|абонплата|период|статус|дата)/i;
function stripCardSentences(text, rows) {
  if (!text || !rows?.length) return text;
  const normalize = (value) => String(value).replace(/\u00a0/g, ' ').replace(/[.\s]+$/, '').toLocaleLowerCase('ru');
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

function knownButtons(value) {
  return (Array.isArray(value) ? value : []).filter((button) => {
    if (!button || typeof button.label !== 'string' || !button.label.trim()) return false;
    switch (button.kind) {
      case 'reply': return button.text === undefined || typeof button.text === 'string';
      case 'link': return Boolean(safeChatUrl(button.url));
      case 'service': return Number.isSafeInteger(button.service_id)
        && ['activate', 'deactivate', 'auto'].includes(button.action);
      case 'topup': return button.amount == null || (Number.isFinite(button.amount) && button.amount >= 1);
      case 'handoff': return typeof button.summary === 'string';
      case 'handoffConfirm': return true;
      case 'handoffDecline': return true;
      case 'retry': return typeof button.text === 'string' && button.text.trim().length > 0;
      default: return false;
    }
  });
}

function hasSecret(text) {
  return /^\d{6}$/.test(text)
    || /(?:код(?:\s+(?:из\s+sms|подтверждения))?|\botp\b|\bsms\b)\s*[:=]?\s*\d{6}\b/iu.test(text)
    || /\bbearer\s+\S+|[?&#](?:access_|refresh_)?token=|\beyJ[\w-]+\.[\w-]+\.[\w-]+/i.test(text);
}

function listEntry(chat) {
  const date = new Date(chat.updated_at);
  return {
    id: chat.id,
    title: chat.title,
    updated: Number.isNaN(date.getTime()) ? '' : date.toLocaleString('ru-RU', {
      dateStyle: 'short', timeStyle: 'short',
    }),
  };
}

export default function ChatScreen({ active = true, seed, onConsumeSeed, onBack, onProfileChanged, onSessionExpired }) {
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState('');
  const [busy, setBusy] = useState(false);
  const [progress, setProgress] = useState(null);    // пустая строка до первого статуса
  const [persona, setPersona] = useState('assistant');
  const [topUp, setTopUp] = useState(null);         // кнопка пополнения { kind: 'topup', amount }
  const [sheet, setSheet] = useState(null);         // кнопка услуги, для которой открыт диалог подтверждения
  const [historyOpen, setHistoryOpen] = useState(false);
  const [menuTrail, setMenuTrail] = useState([]);
  const [questionContext, setQuestionContext] = useState('');
  const [chats, setChats] = useState([]);
  const [chatId, setChatId] = useState(() => chatPreview ? nid() : null);
  const [greetingText, setGreetingText] = useState(GREETING.text);
  const [historyLoading, setHistoryLoading] = useState(false);
  const [historyBusy, setHistoryBusy] = useState(false);
  const [historyError, setHistoryError] = useState('');
  const [historyRetry, setHistoryRetry] = useState(0);
  const turnRequest = useRef(null);
  const historyRequest = useRef(null);
  const handoffPending = useRef(false);
  const historyButton = useRef(null);
  const inputRef = useRef(null);
  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  const chatBody = useRef(null);
  const historyOpenRef = useRef(historyOpen);
  historyOpenRef.current = historyOpen;
  const chatIdRef = useRef(chatId);
  chatIdRef.current = chatId;

  useEffect(() => {
    const body = chatBody.current;
    if (!active || historyOpenRef.current || !body) return;
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    body.scrollTo({ top: body.scrollHeight, behavior: reduced ? 'auto' : 'smooth' });
  }, [messages, progress, active]);

  const push = useCallback((m) => {
    const id = nid();
    setMessages((prev) => [...prev, { id, time: now(), ...m }]);
    return id;
  }, []);
  const patch = useCallback((id, fn) => setMessages((prev) => prev.map((m) => (m.id === id ? fn(m) : m))), []);

  const cancelTurn = useCallback(() => {
    turnRequest.current?.abort();
    turnRequest.current = null;
    setProgress(null);
    setBusy(false);
  }, []);

  useEffect(() => {
    if (!active) {
      cancelTurn();
      historyRequest.current?.abort();
      setHistoryOpen(false);
      setTopUp(null);
      setSheet(null);
    }
    return () => {
      turnRequest.current?.abort();
      historyRequest.current?.abort();
    };
  }, [active, cancelTurn]);

  const lastUserText = () => {
    const last = [...messagesRef.current].reverse().find((m) => m.role === 'user' && !m.navigation);
    return typeof last?.text === 'string' ? last.text : '';
  };

  const doHandoff = useCallback(async (proposal, signal) => {
    if (chatPreview || handoffPending.current || typeof proposal?.summary !== 'string' || !proposal.summary.trim()) return;
    handoffPending.current = true;
    const question = proposal.question || lastUserText();
    try {
      const r = await handoff({
        summary: proposal.summary.slice(0, 4000),
        question: typeof question === 'string' && !hasSecret(question) ? question.slice(0, 2000) : null,
        checked: Array.isArray(proposal.checked) ? proposal.checked.filter((item) => typeof item === 'string') : null,
        intent: typeof proposal.intent === 'string' ? proposal.intent : null,
      }, signal);
      if (signal?.aborted) return;
      if ((typeof r?.ticket_id !== 'string' && typeof r?.ticket_id !== 'number') || !String(r.ticket_id).trim()) {
        throw new Error('Оператор не вернул номер обращения. Результат неизвестен — проверьте историю обращений.');
      }
      setPersona('operator');
      push({ role: 'assistant', system: true,
        text: `${r.message || 'Обращение передано оператору.'} Номер обращения: **${r.ticket_id}**.` });
    } catch (e) {
      if (signal?.aborted || e.name === 'AbortError') return;
      if (e.status === 401) onSessionExpired?.();
      else push({ role: 'assistant', error: true, text: `Не удалось передать оператору: ${e.message}`,
        proposal, buttons: [{ kind: 'handoffConfirm', label: 'Попробовать снова' }] });
    } finally {
      handoffPending.current = false;
    }
  }, [onSessionExpired, push]);

  const recoverInterrupted = useCallback(async (turn) => {
    const markInterrupted = () => {
      if (turn.lastResultId) patch(turn.lastResultId, (m) => ({ ...m, interrupted: true }));
      push({ role: 'assistant', error: true,
        text: 'Ответ прервался до подтверждения сохранения.',
        buttons: [{ kind: 'retry', label: 'Повторить', text: turn.userText }] });
    };
    if (!turn.conversationId || !turn.lastResultId) { markInterrupted(); return; }
    try {
      const detail = await getConversation(turn.conversationId);
      const list = Array.isArray(detail?.messages) ? detail.messages : [];
      const last = list[list.length - 1];
      const marker = (turn.answerStart || '').slice(0, 30);
      if (last?.role === 'assistant' && marker && String(last.content || '').includes(marker)) {
        patch(turn.lastResultId, (m) => ({ ...m, responseId: last.response_id,
          conversationId: turn.conversationId, feedbackEligible: last.feedback_eligible === true,
          feedback: last.feedback }));
        return;
      }
      markInterrupted();
    } catch {
      markInterrupted();
    }
  }, [patch, push]);

  const send = useCallback(async (raw, topic, context = questionContext) => {
    const text = (raw !== undefined ? raw : input).trim();
    if (!text || !active || turnRequest.current || historyRequest.current) return;
    const message = context ? `${context}. ${text}` : text;
    if (message.length > 2000) {
      push({ role: 'assistant', error: true, text: 'Сократите сообщение до 2 000 символов.' });
      return;
    }
    setInput('');
    setQuestionContext('');
    if (hasSecret(text)) {
      push({ role: 'assistant', system: true, text: 'Не отправляйте коды и токены в чат. Код из SMS вводится в окне подтверждения услуги.' });
      return;
    }
    push({ role: 'user', text });

    if (persona === 'operator') {
      push({ role: 'assistant', system: true, text: 'Обращение зарегистрировано. Продолжить переписку здесь пока нельзя.' });
      return;
    }

    const request = new AbortController();
    turnRequest.current = request;
    setBusy(true);
    setProgress('');
    const turn = { userText: message, conversationId: chatId, request, completed: false,
      hasResult: false, answerStart: '', lastResultId: null };
    let handedOff = false;
    try {
      if (!chatPreview && !turn.conversationId) {
        const detail = await createConversation(request.signal);
        if (request.signal.aborted) return;
        turn.conversationId = detail.id;
        chatIdRef.current = detail.id;
        setChatId(detail.id);
        setGreetingText(detail.messages?.[0]?.content || GREETING.text);
      }
      // Различимые названия в истории: первый вопрос становится темой диалога.
      // Диалог мог быть создан заранее кнопкой «Новый чат», поэтому проверяем
      // отсутствие пользовательских реплик, а не факт создания.
      if (turn.conversationId && !messagesRef.current.some((m) => m.role === 'user' && !m.navigation)) {
        renameConversation(turn.conversationId, text.slice(0, 60)).catch(() => {});
      }
      for await (const ev of runAgent({ message, topic, conversationId: turn.conversationId, signal: request.signal })) {
        if (request.signal.aborted) return;
        if (turn.conversationId && chatIdRef.current !== turn.conversationId) return;
        if (!ev || !ev.type) continue;
        if (ev.type === 'status' && typeof ev.label === 'string') {
          if (!turn.hasResult && ev.label.trim()) setProgress(ev.label);
        } else if (ev.type === 'message' && typeof ev.text === 'string') {
          setProgress(null);
          turn.hasResult = true;
          if (!turn.answerStart) turn.answerStart = ev.text;
          turn.lastResultId = push({ role: 'assistant', text: ev.text, buttons: knownButtons(ev.buttons) });
        } else if (ev.type === 'card' && typeof ev.title === 'string' && Array.isArray(ev.rows)) {
          setProgress(null);
          turn.hasResult = true;
          const rows = ev.rows.filter((row) => row && typeof row.label === 'string'
            && (typeof row.value === 'string' || typeof row.value === 'number'));
          if (!turn.answerStart) turn.answerStart = ev.title;
          if (turn.lastResultId) {
            // Цены, даты и условия показываем один раз — в карточке.
            patch(turn.lastResultId, (m) => {
              if (m.card || typeof m.text !== 'string') return m;
              const text = stripCardSentences(stripCardRows(m.text, rows), rows);
              return { ...m, text, hidden: !text && !(m.buttons || []).length };
            });
          }
          turn.lastResultId = push({ role: 'assistant', card: { title: ev.title, rows }, buttons: knownButtons(ev.buttons) });
        } else if (ev.type === 'completion' && ev.conversation_id === turn.conversationId
          && typeof ev.response_id === 'string' && /^[a-f0-9]{32}$/.test(ev.response_id)) {
          turn.completed = true;
          if (turn.lastResultId && !handedOff && ev.feedback_eligible === true && ev.outcome === 'answered') {
            patch(turn.lastResultId, (m) => ({ ...m, responseId: ev.response_id, conversationId: turn.conversationId, feedbackEligible: true }));
          }
        } else if (ev.type === 'handoff' && !handedOff) {
          setProgress(null);
          turn.hasResult = true;
          handedOff = true;
          const proposal = { summary: ev.summary, question: ev.question || lastUserText(),
            checked: Array.isArray(ev.checked) ? ev.checked : [], intent: ev.intent };
          const proposalText = [
            'Передать обращение оператору?',
            proposal.question ? `Вопрос: ${proposal.question}` : '',
            proposal.summary && proposal.summary !== proposal.question ? proposal.summary : '',
          ].filter(Boolean).join('\n\n');
          turn.lastResultId = push({ role: 'assistant', text: proposalText, proposal,
            buttons: [{ kind: 'handoffConfirm', label: 'Передать оператору' },
              { kind: 'handoffDecline', label: 'Не сейчас' }] });
        } else if (ev.type === 'error' && typeof ev.text === 'string') {
          setProgress(null);
          turn.hasResult = true;
          push({ role: 'assistant', error: true, text: ev.text });
        }
      }
      if (!turn.completed && !request.signal.aborted) {
        if (turn.conversationId) {
          if (turn.hasResult) await recoverInterrupted(turn);
          else push({ role: 'assistant', error: true, text: 'Ответ прервался. Отправьте вопрос ещё раз.' });
        } else if (!turn.hasResult) {
          push({ role: 'assistant', error: true, text: 'Ответ прервался. Отправьте вопрос ещё раз.' });
        }
      }
    } catch (e) {
      if (!request.signal.aborted && e.name !== 'AbortError') {
        if (e.status === 401) onSessionExpired?.();
        else push({ role: 'assistant', error: true, text: 'Не удалось получить ответ. Отправьте вопрос ещё раз.' });
      }
    } finally {
      if (turnRequest.current === request) {
        turnRequest.current = null;
        setProgress(null);
        setBusy(false);
      }
    }
  }, [active, chatId, input, onSessionExpired, patch, persona, push, questionContext, recoverInterrupted]);

  useEffect(() => {
    if (!seed || !active || busy) return;
    onConsumeSeed?.();
    send(seed);
  }, [seed, active, busy, send, onConsumeSeed]);

  useEffect(() => {
    if (chatPreview || !active || !historyOpen || historyBusy) return;
    const request = new AbortController();
    setHistoryLoading(true);
    listConversations(request.signal)
      .then(({ conversations }) => {
        if (!request.signal.aborted) setChats(conversations.map(listEntry));
      })
      .catch((error) => {
        if (request.signal.aborted || error.name === 'AbortError') return;
        if (error.status === 401) onSessionExpired?.();
        else setHistoryError('Не удалось загрузить историю.');
      })
      .finally(() => { if (!request.signal.aborted) setHistoryLoading(false); });
    return () => request.abort();
  }, [active, historyBusy, historyOpen, historyRetry, onSessionExpired]);

  const showMenu = (title, buttons, trail) => {
    setMenuTrail(trail);
    setQuestionContext('');
    push({ role: 'assistant', text: title, menu: true, navigation: true,
      buttons: [...buttons, { kind: 'menuBack', label: 'Назад' }, { kind: 'sections', label: 'Все темы' }] });
  };

  const onServiceDone = (r) => {
    const sourceId = sheet?.sourceId;
    const serviceId = r?.service?.id ?? sheet?.service_id;
    setSheet(null);
    if (sourceId) {
      patch(sourceId, (m) => ({ ...m, resolved: true,
        buttons: (m.buttons || []).filter((b) => !(b.kind === 'service' && b.service_id === serviceId)) }));
    }
    push({ role: 'assistant', system: true, text: `✅ ${r.message}` });
    onProfileChanged?.();
    getProfile().then((p) => {
      const item = (p.available_services || []).find((s) => Number(s.id) === Number(serviceId));
      if (!item) return;
      const activeNow = item.is_active === true;
      const canSwitch = activeNow ? item.can_deactivate : item.can_activate;
      const action = activeNow ? 'deactivate' : 'activate';
      push({ role: 'assistant', system: true, resolvedNote: true,
        text: `Фактический статус: «${item.name}» ${activeNow ? 'подключена' : 'отключена'}.`,
        buttons: canSwitch ? [{ kind: 'service', label: activeNow ? 'Проверить отключение' : 'Проверить подключение',
          service_id: item.id, action }] : undefined });
    }).catch(() => {});
  };

  const onButton = (b, m) => {
    if (busy || historyBusy || turnRequest.current || historyRequest.current) return;
    if (b.kind === 'section') {
      const section = chatSections.find((item) => item.label === b.label);
      if (!section) return;
      push({ role: 'user', text: b.label, navigation: true });
      showMenu('Что вас интересует?', section.questions.map((label) => ({
          kind: label === 'Описать свой вопрос' ? 'compose' : 'reply',
          label,
          text: questionCommands[label] || (label === 'Медленно работает' ? 'Медленно работает интернет' : label),
        })), [b.label]);
    } else if (b.kind === 'menuBack') {
      if (menuTrail.length > 1) onButton({ kind: 'section', label: menuTrail[0] });
      else onButton({ kind: 'sections' });
    } else if (b.kind === 'sections') {
      setMenuTrail([]);
      setQuestionContext('');
      push({ ...GREETING, id: nid(), navigation: true });
    } else if (b.kind === 'compose') {
      setQuestionContext('');
      push({ role: 'assistant', text: 'Опишите свой вопрос. Я помогу разобраться.', navigation: true });
      inputRef.current?.focus();
    } else if (b.kind === 'reply' && questionMenus[b.label]) {
      push({ role: 'user', text: b.label, navigation: true });
      showMenu(b.label, questionMenus[b.label].map((label) => ({
        kind: 'reply', label, text: questionCommands[label] || `${b.label}: ${label}`,
      })), [menuTrail[0], b.label]);
    } else if (b.kind === 'reply' && questionPrompts[b.label]) {
      push({ role: 'user', text: b.label, navigation: true });
      setQuestionContext(b.text || b.label);
      push({ role: 'assistant', text: questionPrompts[b.label], navigation: true });
      inputRef.current?.focus();
    } else if (b.kind === 'reply') {
      setQuestionContext('');
      // Одноразовые ответы (шаг диагностики, согласие) не должны срабатывать
      // повторно со старой карточки.
      if (m?.id) patch(m.id, (item) => ({ ...item, resolved: true, buttons: [] }));
      send(questionCommands[b.text || b.label] || b.text || b.label, undefined, '');
    } else if (b.kind === 'retry') {
      setQuestionContext('');
      send(b.text || lastUserText());
    } else if (chatPreview) push({ role: 'assistant', system: true, text: 'В предпросмотре операции недоступны.' });
    else if (b.kind === 'link') {
      const url = safeChatUrl(b.url);
      if (url) window.open(url, '_blank', 'noopener,noreferrer');
    } else if (b.kind === 'topup') setTopUp({ ...b, sourceId: m?.id });
    else if (b.kind === 'service') setSheet({ ...b, sourceId: m?.id });
    else if (b.kind === 'handoffConfirm') {
      const proposal = m?.proposal || b;
      if (m?.id) patch(m.id, (item) => ({ ...item, resolved: true, buttons: [] }));
      const request = new AbortController();
      turnRequest.current = request;
      setBusy(true);
      doHandoff(proposal, request.signal).finally(() => {
        if (turnRequest.current !== request) return;
        turnRequest.current = null;
        setBusy(false);
      });
    } else if (b.kind === 'handoffDecline') {
      if (m?.id) patch(m.id, (item) => ({ ...item, resolved: true, buttons: [], resolution: 'Передача отменена.' }));
    } else if (b.kind === 'handoff') {
      // Кнопка-предложение от сервера: сначала подтверждение, без автоматического POST.
      if (m?.id) {
        patch(m.id, (item) => ({ ...item, proposal: b, buttons: [
          { kind: 'handoffConfirm', label: 'Передать оператору' },
          { kind: 'handoffDecline', label: 'Не сейчас' },
        ] }));
      }
    }
  };

  const currentChat = () => ({
    id: chatId,
    title: chats.find((chat) => chat.id === chatId)?.title || messages.find((m) => m.role === 'user')?.text.slice(0, 60) || 'Новый чат',
    updated: now(),
    messages: messages.map((m) => ({ ...m, buttons: undefined })),
    persona,
  });
  const visibleChats = chatPreview && messages.length && !chats.some((chat) => chat.id === chatId)
    ? [currentChat(), ...chats] : chats;
  const closeHistory = () => {
    setHistoryOpen(false);
    historyButton.current?.focus({ preventScroll: true });
  };
  const applyConversation = (detail) => {
    const [greeting, ...history] = detail?.messages || [];
    setChatId(detail?.id || null);
    chatIdRef.current = detail?.id || null;
    setGreetingText(greeting?.content || GREETING.text);
    setMessages(history.map((message) => {
      const parsed = message.role === 'assistant' ? parseSavedAnswer(message.content) : { text: message.content, card: null };
      return {
        id: nid(), role: message.role, text: parsed.text, card: parsed.card,
        responseId: message.response_id, conversationId: detail.id,
        feedbackEligible: message.feedback_eligible === true, feedback: message.feedback,
      };
    }));
    setMenuTrail([]);
    setQuestionContext('');
    setPersona('assistant');
    setInput('');
    setProgress(null);
    setBusy(false);
    setTopUp(null);
    setSheet(null);
  };
  const historyAction = async (execute, errorMessage) => {
    if (historyRequest.current || handoffPending.current) return false;
    cancelTurn();
    const request = new AbortController();
    historyRequest.current = request;
    setHistoryBusy(true);
    setHistoryError('');
    try {
      await execute(request.signal);
      return !request.signal.aborted;
    } catch (error) {
      if (!request.signal.aborted && error.name !== 'AbortError') {
        if (error.status === 401) onSessionExpired?.();
        else setHistoryError(errorMessage);
      }
      return false;
    } finally {
      if (historyRequest.current === request) {
        historyRequest.current = null;
        setHistoryBusy(false);
      }
    }
  };
  const openChat = async (id) => {
    if (id && id === chatId) { closeHistory(); return; }
    if (!chatPreview) {
      const opened = await historyAction(async (signal) => {
        const detail = await (id ? getConversation(id, signal) : createConversation(signal));
        if (!signal.aborted) applyConversation(detail);
      }, id ? 'Не удалось открыть диалог.' : 'Не удалось создать диалог.');
      if (opened) closeHistory();
      return;
    }
    if (busy) return;
    const selected = chats.find((chat) => chat.id === id);
    if (messages.length) {
      const current = currentChat();
      setChats((prev) => [current, ...prev.filter((chat) => chat.id !== current.id)]);
    }
    const nextId = selected?.id || nid();
    chatIdRef.current = nextId;
    setChatId(nextId);
    setMenuTrail([]);
    setQuestionContext('');
    setMessages(selected?.messages || []);
    setPersona(selected?.persona || 'assistant');
    setInput('');
    setProgress(null);
    setBusy(false);
    setTopUp(null);
    setSheet(null);
    closeHistory();
  };
  const renameChat = async (id, title) => {
    if (!chatPreview) {
      return historyAction(async (signal) => {
        await renameConversation(id, title, signal);
        if (!signal.aborted) setChats((previous) => previous.map((chat) => chat.id === id ? { ...chat, title } : chat));
      }, 'Не удалось переименовать диалог.');
    }
    setChats(visibleChats.map((chat) => chat.id === id ? { ...chat, title } : chat));
    return true;
  };
  const deleteChat = async (id) => {
    if (!chatPreview) {
      return historyAction(async (signal) => {
        await deleteConversation(id, signal);
        if (signal.aborted) return;
        setChats((previous) => previous.filter((chat) => chat.id !== id));
        if (id === chatId) applyConversation(null);
      }, 'Не удалось удалить диалог.');
    }
    setChats((prev) => prev.filter((chat) => chat.id !== id));
    if (id === chatId) {
      const nextId = nid();
      chatIdRef.current = nextId;
      setChatId(nextId);
      setMenuTrail([]);
      setQuestionContext('');
      setMessages([]);
      setPersona('assistant');
      setInput('');
    }
    return true;
  };

  return (
    <>
      <div className="conv">
        <button className="conv-back" onClick={onBack} aria-label="Назад"><IconBack /></button>
        <div className="conv-av">
          {persona === 'operator' ? <img src={`${process.env.PUBLIC_URL}/operator.jpg`} alt="" />
            : <MotivAvatar />}
        </div>
        <div className="conv-meta">
          <div className="conv-name">{persona === 'operator' ? 'Оператор поддержки' : 'Виртуальный ассистент'}</div>
          <div className="conv-status online">● {persona === 'operator' ? 'Оператор в курсе вашего вопроса' : 'Онлайн'}</div>
        </div>
        <button ref={historyButton} type="button" className="chat-icon-btn chat-history-toggle"
          onClick={() => { setHistoryError(''); setHistoryLoading(!chatPreview); setHistoryOpen(true); }} aria-label="История чатов"
          aria-expanded={historyOpen}>
          <svg width="23" height="23" viewBox="0 0 24 24" fill="none" stroke="currentColor"
            strokeWidth="1.8" strokeLinecap="round" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h16" /></svg>
        </button>
      </div>

      <div ref={chatBody} className="screen-body chat-body" role="log" aria-label="Переписка">
        {[{ ...GREETING, text: greetingText }, ...messages].map((m) => {
          if (m.hidden) return null;
          const isUser = m.role === 'user';
          const bubble = (
            <div className={'msg ' + (isUser ? 'out' : 'in') + (m.error ? ' err' : '')
              + (m.system ? ' sys' : '') + (m.menu ? ' chat-greeting' : '')
              + (m.proposal ? ' proposal' : '') + (m.resolved ? ' resolved' : '')
              + (m.interrupted ? ' interrupted' : '')}>
              {m.text ? <div className="msg-text">{formatText(m.text, !isUser)}</div> : null}
              {m.card ? (
                <div className="kv-card">
                  {m.card.title && <div className="kv-title">{m.card.title}</div>}
                  {m.card.rows.map((r, i) => (
                    <div key={i} className="kv-row"><span>{r.label}</span><b>{r.value}</b></div>
                  ))}
                </div>
              ) : null}
              {m.buttons && m.buttons.length > 0 && (
                <div className="msg-actions-row">
                  {m.buttons.map((b, i) => (
                    <button key={i} className={'msg-action-btn' + (i > 0 ? ' secondary' : '')}
                      disabled={busy || historyBusy} onClick={() => onButton(b, m)}>
                      {b.label}
                    </button>
                  ))}
                </div>
              )}
              {m.resolution && <div className="msg-note">{m.resolution}</div>}
              {m.interrupted && <div className="msg-note">Сохранение ответа не подтверждено.</div>}
              {m.time && <span className="t">{m.time}</span>}
            </div>
          );
          if (isUser) return <React.Fragment key={m.id}>{bubble}</React.Fragment>;
          return (
            <div key={m.id} className="chat-reply">
              {!m.system && <MotivAvatar className="chat-reply-avatar" />}
              <div className="chat-reply-content">
                {bubble}
                {!m.system && !m.error && m.feedbackEligible && m.responseId && (
                  <AnswerFeedback key={m.responseId} conversationId={m.conversationId} responseId={m.responseId}
                    initial={m.feedback} onSessionExpired={onSessionExpired}
                    onSaved={(feedback) => patch(m.id, (item) => ({ ...item, feedback }))} />
                )}
              </div>
            </div>
          );
        })}

        {progress !== null && (
          <div className="chat-reply">
            <MotivAvatar className="chat-reply-avatar" motion="thinking" />
            <div className="chat-reply-content">
              {progress ? <div className="diag-steps" role="status"><Hourglass /><span>{progress}</span></div>
                : <div className="typing" role="status" aria-label="Ожидаем ответ"><span /><span /><span /></div>}
            </div>
          </div>
        )}
      </div>

      <div className="inputbar">
        <input ref={inputRef} aria-label="Сообщение" type="text" value={input} maxLength={2000}
          onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => e.key === 'Enter' && send()} placeholder="Задайте свой вопрос" />
        <VoiceInput active={active} disabled={busy} onDraft={(spoken) => {
          setInput((value) => [value.trimEnd(), spoken].filter(Boolean).join(' ').slice(0, 2000));
          inputRef.current?.focus();
        }} />
        <button className="send-btn" disabled={!input.trim() || busy || historyBusy} onClick={() => send()} aria-label="Отправить">
          <IconSend />
        </button>
      </div>

      {historyOpen && (
        <ChatHistoryPanel chats={visibleChats} currentId={chatId}
          busy={historyBusy || handoffPending.current || (busy && (!chatId || chatPreview))}
          loading={historyLoading} error={historyError}
          onRetry={() => { setHistoryError(''); setHistoryRetry((value) => value + 1); }} onClose={closeHistory}
          onNew={() => openChat(null)} onSelect={openChat} onRename={renameChat} onDelete={deleteChat} />
      )}
      {topUp && <TopUpSheet amount={topUp.amount} onClose={() => setTopUp(null)}
        onDone={(payment) => {
          setTopUp(null);
          const value = Number(payment?.amount_rub);
          const amount = Number.isFinite(value) && value >= 1
            ? new Intl.NumberFormat('ru-RU', { style: 'currency', currency: 'RUB' }).format(value) : '';
          push({ role: 'assistant', system: true,
            text: amount ? `Пополнение баланса на ${amount} подтверждено.` : 'Пополнение баланса подтверждено.' });
          onProfileChanged?.();
          getProfile().then((p) => {
            const balances = (p.billing?.balance || []).map((entry) => Number(entry.sum)).filter(Number.isFinite);
            if (!balances.length) return;
            const total = balances.reduce((sum, item) => sum + item, 0) / 100;
            push({ role: 'assistant', system: true, resolvedNote: true,
              text: `Баланс по данным стенда: ${total.toLocaleString('ru-RU', { minimumFractionDigits: 2, maximumFractionDigits: 2 })} ₽.` });
          }).catch(() => {});
        }} />}
      {sheet && <ServiceSheet button={sheet} onDone={onServiceDone}
        onClose={() => {
          const sourceId = sheet?.sourceId;
          const serviceId = sheet?.service_id;
          setSheet(null);
          // Отмена до подтверждения отзывает доступные кнопки этого действия.
          if (sourceId) patch(sourceId, (m) => ({ ...m, resolved: true,
            buttons: (m.buttons || []).filter((b) => !(b.kind === 'service' && b.service_id === serviceId)) }));
        }}
        onSessionExpired={onSessionExpired} />}
    </>
  );
}
