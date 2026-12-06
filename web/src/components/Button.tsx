import type { ButtonHTMLAttributes, ReactNode } from 'react';
import type { OrbState } from 'thinking-orbs';
import { Orb } from './Orb';

type Variant = 'primary' | 'secondary' | 'danger' | 'text';

interface Props extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: Variant;
  busy?: boolean;
  busyLabel?: string;
  busyOrb?: OrbState | null;   // null = 只禁用 + 文案（旁边已有 orb 时）
  busyRed?: boolean;
  full?: boolean;
  compact?: boolean;
  children?: ReactNode;
}

/** 直角按钮。busy 时禁用并显示 orb + 文案（原 DL_UI.setBusy）。 */
export function Button({variant = 'secondary', busy = false, busyLabel, busyOrb = 'working', busyRed = false, full, compact,
  className, children, disabled, type = 'button', ...rest}: Props) {
  const classes = ['btn', 'btn-' + variant, full && 'is-full', compact && 'is-compact', className].filter(Boolean).join(' ');
  return (
    <button type={type} className={classes} disabled={disabled || busy} aria-busy={busy} {...rest}>
      {busy ? (
        <>
          {busyOrb && <Orb state={busyOrb} red={busyRed} theme={variant === 'primary' ? 'dark' : 'auto'} />}
          <span>{busyLabel}</span>
        </>
      ) : children}
    </button>
  );
}
