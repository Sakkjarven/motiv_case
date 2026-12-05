import React, { useState, useEffect, useCallback } from 'react';
import StatusBar from './components/StatusBar';
import TabBar from './components/TabBar';
import AccountMenu from './components/AccountMenu';
import TopUpSheet from './components/TopUpSheet';
import HomeScreen from './screens/HomeScreen';
import SupportScreen from './screens/SupportScreen';
import ChatScreen from './screens/ChatScreen';
import LoginScreen from './screens/LoginScreen';
import ProfileDetailsScreen from './screens/ProfileDetailsScreen';
import { getSession, getProfile, getToken } from './stand';
import { proactiveHint } from './agent';
import { chatPreview, previewProfile } from './chatPreview';

// Макет приложения Мотива: Главная (данные со стенда), Поддержка, чат с агентом.
export default function App() {
  const [authed, setAuthed] = useState(() => !chatPreview && !!getSession());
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

  const loadProfile = useCallback(() => {
    setProfileError('');
    if (chatPreview) {
      const sample = previewProfile(previewSubscriber);
      setProfile(sample);
      return Promise.resolve(sample);
    }
    return getProfile()
      .then((p) => { setProfile(p); return p; })
      .catch((e) => {
        if (e.status === 401) { setAuthed(false); return null; }
        setProfileError(e.message);
        return null;
      });
  }, [previewSubscriber]);

  useEffect(() => {
    if (!authed) return;
    setProfile(null);
    setHint(null);
    loadProfile().then((p) => {
      if (p && !chatPreview) proactiveHint({ profile: p, token: getToken() }).then(setHint).catch(() => {});
    });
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
  const logout = () => { setAuthed(false); setProfile(null); setScreen('home'); setChatStarted(false); setSeed(null); };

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
          {!authed && <LoginScreen onLogin={(msisdn) => {
            if (chatPreview) setPreviewSubscriber(msisdn);
            setScreen('home'); setAuthed(true);
          }} />}
          {authed && chatPreview && <div className="app-preview-note">Предпросмотр · тестовые данные</div>}

          {authed && screen === 'home' && (
            <>
              <HomeScreen profile={profile} error={profileError} hint={hint}
                onHint={(h) => goChat(h.message || null, 'home')} onOpenMenu={() => setMenu(true)}
                onTopUp={() => setTopUp(true)} onOpenTariff={() => setScreen('tariff')} />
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
                onConsumeSeed={() => setSeed(null)} onBack={() => window.history.back()} onProfileChanged={loadProfile} />
            </div>
          )}
          {authed && screen !== 'chat' && <TabBar active={screen} onNavigate={setScreen} />}
          {topUp && (chatPreview ? (
            <div className="sheet-backdrop" onClick={() => setTopUp(false)}>
              <div className="sheet" onClick={(event) => event.stopPropagation()}>
                <div className="sheet-tt">Пополнение баланса</div>
                <p className="sheet-note">Оплата доступна при подключении стенда.</p>
                <button className="sheet-row muted" onClick={() => setTopUp(false)}>Закрыть</button>
              </div>
            </div>
          ) : <TopUpSheet onClose={() => setTopUp(false)} onDone={() => { setTopUp(false); loadProfile(); }} />)}
          {menu && <AccountMenu preview={chatPreview} onClose={() => setMenu(false)} onChanged={loadProfile} onLogout={() => { setMenu(false); logout(); }} />}
        </div>
      </div>
    </div>
  );
}
