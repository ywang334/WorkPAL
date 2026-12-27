import { setUiLocale, useUiLocale } from './uiLocale';

export function LanguageToggle() {
  const locale = useUiLocale();
  const label = locale === 'zh' ? 'Switch interface to English' : '将界面切换为中文';
  return <button type="button" className={`language-toggle ${locale}`} onClick={() => setUiLocale(locale === 'zh' ? 'en' : 'zh')} aria-label={label} title={label}>
    <span className="language-toggle-thumb" aria-hidden="true" />
    <span className={locale === 'zh' ? 'selected' : ''} lang="zh-CN">中</span>
    <span className={locale === 'en' ? 'selected' : ''} lang="en">EN</span>
  </button>;
}
