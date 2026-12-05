import React, { useEffect, useRef, useState } from 'react';
import useDialogFocus from '../useDialogFocus';

export default function ChatHistoryPanel({
  chats, currentId, busy, loading, error,
  onClose, onNew, onSelect, onRename, onDelete, onRetry,
}) {
  const [menu, setMenu] = useState(null);
  const [rename, setRename] = useState(null);
  const [deleting, setDeleting] = useState(null);
  const closeRef = useRef(null);
  const closeTimer = useRef(null);
  const [closing, setClosing] = useState(false);
  const panelRef = useDialogFocus(onClose);
  useEffect(() => { closeRef.current?.focus({ preventScroll: true }); }, []);
  useEffect(() => () => clearTimeout(closeTimer.current), []);
  const close = () => {
    if (closing) return;
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) {
      onClose();
      return;
    }
    setClosing(true);
    closeTimer.current = setTimeout(onClose, 180);
  };

  return (
    <div className={'chat-history-overlay' + (closing ? ' is-closing' : '')} onKeyDown={(event) => {
      if (event.key === 'Escape') close();
    }}>
      <button className="chat-history-shade" type="button" aria-label="Закрыть историю" onClick={close} tabIndex={-1} />
      <aside className="chat-history" id="history-panel" role="dialog" aria-modal="true"
        aria-labelledby="history-title" ref={panelRef} tabIndex={-1}>
        <div className="chat-history-header">
          <h2 id="history-title">История чатов</h2>
          <button ref={closeRef} type="button" className="chat-icon-btn" onClick={close}
            aria-label="Закрыть историю">×</button>
        </div>
        {loading && <p className="chat-history-note" role="status">Загружаем историю…</p>}
        {error && <>
          <p className="form-err" role="alert">{error}</p>
          <button type="button" className="sheet-row" disabled={busy || loading} onClick={onRetry}>Обновить список</button>
        </>}
        {!loading && !error && chats.length === 0 && <p className="chat-history-note">Здесь появятся ваши диалоги.</p>}
        <ul className="chat-history-list">
          {chats.map((chat) => (
            <li className="chat-history-entry" key={chat.id}>
              <div className="chat-history-row">
                <button className="chat-history-select" type="button" aria-current={chat.id === currentId ? 'true' : undefined}
                  disabled={busy} onClick={() => onSelect(chat.id)}>
                  <span>{chat.title}</span><small>{chat.updated}</small>
                </button>
                <button className="chat-icon-btn" type="button" disabled={busy}
                  aria-label={`Действия: ${chat.title}`} aria-expanded={menu === chat.id}
                  onClick={() => { setMenu(menu === chat.id ? null : chat.id); setRename(null); setDeleting(null); }}>⋯</button>
              </div>
              {menu === chat.id && (
                <div className="chat-history-menu">
                  <button type="button" disabled={busy} onClick={() => {
                    setRename({ id: chat.id, title: chat.title }); setMenu(null);
                  }}>Переименовать</button>
                  <button type="button" disabled={busy} className="chat-history-danger"
                    onClick={() => { setDeleting(chat.id); setMenu(null); }}>Удалить чат</button>
                </div>
              )}
              {rename?.id === chat.id && (
                <form className="chat-history-editor" onSubmit={async (event) => {
                  event.preventDefault();
                  if (rename.title.trim() && await onRename(chat.id, rename.title.trim())) setRename(null);
                }}>
                  <input aria-label="Название чата" maxLength={70} value={rename.title} autoFocus
                    onChange={(event) => setRename({ id: chat.id, title: event.target.value })} />
                  <button type="submit" disabled={busy || !rename.title.trim()}>Сохранить</button>
                  <button type="button" onClick={() => setRename(null)}>Отмена</button>
                </form>
              )}
              {deleting === chat.id && (
                <div className="chat-history-editor">
                  <span>Удалить этот диалог?</span>
                  <button type="button" disabled={busy} className="chat-history-danger"
                    onClick={async () => { if (await onDelete(chat.id)) setDeleting(null); }}>Удалить</button>
                  <button type="button" onClick={() => setDeleting(null)}>Отмена</button>
                </div>
              )}
            </li>
          ))}
        </ul>
        <button type="button" className="msg-action-btn chat-history-new" disabled={busy} onClick={onNew}>Новый чат</button>
      </aside>
    </div>
  );
}
