const RAW_URL = window.MOTIV_STAND_URL ?? process.env.REACT_APP_STAND_URL;
export const STAND_URL = (RAW_URL === undefined ? 'http://localhost:8080' : RAW_URL).replace(/\/$/, '');
export const AGENT_URL = process.env.REACT_APP_AGENT_URL || '/api/chat';
const AGENT_BASE = AGENT_URL.replace(/\/chat\/?$/, '');
const LEGACY_SESSION_KEY = 'motiv_stand_session';

export class StandError extends Error {
  constructor(status, body) {
    const message = body?.message || (typeof body?.detail === 'string' && body.detail) || ('Ошибка сервиса (' + status + ')');
    super(typeof message === 'string' && /стенд|хакатон|enigma/i.test(message)
      ? 'Не удалось выполнить запрос. Попробуйте позже.' : message);
    this.status = status;
    this.code = body?.code;
    this.body = body || {};
  }
}

let session = null;
let sessionVersion = 0;
let refreshing = null;

function checkSessionVersion(version) {
  if (version !== sessionVersion) throw new DOMException('Сессия изменилась', 'AbortError');
}

function rememberAccess(payload, version) {
  checkSessionVersion(version);
  if (typeof payload?.access_token !== 'string' || !payload.access_token) {
    throw new StandError(502, { message: 'Не удалось получить сессию абонента' });
  }
  session = { access_token: payload.access_token };
  return session;
}

function consumeWebViewToken() {
  const url = new URL(window.location.href);
  const token = url.searchParams.get('token');
  if (url.searchParams.has('token')) {
    url.searchParams.delete('token');
    window.history.replaceState(window.history.state, '', url.pathname + url.search + url.hash);
  }
  try {
    window.sessionStorage.removeItem(LEGACY_SESSION_KEY);
  } catch {
    // Браузер может блокировать доступ к хранилищу.
  }
  return token;
}

async function apiRequest(path, { method = 'GET', body, signal } = {}) {
  const response = await fetch(AGENT_BASE + path, {
    method,
    credentials: 'include',
    headers: body === undefined ? undefined : { 'Content-Type': 'application/json' },
    body: body === undefined ? undefined : JSON.stringify(body),
    signal,
  });
  const result = await response.json().catch(() => null);
  if (!response.ok) throw new StandError(response.status, result);
  return result;
}

export const getToken = () => session?.access_token || null;

export async function restoreSession() {
  const token = consumeWebViewToken();
  const version = sessionVersion;
  if (token) {
    return rememberAccess(await apiRequest('/session/bootstrap', {
      method: 'POST', body: { access_token: token },
    }), version);
  }

  try {
    return rememberAccess(await apiRequest('/session'), version);
  } catch (error) {
    if (error.status !== 401) throw error;
    checkSessionVersion(version);
    try {
      return await refreshSession();
    } catch (refreshError) {
      if (refreshError.status === 401) return null;
      throw refreshError;
    }
  }
}

export async function login(username, password) {
  const version = ++sessionVersion;
  session = null;
  const payload = await apiRequest('/session/login', { method: 'POST', body: { username, password } });
  return rememberAccess(payload, version);
}

export async function logout() {
  const version = ++sessionVersion;
  try {
    await apiRequest('/session/logout', { method: 'POST' });
  } catch (error) {
    if (error.status !== 401) throw error;
  }
  checkSessionVersion(version);
  session = null;
}

export function refreshSession() {
  const version = sessionVersion;
  if (refreshing?.version === version) return refreshing.promise;
  const promise = apiRequest('/session/refresh', { method: 'POST' })
    .then((payload) => rememberAccess(payload, version))
    .finally(() => {
      if (refreshing?.promise === promise) refreshing = null;
    });
  refreshing = { version, promise };
  return promise;
}

async function conversationRequest(path, options) {
  const version = sessionVersion;
  try {
    const payload = await apiRequest(path, options);
    checkSessionVersion(version);
    return payload;
  } catch (error) {
    if (error.status !== 401 || options?.signal?.aborted) throw error;
    checkSessionVersion(version);
    await refreshSession();
    checkSessionVersion(version);
    const payload = await apiRequest(path, options);
    checkSessionVersion(version);
    return payload;
  }
}

