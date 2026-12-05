import React, { useState, useEffect, useRef, useCallback } from 'react';
import { runAgent } from '../agent';
import { getToken, handoff, withToken } from '../stand';
import { IconBack, IconSend, IconCopy, IconCheck } from '../icons';
import Hourglass from '../components/Hourglass';
import ServiceSheet from '../components/ServiceSheet';
import TopUpSheet from '../components/TopUpSheet';

import ChatHistoryPanel from '../components/ChatHistoryPanel';
import VoiceInput from '../components/VoiceInput';
import { chatPreview } from '../chatPreview';

import { chatSections, questionMenus, questionPrompts, greeting as GREETING } from '../chatMenu';

const now = () => new Date().toLocaleTimeString('ru', { hour: '2-digit', minute: '2-digit' });
let seq = 0;
const nid = () => `${Date.now()}-${seq++}`;

// **жирный** и [текст](https://…) без HTML-инъекций
function renderInline(text, keyBase) {
  const nodes = [];
  const re = /\*\*(.+?)\*\*|`([^`]+)`|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g;
  let last = 0; let m; let i = 0;
  while ((m = re.exec(text)) !== null) {
    if (m.index > last) nodes.push(text.slice(last, m.index));
    if (m[1] !== undefined) nodes.push(<strong key={`${keyBase}-${i}`}>{m[1]}</strong>);
    else if (m[2] !== undefined) nodes.push(<code key={`${keyBase}-${i}`}>{m[2]}</code>);
    else nodes.push(<a key={`${keyBase}-${i}`} href={withToken(m[4])} target="_blank" rel="noopener noreferrer">{m[3]}</a>);
    last = re.lastIndex; i++;
  }
  if (last < text.length) nodes.push(text.slice(last));
  return nodes;
}
const formatText = (t) => String(t || '').split('\n').map((line, i) => <p key={i}>{renderInline(line, i)}</p>);

// Текст сообщения для истории, которую получает агент.
const asHistoryText = (m) => m.text
  || (m.card ? [m.card.title, ...(m.card.rows || []).map((r) => `${r.label}: ${r.value}`)].filter(Boolean).join('\n') : '');

export default function ChatScreen({ active = true, seed, onConsumeSeed, onBack, onProfileChanged }) {
  const [messages, setMessages] = useState([]);
  const [input, setInput] = useState('');
  const [busy, setBusy] = useState(false);
  const [waiting, setWaiting] = useState(false);    // ждём первое событие от агента
  const [persona, setPersona] = useState('assistant');
  const [topUp, setTopUp] = useState(null);         // кнопка пополнения { kind: 'topup', amount }
  const [sheet, setSheet] = useState(null);         // кнопка услуги, для которой открыт диалог подтверждения
  const [copiedId, setCopiedId] = useState(null);
  const [historyOpen, setHistoryOpen] = useState(false);
  const [menuTrail, setMenuTrail] = useState([]);
  const [questionContext, setQuestionContext] = useState('');
  const [chats, setChats] = useState([]);
  const [chatId, setChatId] = useState(nid);
  const historyButton = useRef(null);
  const inputRef = useRef(null);
  const messagesRef = useRef(messages);
  messagesRef.current = messages;
  const endRef = useRef(null);

  useEffect(() => {
    if (!active) return;
    const reduced = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
    endRef.current?.scrollIntoView({ behavior: reduced ? 'auto' : 'smooth', block: 'end' });
  }, [messages, waiting, active]);

  const push = (m) => setMessages((prev) => [...prev, { id: nid(), time: now(), ...m }]);
  const patch = (id, fn) => setMessages((prev) => prev.map((m) => (m.id === id ? fn(m) : m)));

  const doHandoff = async (ev) => {
    const question = ev.question || messagesRef.current.find((m) => m.role === 'user')?.text || '';
    try {
      const r = await handoff({ summary: ev.summary || '', question, checked: ev.checked || null, intent: ev.intent || null });
      setPersona('operator');
      push({ role: 'assistant', system: true, text: `${r.message} Номер обращения: **${r.ticket_id}**.` });
    } catch (e) {
      push({ role: 'assistant', error: true, text: `Не удалось передать оператору: ${e.message}` });
    }
  };

  const send = useCallback(async (raw, topic, context = questionContext) => {
    const text = (raw !== undefined ? raw : input).trim();
    if (!text || busy) return;
    setInput('');
    setQuestionContext('');
    const history = messagesRef.current
      .filter((m) => !m.steps && !m.system && !m.navigation && (m.role === 'user' || m.role === 'assistant'))
      .map((m) => ({ role: m.role, content: asHistoryText(m) }))
      .filter((m) => m.content);
    push({ role: 'user', text });

    if (persona === 'operator') {
      push({ role: 'assistant', system: true, text: 'Чат в тестовом режиме: здесь вам ответил бы оператор.' });
      return;
    }

    setBusy(true);
    setWaiting(true);
    let stepsId = null;
    const closeSteps = () => { if (stepsId) patch(stepsId, (m) => ({ ...m, done: true })); };
    try {
      for await (const ev of runAgent({ message: context ? `${context}. ${text}` : text, topic, history, token: getToken() })) {
        setWaiting(false);
        if (!ev || !ev.type) continue;
        if (ev.type === 'status') {
          if (!stepsId) {
            stepsId = nid();
            setMessages((prev) => [...prev, { id: stepsId, role: 'assistant', steps: [ev.label], time: now() }]);
          } else {
            patch(stepsId, (m) => ({ ...m, steps: [...m.steps, ev.label] }));
          }
        } else if (ev.type === 'message') {
          closeSteps();
          push({ role: 'assistant', text: ev.text, buttons: ev.buttons });
        } else if (ev.type === 'card') {
          closeSteps();
          push({ role: 'assistant', card: { title: ev.title, rows: ev.rows || [] }, buttons: ev.buttons });
        } else if (ev.type === 'handoff') {
          closeSteps();
          await doHandoff(ev);
        } else if (ev.type === 'error') {
          closeSteps();
          push({ role: 'assistant', error: true, text: ev.text });
        }
      }
    } catch (e) {
      push({ role: 'assistant', error: true, text: `Агент недоступен: ${e.message}` });
    } finally {
      closeSteps();
      setWaiting(false);
      setBusy(false);
    }
  }, [input, busy, persona, questionContext]);

  useEffect(() => {
    if (!seed || !active || busy) return;
    onConsumeSeed?.();
    send(seed);
  }, [seed, active, busy, send, onConsumeSeed]);

  const showMenu = (title, buttons, trail) => {
    setMenuTrail(trail);
    setQuestionContext('');
    push({ role: 'assistant', text: title, menu: true, navigation: true,
      buttons: [...buttons, { kind: 'menuBack', label: 'Назад' }, { kind: 'sections', label: 'Все темы' }] });
  };
  const onButton = (b) => {
    if (busy) return;
    if (b.kind === 'section') {
      const section = chatSections.find((item) => item.label === b.label);
      if (!section) return;
      push({ role: 'user', text: b.label, navigation: true });
      showMenu('Что вас интересует?', section.questions.map((label) => ({
          kind: label === 'Описать свой вопрос' ? 'compose' : 'reply',
          label,
          text: label === 'Медленно работает' ? 'Медленно работает интернет' : label,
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
        kind: 'reply', label, text: `${b.label}: ${label}`,
      })), [menuTrail[0], b.label]);
    } else if (b.kind === 'reply' && questionPrompts[b.label]) {
      push({ role: 'user', text: b.label, navigation: true });
      setQuestionContext(b.text || b.label);
      push({ role: 'assistant', text: questionPrompts[b.label], navigation: true });
      inputRef.current?.focus();
    } else if (b.kind === 'reply') {
      setQuestionContext('');
      send(b.text || b.label, undefined, '');
    }
    else if (chatPreview) push({ role: 'assistant', system: true, text: 'В предпросмотре операции на стенде отключены.' });
    else if (b.kind === 'link' && b.url) window.open(withToken(b.url), '_blank', 'noopener');
    else if (b.kind === 'topup') setTopUp(b);
    else if (b.kind === 'service') setSheet(b);
    else if (b.kind === 'handoff') doHandoff(b);
  };

  const onServiceDone = (r) => {
    setSheet(null);
    push({ role: 'assistant', system: true, text: `✅ ${r.message}` });
    onProfileChanged?.();
  };

  const copy = (m) => {
    navigator.clipboard?.writeText(asHistoryText(m)).catch(() => {});
    setCopiedId(m.id);
    setTimeout(() => setCopiedId(null), 1500);
  };

  const currentChat = () => ({
    id: chatId,
    title: chats.find((chat) => chat.id === chatId)?.title || messages.find((m) => m.role === 'user')?.text.slice(0, 60) || 'Новый чат',
    updated: now(),
    messages: messages.filter((m) => !m.steps).map((m) => ({ ...m, buttons: undefined })),
    persona,
  });
  const visibleChats = messages.length && !chats.some((chat) => chat.id === chatId)
    ? [currentChat(), ...chats] : chats;
  const closeHistory = () => {
    setHistoryOpen(false);
    historyButton.current?.focus();
  };
  const openChat = (id) => {
    if (busy) return;
    if (id === chatId) { closeHistory(); return; }
    const selected = chats.find((chat) => chat.id === id);
    if (messages.length) {
      const current = currentChat();
      setChats((prev) => [current, ...prev.filter((chat) => chat.id !== current.id)]);
    }
    setChatId(selected?.id || nid());
    setMenuTrail([]);
    setQuestionContext('');
    setMessages(selected?.messages || []);
    setPersona(selected?.persona || 'assistant');
    setInput('');
    closeHistory();
  };
  const renameChat = (id, title) => {
    setChats(visibleChats.map((chat) => chat.id === id ? { ...chat, title } : chat));
  };
  const deleteChat = (id) => {
    setChats((prev) => prev.filter((chat) => chat.id !== id));
    if (id === chatId) {
      setChatId(nid());
      setMenuTrail([]);
      setQuestionContext('');
      setMessages([]);
      setPersona('assistant');
      setInput('');
    }
  };

  return (
    <>
      <div className="conv">
        <button className="conv-back" onClick={onBack} aria-label="Назад"><IconBack /></button>
        <div className="conv-av">
          <img src={`${process.env.PUBLIC_URL}/${persona === 'operator' ? 'operator.jpg' : 'assistent.jpg'}`} alt="" />
        </div>
        <div className="conv-meta">
          <div className="conv-name">{persona === 'operator' ? 'Оператор поддержки' : 'Виртуальный ассистент'}</div>
          <div className="conv-status online">● {persona === 'operator' ? 'Оператор в курсе вашего вопроса' : 'Онлайн'}</div>
        </div>
        <button ref={historyButton} type="button" className="chat-icon-btn chat-history-toggle"
          onClick={() => setHistoryOpen(true)} aria-label="История чатов" aria-expanded={historyOpen}>
          <svg width="23" height="23" viewBox="0 0 24 24" fill="none" stroke="currentColor"
            strokeWidth="1.8" strokeLinecap="round" aria-hidden="true"><path d="M4 6h16M4 12h16M4 18h16" /></svg>
        </button>
      </div>

      <div className="screen-body chat-body" role="log" aria-label="Переписка">
        {[GREETING, ...messages].map((m) => {
          if (m.steps) {
            return (
              <div key={m.id} className="diag-steps">
                {m.steps.map((label, i) => {
                  const active = !m.done && i === m.steps.length - 1;
                  return (
                    <div key={i} className={'diag-step' + (active ? '' : ' done')}>
                      {active ? <Hourglass /> : <span className="tick">✓</span>}<span>{label}</span>
                    </div>
                  );
                })}
              </div>
            );
          }
          const isUser = m.role === 'user';
          return (
            <React.Fragment key={m.id}>
              <div className={'msg ' + (isUser ? 'out' : 'in') + (m.error ? ' err' : '') + (m.system ? ' sys' : '') + (m.menu ? ' chat-greeting' : '')}>
                {m.card ? (
                  <div className="kv-card">
                    {m.card.title && <div className="kv-title">{m.card.title}</div>}
                    {m.card.rows.map((r, i) => (
                      <div key={i} className="kv-row"><span>{r.label}</span><b>{r.value}</b></div>
                    ))}
                  </div>
                ) : formatText(m.text)}
                {m.buttons && m.buttons.length > 0 && (
                  <div className="msg-actions-row">
                    {m.buttons.map((b, i) => (
                      <button key={i} className={'msg-action-btn' + (i > 0 ? ' secondary' : '')}
                        disabled={busy && b.kind !== 'link'} onClick={() => onButton(b)}>
                        {b.label}
                      </button>
                    ))}
                  </div>
                )}
                {m.time && <span className="t">{m.time}</span>}
              </div>
              {!isUser && !m.system && m !== GREETING && (
                <div className="msg-actions">
                  <button className={'msg-action' + (copiedId === m.id ? ' done' : '')} onClick={() => copy(m)}>
                    {copiedId === m.id ? <IconCheck /> : <IconCopy />}
                    {copiedId === m.id ? 'Скопировано' : 'Копировать'}
                  </button>
                </div>
              )}
            </React.Fragment>
          );
        })}

        {waiting && <div className="typing"><span /><span /><span /></div>}
        <div ref={endRef} />
      </div>

      <div className="inputbar">
        <input ref={inputRef} aria-label="Сообщение" type="text" value={input} onChange={(e) => setInput(e.target.value)}
          onKeyDown={(e) => e.key === 'Enter' && send()} placeholder="Задайте свой вопрос" />
        <VoiceInput active={active} disabled={busy} onDraft={(spoken) => {
          setInput((value) => [value.trimEnd(), spoken].filter(Boolean).join(' '));
          inputRef.current?.focus();
        }} />
        <button className="send-btn" disabled={!input.trim() || busy} onClick={() => send()} aria-label="Отправить">
          <IconSend />
        </button>
      </div>

      {historyOpen && (
        <ChatHistoryPanel chats={visibleChats} currentId={chatId} busy={busy} onClose={closeHistory}
          onNew={() => openChat(null)} onSelect={openChat} onRename={renameChat} onDelete={deleteChat}
          onOperator={() => { closeHistory(); setQuestionContext(''); send('Соедините с оператором', undefined, ''); }} />
      )}
      {topUp && <TopUpSheet amount={topUp.amount} onClose={() => setTopUp(null)}
        onDone={() => { setTopUp(null); push({ role: 'assistant', system: true, text: 'Оплата подтверждена стендом. Проверьте обновлённый баланс или повторите диагностику.' }); onProfileChanged?.(); }} />}
      {sheet && <ServiceSheet button={sheet} onDone={onServiceDone} onClose={() => setSheet(null)} />}
    </>
  );
}
