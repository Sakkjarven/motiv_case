import { chatPreview, previewEvents } from './chatPreview';
import { AGENT_URL, StandError, getToken, refreshSession } from './stand';
import { chatRequestBody } from './dialogContract';

export async function* runAgent(ctx) {
  if (chatPreview) {
    yield* previewEvents(ctx);
    return;
  }
  yield* remoteAgent(ctx);
}

export async function proactiveHint({ signal } = {}) {
  try {
    const response = await fetch(AGENT_URL.replace(/\/$/, '') + '/proactive', {
      method: 'POST',
      credentials: 'include',
      headers: { 'Content-Type': 'application/json', Authorization: 'Bearer ' + getToken() },
      body: '{}',
      signal,
    });
    if (response.ok) return await response.json();
  } catch {
    // Необязательная подсказка на главном экране.
  }
  return null;
}

async function* remoteAgent({ message, topic, conversationId, requestId, actionId, signal }) {
  const request = () => fetch(AGENT_URL, {
    method: 'POST',
    credentials: 'include',
    headers: {
      'Content-Type': 'application/json',
      Accept: 'text/event-stream, application/json',
      ...(!conversationId && getToken() ? { Authorization: 'Bearer ' + getToken() } : {}),
    },
    body: JSON.stringify(chatRequestBody({
      message, topic, conversationId, requestId, actionId,
    })),
    signal,
  });

  let response = await request();
  if (response.status === 401 && !signal?.aborted) {
    await refreshSession();
    if (!signal?.aborted) response = await request();
  }
  if (!response.ok) throw new StandError(response.status, await response.json().catch(() => null));

  const contentType = response.headers.get('content-type') || '';
  if (!contentType.includes('text/event-stream') || !response.body) {
    const data = await response.json();
    yield* data.events || [];
    return;
  }

  const reader = response.body.getReader();
  const decoder = new TextDecoder();
  let buffer = '';
  try {
    for (;;) {
      const { value, done } = await reader.read();
      if (done) break;
      buffer += decoder.decode(value, { stream: true });
      const frames = buffer.split(/\r?\n\r?\n/);
      buffer = frames.pop();
      for (const frame of frames) {
        const data = frame.split(/\r?\n/).filter((line) => line.startsWith('data:'))
          .map((line) => line.slice(5).trimStart()).join('\n');
        if (data === '[DONE]') return;
        if (data) yield JSON.parse(data);
      }
    }
  } finally {
    await reader.cancel().catch(() => {});
    reader.releaseLock();
  }
}
