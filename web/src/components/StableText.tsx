import { tIn, useLang, type Lang } from '../lib/i18n';

const LANGS: Lang[] = ['zh', 'en'];

/** 宽度按中英文里较长的那个占位：换语言时按钮 / 导航不变宽变窄，周围的东西不跟着挪 */
export function StableText({k}: {k: string}) {
  const lang = useLang();
  return (
    <span className="stable-text">
      {LANGS.map((l) => <span key={l} data-off={l !== lang || undefined} aria-hidden={l !== lang || undefined}>{tIn(l, k)}</span>)}
    </span>
  );
}
