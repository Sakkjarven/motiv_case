import React, { useState, useEffect, useCallback, useRef } from 'react';
import StatusBar from './components/StatusBar';
import TabBar from './components/TabBar';
import AccountMenu from './components/AccountMenu';
import TopUpSheet from './components/TopUpSheet';
import HomeScreen from './screens/HomeScreen';
import SupportScreen from './screens/SupportScreen';
import ChatScreen from './screens/ChatScreen';
import LoginScreen from './screens/LoginScreen';
import ProfileDetailsScreen from './screens/ProfileDetailsScreen';
import MotivCompanion from './components/MotivCompanion';
import { getProfile, restoreSession } from './stand';
import { proactiveHint } from './agent';
import { chatPreview, previewProfile } from './chatPreview';

// Макет приложения Мотива: Главная (данные со стенда), Поддержка, чат с агентом.
export default function App() {
  const [authed, setAuthed] = useState(false);
  const [restoring, setRestoring] = useState(!chatPreview);
  const [sessionError, setSessionError] = useState('');
  const [previewSubscriber, setPreviewSubscriber] = useState(null);
  const [screen, setScreen] = useState('home');
  const [prev, setPrev] = useState('home');
  const [seed, setSeed] = useState(null);
  const [profile, setProfile] = useState(null);
  const [profileError, setProfileError] = useState('');
  const [hint, setHint] = useState(null);
  const [menu, setMenu] = useState(false);
  const [topUp, setTopUp] = useState(false);
  const [chatStarted, setChatStarted] = useState(false);
  const [assistantBusy, setAssistantBusy] = useState(false);
  const [companionHidden, setCompanionHidden] = useState(false);
  const profileRequest = useRef(null);

  const clearAccount = useCallback(() => {
    profileRequest.current?.abort();
    setAuthed(false);
    setProfile(null);
    setHint(null);
    setScreen('home');
    setChatStarted(false);
    setSeed(null);
    setMenu(false);
    setTopUp(false);
  }, []);

  useEffect(() => {
    if (chatPreview) return;
    let active = true;
    restoreSession()
      .then((session) => { if (active) setAuthed(Boolean(session)); })
      .catch((error) => { if (active) setSessionError(error.message); })
      .finally(() => { if (active) setRestoring(false); });
    return () => { active = false; };
  }, []);

  const loadProfile = useCallback(() => {
    setProfileError('');
    if (chatPreview) {
      const sample = previewProfile(previewSubscriber);
      setProfile(sample);
      return Promise.resolve(sample);
    }
    profileRequest.current?.abort();
    const request = new AbortController();
    profileRequest.current = request;
    return getProfile(request.signal)
      .then((p) => {
        if (request.signal.aborted) return null;
        setProfile(p);
        return p;
      })
      .catch((e) => {
        if (request.signal.aborted || e.name === 'AbortError') return null;
        if (e.status === 401) { clearAccount(); return null; }
        setProfileError(e.message);
        return null;
      })
      .finally(() => {
        if (profileRequest.current === request) profileRequest.current = null;
      });
  }, [clearAccount, previewSubscriber]);

  useEffect(() => {
    if (!authed) return;
    setProfile(null);
    setHint(null);
    const request = new AbortController();
    loadProfile().then((p) => {
      if (p && !chatPreview && !request.signal.aborted) {
        proactiveHint({ signal: request.signal }).then((value) => {
          if (!request.signal.aborted) setHint(value);
        });
      }
    });
    return () => {
      request.abort();
      profileRequest.current?.abort();
    };
  }, [authed, loadProfile]);

  // Вернулись со страницы оплаты (или из «телефона абонента») — подтягиваем свежий профиль.
  useEffect(() => {
    if (!authed) return undefined;
    const onVisible = () => { if (document.visibilityState === 'visible') loadProfile(); };
    document.addEventListener('visibilitychange', onVisible);
    window.addEventListener('focus', onVisible);
    return () => { document.removeEventListener('visibilitychange', onVisible); window.removeEventListener('focus', onVisible); };
  }, [authed, loadProfile]);

  const goChat = (text = null, from = 'home') => {
    setSeed(text);
    setPrev(from);
    setChatStarted(true);
    setScreen('chat');
    window.history.pushState({ screen: 'chat' }, '');
  };
  const consumeSeed = useCallback(() => setSeed(null), []);

  useEffect(() => {
    if (screen !== 'chat') return undefined;
    const onPop = () => setScreen(prev);
    window.addEventListener('popstate', onPop);
    return () => window.removeEventListener('popstate', onPop);
  }, [screen, prev]);

  return (
    <div className="stage">
      <div className="frame">
        <div className="screen">
          <StatusBar />
          {restoring && <div className="screen-body"><p className="version" role="status">Проверяем сессию…</p></div>}
          {!restoring && !authed && <LoginScreen sessionError={sessionError} onLogin={(msisdn) => {
            if (chatPreview) setPreviewSubscriber(msisdn);
            setSessionError('');
            setScreen('home'); setAuthed(true);
          }} />}
          {authed && chatPreview && <div className="app-preview-note">Предпросмотр · тестовые данные</div>}

          {authed && screen === 'home' && (
            <>
              <HomeScreen profile={profile} error={profileError} hint={hint}
                onHint={(h) => goChat(h.message || null, 'home')} onOpenMenu={() => setMenu(true)}
                onTopUp={() => setTopUp(true)} onOpenTariff={() => setScreen('tariff')}
                companionHidden={companionHidden} onShowCompanion={() => setCompanionHidden(false)} />
            </>
          )}
          {authed && screen === 'support' && (
            <>
              <SupportScreen onOpenChat={() => goChat(null, 'support')} />
            </>
          )}
          {authed && (screen === 'tariff' || screen === 'charges') && (
            <ProfileDetailsScreen section={screen} profile={profile} error={profileError}
              onRetry={loadProfile} onAsk={() => goChat(screen === 'tariff' ? 'Какой у меня тариф?' : 'Почему списались деньги?', screen)} />
          )}
          {authed && chatStarted && (
            <div className="chat-page" hidden={screen !== 'chat'}>
              <ChatScreen active={screen === 'chat'} seed={seed}
                onConsumeSeed={consumeSeed} onBack={() => window.history.back()} onProfileChanged={loadProfile}
                onSessionExpired={clearAccount} onBusyChange={setAssistantBusy} />
            </div>
          )}
          {authed && screen !== 'chat' && <TabBar active={screen} onNavigate={setScreen} />}
          {authed && !menu && !topUp && (
            <MotivCompanion inChat={screen === 'chat'} busy={assistantBusy && screen === 'chat'}
              hidden={companionHidden} onHide={() => setCompanionHidden(true)}
              onOpenChat={() => goChat(null, screen)} />
          )}
          {topUp && (chatPreview ? (
            <div className="sheet-backdrop" onClick={() => setTopUp(false)}>
              <div className="sheet" onClick={(event) => event.stopPropagation()}>
                <div className="sheet-tt">Пополнение баланса</div>
                <p className="sheet-note">Оплата доступна при подключении стенда.</p>
                <button className="sheet-row muted" onClick={() => setTopUp(false)}>Закрыть</button>
              </div>
            </div>
          ) : <TopUpSheet onClose={() => setTopUp(false)} onDone={() => { setTopUp(false); loadProfile(); }} />)}
          {menu && <AccountMenu preview={chatPreview} onClose={() => setMenu(false)} onChanged={loadProfile} onLogout={clearAccount} />}
        </div>
      </div>
    </div>
  );
}
