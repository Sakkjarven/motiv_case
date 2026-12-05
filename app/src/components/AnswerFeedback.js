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

export default function AnswerFeedback({ conversationId, responseId, initial, onSaved, onSessionExpired }) {
  const [saved, setSaved] = useState(initial || null);
  const [editing, setEditing] = useState(false);
  const [reason, setReason] = useState(initial?.reason || null);
  const [comment, setComment] = useState(initial?.comment || '');
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const request = useRef(null);
  useEffect(() => () => request.current?.abort(), []);

  async function save(rating, details = false) {
    if (request.current) return;
    const controller = new AbortController();
    request.current = controller;
    setPending(true); setError('');
    try {
      const result = await rateResponse(conversationId, responseId, {
        rating, reason: details ? reason : null, comment: details ? comment : '',
      }, controller.signal);
      if (controller.signal.aborted) return;
      setSaved(result); onSaved?.(result);
      setEditing(rating === 'dislike' && !details);
      if (rating === 'like') { setReason(null); setComment(''); }
    } catch (e) {
      if (controller.signal.aborted || e.name === 'AbortError') return;
      if (e.status === 401) onSessionExpired?.();
      else setError('Оценка не сохранилась. Попробуйте ещё раз.');
    } finally {
      if (!controller.signal.aborted) setPending(false);
      if (request.current === controller) request.current = null;
    }
  }

  return <div className="answer-feedback" aria-label="Оценка ответа">
    <div className="answer-feedback-votes">
      <button type="button" title="Хороший ответ" aria-label="Хороший ответ"
        aria-pressed={saved?.rating === 'like'} disabled={pending}
        onClick={() => { if (saved?.rating !== 'like') save('like'); }}><Thumb /></button>
      <button type="button" title="Плохой ответ" aria-label="Плохой ответ"
        aria-pressed={saved?.rating === 'dislike'} disabled={pending}
        onClick={() => saved?.rating === 'dislike' ? setEditing(!editing) : save('dislike')}><Thumb down /></button>
      <span className="answer-feedback-status" role="status">{pending ? 'Сохраняю…' : saved ? 'Спасибо за оценку' : ''}</span>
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
    {error && <span className="form-err" role="alert">{error}</span>}
  </div>;
}
