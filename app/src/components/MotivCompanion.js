import React, { useEffect, useRef, useState } from 'react';
import './MotivCompanion.css';

const phrases = [
  'Помогу разобраться со связью. Нажмите на меня!',
  'Есть вопрос по тарифу или списаниям? Давайте посмотрим.',
  'Не работает интернет? Откроем чат поддержки.',
];

export function MotivAvatar({ className = '', motion = '' }) {
  return (
    <span className={`motiv-avatar ${className}`} aria-hidden="true">
      <span className={`companion-motion ${motion}`}>
        <svg viewBox="0 0 240 240" focusable="false">
          <g fill="white">
            <path d="M37 103H68L58 84L86 69L104 100Q119 123 103 145L86 169L58 153L68 136H37Z" />
            <path d="M97 63L123 48L137 74L149 39L177 54L164 83H183V115H148Q128 115 117 98Z" />
            <path d="M149 125H183V157H165L178 184L150 201L136 175L123 196L96 181L116 145Q127 125 149 125Z" />
          </g>
        </svg>
      </span>
    </span>
  );
}

export default function MotivCompanion({ inChat, onOpenChat, hidden, onHide }) {
  const [position, setPosition] = useState(null);
  const [phrase, setPhrase] = useState(0);
  const [bubble, setBubble] = useState(true);
  const [spinning, setSpinning] = useState(false);
  const [dragging, setDragging] = useState(false);
  const node = useRef(null);
  const drag = useRef(null);
  const moved = useRef(false);
  const spinTimer = useRef(null);

  useEffect(() => {
    if (!hidden) { setPosition(null); setBubble(true); }
  }, [hidden]);

  useEffect(() => {
    if (hidden || inChat) return undefined;
    const timer = setInterval(() => {
      setPhrase((value) => (value + 1) % phrases.length);
      setBubble(true);
    }, 14000);
    return () => clearInterval(timer);
  }, [hidden, inChat]);

  useEffect(() => {
    if (!bubble) return undefined;
    const timer = setTimeout(() => setBubble(false), 7000);
    return () => clearTimeout(timer);
  }, [bubble, phrase]);

  useEffect(() => () => clearTimeout(spinTimer.current), []);

  const clamp = (x, y) => {
    const parent = node.current?.offsetParent;
    return {
      x: Math.max(8, Math.min(x, Math.max(8, (parent?.clientWidth || 360) - 92))),
      y: Math.max(160, Math.min(y, Math.max(160, (parent?.clientHeight || 700) - 170))),
    };
  };

  useEffect(() => {
    const parent = node.current?.offsetParent;
    if (!parent || !window.ResizeObserver) return undefined;
    const observer = new ResizeObserver(() => {
      setPosition((value) => value ? clamp(value.x, value.y) : value);
    });
    observer.observe(parent);
    return () => observer.disconnect();
  }, [hidden, inChat]);

  function open() {
    if (moved.current) { moved.current = false; return; }
    setSpinning(false);
    requestAnimationFrame(() => setSpinning(true));
    clearTimeout(spinTimer.current);
    spinTimer.current = setTimeout(() => setSpinning(false), 650);
    setBubble(false);
    onOpenChat();
  }

  function startDrag(event) {
    if (event.button !== 0) return;
    const box = node.current;
    moved.current = false;
    drag.current = {
      pointer: event.pointerId, startX: event.clientX, startY: event.clientY,
      x: box.offsetLeft, y: box.offsetTop,
    };
    event.currentTarget.setPointerCapture(event.pointerId);
  }

  function moveDrag(event) {
    const origin = drag.current;
    if (!origin || origin.pointer !== event.pointerId) return;
    const dx = event.clientX - origin.startX;
    const dy = event.clientY - origin.startY;
    if (!moved.current && Math.hypot(dx, dy) < 6) return;
    moved.current = true;
    setDragging(true);
    setBubble(false);
    setPosition(clamp(origin.x + dx, origin.y + dy));
  }

  function endDrag(event) {
    if (drag.current?.pointer !== event.pointerId) return;
    drag.current = null;
    setDragging(false);
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
  }

  if (inChat) return null;

  return (
    <div ref={node} className={'motiv-companion' + (dragging ? ' dragging' : '') + (position?.x < 150 ? ' near-left' : '')}
      data-hidden={hidden} aria-hidden={hidden || undefined}
      style={position ? { left: position.x, top: position.y, right: 'auto', bottom: 'auto' } : undefined}>
      {bubble && <div className="companion-bubble">{phrases[phrase]}</div>}
      <button type="button" className="companion-hide" aria-label="Скрыть помощника"
        disabled={hidden} onClick={onHide}>×</button>
      <button type="button" className="companion-button" disabled={hidden} aria-label="Открыть чат с помощником МОТИВ"
        title="Нажмите, чтобы открыть чат. Перетащите, чтобы переместить."
        onPointerDown={startDrag} onPointerMove={moveDrag} onPointerUp={endDrag}
        onPointerCancel={(event) => { moved.current = true; endDrag(event); }} onClick={open}>
        <MotivAvatar motion={spinning ? 'clicked' : 'floating'} />
        <span className="companion-online" aria-hidden="true" />
      </button>
    </div>
  );
}
