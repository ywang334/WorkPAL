import { useSyncExternalStore } from 'react';
import english from './ui.en.json';

export type UiLocale = 'zh' | 'en';
const storageKey = 'lychee.uiLanguage';
const listeners = new Set<() => void>();
function savedLocale(): UiLocale {
  try { return localStorage.getItem(storageKey) === 'en' ? 'en' : 'zh'; }
  catch { return 'zh'; }
}
let locale: UiLocale = savedLocale();
export const getUiLocale = () => locale;
export const dateLocale = () => locale === 'en' ? 'en-US' : 'zh-CN';
export function setUiLocale(next: UiLocale) {
  if (next === locale) return;
  locale = next;
  try { localStorage.setItem(storageKey, next); } catch { /* Private mode can disable storage. */ }
  document.documentElement.lang = next === 'en' ? 'en' : 'zh-CN';
  listeners.forEach(listener => listener());
}
export function useUiLocale() {
  return useSyncExternalStore(listener => {
    listeners.add(listener);
    return () => { listeners.delete(listener); };
  }, getUiLocale, () => 'zh' as UiLocale);
}

/** Translate only explicit interface strings. Never pass source or conversation text here. */
export function t(key: string, values: ReadonlyArray<string | number> = []): string {
  const clean = key.trim();
  const translated = locale === 'en' ? (english as Record<string, string>)[clean] ?? clean : clean;
  const leading = key.slice(0, key.indexOf(clean));
  const trailing = key.slice(key.indexOf(clean) + clean.length);
  return (leading + translated + trailing).replace(/\{(\d+)\}/g, (match, index: string) =>
    values[Number(index)] === undefined ? match : String(values[Number(index)]));
}

// Notices can outlive the language in which an async action produced them.
// Match only the explicit UI catalog; substitutions (queries, paths) stay intact.
const noticePatterns = Object.entries(english).flatMap(([zh, en]) => [zh, en].map(pattern => {
  const order: number[] = [];
  const escaped = pattern.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  const expression = escaped.replace(/\\\{(\d+)\\\}/g, (_, index: string) => {
    order.push(Number(index)); return '(.*?)';
  });
  return { key: zh, order, re: new RegExp(`^${expression}$`, 's') };
}));
export function uiMessage(message: string): string {
  for (const pattern of noticePatterns) {
    const match = message.match(pattern.re);
    if (!match) continue;
    const values: string[] = [];
    pattern.order.forEach((index, position) => { values[index] = match[position + 1]; });
    return t(pattern.key, values);
  }
  return message;
}

if (typeof document !== 'undefined') document.documentElement.lang = dateLocale();
if (typeof window !== 'undefined') window.addEventListener('storage', event => {
  if (event.key === storageKey || event.key === null) {
    const next = savedLocale();
    if (next !== locale) {
      locale = next;
      document.documentElement.lang = dateLocale();
      listeners.forEach(listener => listener());
    }
  }
});
