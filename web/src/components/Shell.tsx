import { useEffect, useRef, useSyncExternalStore, type ReactNode } from 'react';
import { t, useLang } from '../lib/i18n';
import { toggleLangAnimated, toggleTheme } from '../lib/transition';
import { closeDialog, useDialog, useToast } from '../lib/feedback';
import { effectiveTheme, logout, subscribeTheme } from '../lib/ui';
import { StableText } from './StableText';

/** 红色方块 + 字标（瑞士风：几何形，不用插画）。 */
export function Brand() {
  return (
    <a className="brand" href="/" aria-label={t('common.homeAria')}>
      <span className="brand-mark" aria-hidden="true" />
      <span className="brand-text">DL—SITE</span>
    </a>
  );
}

export function LangButton() {
  const lang = useLang();
  return (
    <button type="button" className="nav-link" onClick={toggleLangAnimated} aria-label={t('common.languageAria')}>
      {lang === 'zh' ? 'EN' : '中文'}
    </button>
  );
}

/** 明暗一键切换：半黑半白的方块，切换时转半圈 */
export function ThemeButton() {
  useLang();
  const theme = useSyncExternalStore(subscribeTheme, effectiveTheme);
  const dark = theme === 'dark';
  return (
    <button type="button" className="nav-link theme-toggle" onClick={toggleTheme}
      aria-label={t('common.darkMode')} aria-pressed={dark} title={dark ? t('common.toLight') : t('common.toDark')}>
      <span className="theme-icon" data-dark={dark} aria-hidden="true" />
    </button>
  );
}

function Toast() {
  const toast = useToast();
  return (
    <div className="toast-region" aria-live="polite" aria-atomic="true">
      {toast && (
        <div key={toast.id} className="toast" data-tone={toast.tone} data-leaving={toast.leaving || undefined}
          role={toast.tone === 'error' ? 'alert' : 'status'}>
          {toast.message}
        </div>
      )}
    </div>
  );
}

function isOutsideDialog(dialog: HTMLDialogElement, x: number, y: number): boolean {
  const rect = dialog.getBoundingClientRect();
  return x < rect.left || x > rect.right || y < rect.top || y > rect.bottom;
}

function ConfirmDialog() {
  const state = useDialog();
  const ref = useRef<HTMLDialogElement>(null);
  const cancelRef = useRef<HTMLButtonElement>(null);
  const stateRef = useRef(state);
  stateRef.current = state;
  const pointerDownOutside = useRef(false);

  useEffect(() => {
    const dialog = ref.current;
    if (!dialog) return;
    if (state && !dialog.open) {
      dialog.classList.remove('is-closing');
      dialog.removeAttribute('data-closing');
      dialog.showModal();
      cancelRef.current?.focus();
    } else if (!state && dialog.open) {
      const supportsOverlay = typeof CSS !== 'undefined' && typeof CSS.supports === 'function' && CSS.supports('overlay', 'auto');
      const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
      if (reduceMotion || supportsOverlay) {
        dialog.close();
        return;
      }
      // 不支持 overlay/allow-discrete 时等待退场动画结束再 close
      dialog.classList.add('is-closing');
      dialog.setAttribute('data-closing', 'true');
      let cancelled = false;
      const animations = typeof dialog.getAnimations === 'function' ? dialog.getAnimations({subtree: true}) : [];
      const wait = animations.length
        ? Promise.all(animations.map((anim) => anim.finished.catch(() => {})))
        : new Promise<void>((resolve) => window.setTimeout(resolve, 160));
      wait.then(() => {
        if (cancelled || stateRef.current) return;
        dialog.classList.remove('is-closing');
        dialog.removeAttribute('data-closing');
        if (dialog.open) dialog.close();
      });
      return () => { cancelled = true; };
    }
  }, [state]);

  return (
    <dialog ref={ref} className="dialog" aria-labelledby="dialogTitle" aria-describedby="dialogMessage"
      {...({closedby: 'any'} as Record<string, unknown>)}
      onCancel={(event) => {
        const supportsOverlay = typeof CSS !== 'undefined' && typeof CSS.supports === 'function' && CSS.supports('overlay', 'auto');
        if (!supportsOverlay) event.preventDefault();
        closeDialog(false);
      }}
      onClose={() => { if (stateRef.current) closeDialog(false); }}
      onPointerDown={(event) => {
        if ('closedBy' in HTMLDialogElement.prototype) return;
        const dialog = ref.current;
        if (!dialog || !dialog.open) return;
        pointerDownOutside.current = isOutsideDialog(dialog, event.clientX, event.clientY);
      }}
      onPointerUp={(event) => {
        if ('closedBy' in HTMLDialogElement.prototype) return;
        const dialog = ref.current;
        const wasOutside = pointerDownOutside.current;
        pointerDownOutside.current = false;
        if (!dialog || !dialog.open || !wasOutside) return;
        if (isOutsideDialog(dialog, event.clientX, event.clientY)) closeDialog(false);
      }}>
      <div className="dialog-inner">
        <h2 id="dialogTitle">{state?.title}</h2>
        <p id="dialogMessage">{state?.message}</p>
        <div className="dialog-actions">
          <button ref={cancelRef} type="button" autoFocus className="btn btn-secondary" onClick={() => closeDialog(false)}>
            {state?.cancelLabel || t('common.cancel')}
          </button>
          <button type="button" className={'btn ' + (state?.destructive === false ? 'btn-primary' : 'btn-danger-solid')}
            onClick={() => closeDialog(true)}>
            {state?.confirmLabel || t('common.confirm')}
          </button>
        </div>
      </div>
    </dialog>
  );
}

