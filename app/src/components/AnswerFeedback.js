import React, { useEffect, useRef, useState } from 'react';
import { rateResponse } from '../stand';
import './AnswerFeedback.css';

const reasons = [
  ['incorrect', 'Ошибка в ответе'], ['irrelevant', 'Не по вопросу'],
  ['unclear', 'Непонятно'], ['other', 'Другое'],
];

function Thumb({ down }) {
  return <svg width="18" height="18" viewBox="0 0 24 24" fill="none" stroke="currentColor"
    strokeWidth="1.6" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true"
    style={down ? { transform: 'rotate(180deg)' } : undefined}>
    <path d="M7 10h-4v11h4m0-11 5-8c2 0 3 1 2.5 3L14 9h5a2 2 0 0 1 2 2.5l-2 8A2 2 0 0 1 17 21H7V10Z" />
  </svg>;
}

export default function AnswerFeedback({ conversationId, responseId, initial, onSaved }) {
  const [saved, setSaved] = useState(initial || null);
  const [editing, setEditing] = useState(false);
  const [reason, setReason] = useState(initial?.reason || null);
  const [comment, setComment] = useState(initial?.comment || '');
  const [pending, setPending] = useState(false);
  const [selected, setSelected] = useState(initial?.rating || null);
  const request = useRef(null);
  useEffect(() => () => request.current?.abort(), []);

  async function save(rating, details = false) {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setSelected(rating);
    setPending(true);
    if (!details) setEditing(rating === 'dislike');
    if (rating === 'like') { setReason(null); setComment(''); }
    try {
      const result = await rateResponse(conversationId, responseId, {
        rating, reason: details ? reason : null, comment: details ? comment : '',
      }, controller.signal);
      if (controller.signal.aborted) return;
      setSaved(result);
      onSaved?.(result);
      if (details) setEditing(false);
    } catch {
      // Keep the selected icon and any draft comment available after a failed save.
    } finally {
      if (!controller.signal.aborted) setPending(false);
      if (request.current === controller) request.current = null;
    }
  }

  return <div className="answer-feedback" aria-label="Оценка ответа">
    <div className="answer-feedback-votes">
      <button type="button" title="Хороший ответ" aria-label="Хороший ответ"
        aria-pressed={selected === 'like'} disabled={pending}
        onClick={() => { if (selected !== 'like' || saved?.rating !== 'like') save('like'); }}><Thumb /></button>
      <button type="button" title="Плохой ответ" aria-label="Плохой ответ"
        aria-pressed={selected === 'dislike'} disabled={pending}
        onClick={() => selected === 'dislike' && saved?.rating === 'dislike'
          ? setEditing(!editing)
          : save('dislike')}><Thumb down /></button>
      <span className="answer-feedback-status" role="status">{pending ? 'Сохраняю…' : saved?.rating === selected && selected ? 'Спасибо за оценку' : ''}</span>
    </div>
    {editing && <form className="answer-feedback-details" onSubmit={(e) => { e.preventDefault(); save('dislike', true); }}>
      <span>Что улучшить? Необязательно</span>
      <div className="answer-feedback-reasons">{reasons.map(([key, label]) =>
        <button key={key} type="button" disabled={pending} aria-pressed={reason === key}
          onClick={() => setReason(reason === key ? null : key)}>{label}</button>)}</div>
      <textarea aria-label="Комментарий к ответу" placeholder="Расскажите, что было не так. Без паролей и кодов из SMS."
        maxLength={2048} rows={3} value={comment} disabled={pending} onChange={(e) => setComment(e.target.value)} />
      <div className="answer-feedback-footer"><button type="submit" disabled={pending}>Отправить</button>
        <button type="button" disabled={pending} onClick={() => setEditing(false)}>Закрыть</button></div>
    </form>}
  </div>;
}
