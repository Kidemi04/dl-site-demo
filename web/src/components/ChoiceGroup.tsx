import { useRef, type CSSProperties, type KeyboardEvent } from 'react';
import type { Dir } from '../lib/transition';

export interface ChoiceItem<T extends string> { value: T; label: string }

interface Props<T extends string> {
  items: ChoiceItem<T>[];
  value: T;
  onChange: (value: T, dir: Dir) => void;   // dir：红块往哪边滑（整页动画跟着走）
  label: string;                 // radiogroup 的无障碍名称
  layout?: 'row' | 'list';       // row = 分段按钮（红块滑动）；list = 竖排红方块（同下载页画质列表）
}

/** 单选组：替代原生 <select>。一次点击即选中，方向键 / Home / End 切换（roving tabindex）。 */
export function ChoiceGroup<T extends string>({items, value, onChange, label, layout = 'row'}: Props<T>) {
  const refs = useRef<(HTMLButtonElement | null)[]>([]);
  const index = Math.max(0, items.findIndex((item) => item.value === value));

  const pick = (i: number, focus: boolean) => {
    if (items[i].value !== value) onChange(items[i].value, i > index ? 'ltr' : 'rtl');
    if (focus) refs.current[i]?.focus();
  };

  const onKey = (event: KeyboardEvent, i: number) => {
    const n = items.length;
    let next: number | null = null;
    if (event.key === 'ArrowDown' || event.key === 'ArrowRight') next = (i + 1) % n;
    if (event.key === 'ArrowUp' || event.key === 'ArrowLeft') next = (i - 1 + n) % n;
    if (event.key === 'Home') next = 0;
    if (event.key === 'End') next = n - 1;
    if (next != null) { event.preventDefault(); pick(next, true); }
  };

  const row = layout === 'row';
  return (
    <div className={row ? 'segmented' : 'choices'} role="radiogroup" aria-label={label}
      style={row ? {'--n': items.length, '--at': index} as CSSProperties : undefined}>
      {row && <span className="segmented-thumb" aria-hidden="true" />}
      {items.map((item, i) => (
        <button key={item.value} ref={(el) => { refs.current[i] = el; }} type="button"
          className={row ? 'segment' : 'choice'} role="radio" aria-checked={i === index} tabIndex={i === index ? 0 : -1}
          style={row ? undefined : {'--i': i} as CSSProperties}
          onClick={() => pick(i, false)} onKeyDown={(event) => onKey(event, i)}>
          <span className={row ? undefined : 'choice-label'}>{item.label}</span>
        </button>
      ))}
    </div>
  );
}