export const listConversations = (signal) => conversationRequest('/conversations', { signal });
export const createConversation = (signal) => conversationRequest('/conversations', {
  method: 'POST', body: {}, signal,
});
export const getConversation = (id, signal) =>
  conversationRequest('/conversations/' + encodeURIComponent(id), { signal });
export const renameConversation = (id, title, signal) =>
  conversationRequest('/conversations/' + encodeURIComponent(id), { method: 'PATCH', body: { title }, signal });
export const deleteConversation = (id, signal) =>
  conversationRequest('/conversations/' + encodeURIComponent(id), { method: 'DELETE', signal });
export const rateResponse = (conversationId, responseId, feedback, signal) =>
  conversationRequest('/conversations/' + encodeURIComponent(conversationId)
    + '/responses/' + encodeURIComponent(responseId) + '/feedback', {
    method: 'POST', body: feedback, signal,
  });
// V2: подтверждение предложенной передачи оператору по action_id.
export const confirmHandoff = (conversationId, actionId, signal) =>
  conversationRequest('/conversations/' + encodeURIComponent(conversationId) + '/handoff', {
    method: 'POST', body: { action_id: actionId }, signal,
  });

async function call(path, { method = 'GET', body, query, signal } = {}, retried = false) {
  const version = sessionVersion;
  const accessToken = getToken();
  if (!accessToken) throw new StandError(401, { message: 'Нужно войти' });
  const qs = query ? '?' + new URLSearchParams(query).toString() : '';
  const response = await fetch(STAND_URL + path + qs, {
    method,
    headers: { Authorization: 'Bearer ' + accessToken, ...(body ? { 'Content-Type': 'application/json' } : {}) },
    body: body ? JSON.stringify(body) : undefined,
    signal,
  });
  const result = await response.json().catch(() => null);
  checkSessionVersion(version);
  if (response.status === 401 && result?.code === 10121 && !retried && !signal?.aborted) {
    if (getToken() === accessToken) await refreshSession();
    checkSessionVersion(version);
    return call(path, { method, body, query, signal }, true);
  }
  if (!response.ok) throw new StandError(response.status, result);
  return result;
}

// Действия пользователя на стенде.
export const getProfile = (signal) => call('/profile', { signal });
export const searchKb = (q, limit = 5) => call('/kb/search', { query: { q, limit } });
export const checkService = (serviceId, action) =>
  call('/services/check', { method: 'POST', body: { service_id: serviceId, action } });
export const confirmService = (queryId, code) =>
  call('/services/confirm', { method: 'POST', body: { query_id: queryId, verify_code: code } });
export const handoff = (payload, signal) => call('/handoff', { method: 'POST', body: payload, signal });
export const resetSubscriber = () => call('/reset', { method: 'POST' });
export const createPaymentLink = (amount) => call('/payment/link', { method: 'POST', body: { amount } });
export const getPaymentStatus = (id) => call('/payment/' + encodeURIComponent(id));

function standOrigin() {
  return new URL(STAND_URL || window.location.origin, window.location.origin).origin;
}

// Только официальная ссылка из ответа на создание платежа получает токен.
export function paymentUrl(url) {
  try {
    const page = new URL(url, standOrigin());
    const token = getToken();
    if (!token || page.origin !== standOrigin() || !/^\/pay\/[A-Za-z0-9_-]+\/?$/.test(page.pathname)
      || page.username || page.password || page.search || page.hash) return null;
    page.hash = 'token=' + encodeURIComponent(token);
    return page.href;
  } catch {
    return null;
  }
}

export function safeChatUrl(url) {
  try {
    const page = new URL(url);
    if (page.href === 'https://whitelist.motivtelecom.ru/') return page.href;
    const official = ['motivtelecom.ru', 'www.motivtelecom.ru'].includes(page.hostname);
    if (!official || page.protocol !== 'https:' || page.port || page.username || page.password
      || /[?&#](?:access_)?token=/i.test(page.href)) return null;
    return page.href;
  } catch {
    return null;
  }
}

// SMS открывает абонент на странице телефона стенда.
export function phoneUrl() {
  const token = getToken();
  return token ? standOrigin() + '/phone#token=' + encodeURIComponent(token) : null;
}
