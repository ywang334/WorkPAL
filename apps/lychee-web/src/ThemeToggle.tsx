import { useEffect, useRef, useState } from 'react';
import { flushSync } from 'react-dom';
import { t } from './uiLocale';

type Theme = 'light' | 'dark';
const storageKey = 'lychee.uiTheme';
function savedTheme(): Theme {
  try { return localStorage.getItem(storageKey) === 'dark' ? 'dark' : 'light'; }
  catch { return 'light'; }
}
document.documentElement.dataset.theme = savedTheme();

export function ThemeToggle() {
  const [theme, setTheme] = useState<Theme>(() => savedTheme());
  const requested = useRef(theme);
  const transition = useRef<ViewTransition | null>(null);
  const timer = useRef<number>();
  useEffect(() => () => {
    window.clearTimeout(timer.current);
    transition.current?.skipTransition();
    document.documentElement.classList.remove('theme-changing', 'theme-capturing');
  }, []);
  const change = (next: Theme) => {
    if (next === requested.current) return;
    requested.current = next;
    const update = () => {
      if (next !== requested.current) return;
      document.documentElement.dataset.theme = next;
      try { localStorage.setItem(storageKey, next); } catch { /* Storage may be disabled. */ }
      flushSync(() => setTheme(next));
    };
    const reduceMotion = window.matchMedia?.('(prefers-reduced-motion: reduce)').matches;
    if (!reduceMotion && document.startViewTransition) {
      document.documentElement.classList.add('theme-capturing');
      const current = document.startViewTransition(update);
      transition.current = current;
      void current.finished.finally(() => {
        if (transition.current !== current) return;
        transition.current = null;
        document.documentElement.classList.remove('theme-capturing');
      });
    } else {
      if (!reduceMotion) {
        document.documentElement.classList.add('theme-changing');
        window.clearTimeout(timer.current);
        timer.current = window.setTimeout(() => document.documentElement.classList.remove('theme-changing'), 400);
      }
      update();
    }
  };
  return <div className={`theme-toggle ${theme}`} role="group" aria-label={t('外观')}>
    <span className="theme-toggle-thumb" aria-hidden="true" />
    <button type="button" aria-label={t('浅色')} title={t('浅色')} aria-pressed={theme === 'light'} onClick={() => change('light')}><svg viewBox="0 0 20 20" aria-hidden="true"><circle cx="10" cy="10" r="3.2" /><path d="M10 1.8v1.6M10 16.6v1.6M1.8 10h1.6M16.6 10h1.6M4.2 4.2l1.1 1.1M14.7 14.7l1.1 1.1M4.2 15.8l1.1-1.1M14.7 5.3l1.1-1.1" /></svg></button>
    <button type="button" aria-label={t('深色')} title={t('深色')} aria-pressed={theme === 'dark'} onClick={() => change('dark')}><svg viewBox="0 0 20 20" aria-hidden="true"><path d="M17 11.1A7.1 7.1 0 0 1 8.9 3a7.1 7.1 0 1 0 8.1 8.1Z" /></svg></button>
  </div>;
}