/** 页眉 + 主体 + 页脚 + 全局 toast / 对话框。nav = 页眉右侧额外的链接。 */
export function Shell({children, nav, showLogout = true, notice}: {
  children: ReactNode; nav?: ReactNode; showLogout?: boolean; notice?: ReactNode;
}) {
  useLang();
  return (
    <>
      <a className="skip-link" href="#main">{t('common.skip')}</a>
      <Toast />
      <header className="site-header" aria-label={t('common.mainNav')}>
        <div className="grid header-grid">
          <Brand />
          <nav className="header-nav" aria-label={t('common.pageActions')}>
            {notice}
            {nav}
            <LangButton />
            <ThemeButton />
            {showLogout && (
              <button type="button" className="nav-link nav-logout" onClick={logout}><StableText k="common.logout" /></button>
            )}
          </nav>
        </div>
      </header>
      <main id="main" className="site-main">{children}</main>
      <footer className="site-footer">
        <div className="grid">
          <p className="meta-caps footer-meta">DL—SITE | Singapore</p>
        </div>
      </footer>
      <ConfirmDialog />
    </>
  );
}

export type StepState = 'current' | 'done' | 'todo';

/** 编号分区：左侧（3/12 栏）大号编号 + 标签，右侧内容。编号颜色兼作步骤进度。 */
export function Section({id, num, label, meta, step, children, className}: {
  id?: string; num: string; label: string; meta?: ReactNode; step?: StepState; children: ReactNode; className?: string;
}) {
  return (
    <section id={id} tabIndex={id ? -1 : undefined} className={'section' + (className ? ' ' + className : '')} data-step={step}
      aria-labelledby={id ? id + '-label' : undefined}>
      <div className="section-head">
        <span className="section-num" aria-hidden="true">{num}{step === 'done' && <span className="section-check">✓</span>}</span>
        <h2 className="section-label" id={id ? id + '-label' : undefined}>{label}</h2>
        {meta && <div className="section-meta meta-caps">{meta}</div>}
      </div>
      <div className="section-body">{children}</div>
    </section>
  );
}

/** 分区内的结果提示（原 .message）：错误写在出错的位置。 */
export function InlineMessage({text, tone = 'info'}: {text?: string; tone?: string}) {
  if (!text) return null;
  return <p className="inline-message" data-tone={tone} role={tone === 'error' ? 'alert' : 'status'}>{text}</p>;
}
