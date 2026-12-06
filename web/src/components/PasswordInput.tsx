import { forwardRef, useState, type InputHTMLAttributes } from 'react';
import { t, useLang } from '../lib/i18n';

type Props = Omit<InputHTMLAttributes<HTMLInputElement>, 'type'>;

/** 带显示/隐藏切换的密码输入框（保持 autocomplete 完整有效）。 */
export const PasswordInput = forwardRef<HTMLInputElement, Props>(function PasswordInput(
  {className, ...rest},
  ref,
) {
  useLang();
  const [show, setShow] = useState(false);
  return (
    <div className="pw-field">
      <input
        ref={ref}
        className={className ? 'input ' + className : 'input'}
        type={show ? 'text' : 'password'}
        {...rest}
      />
      <button
        type="button"
        className="pw-toggle"
        aria-pressed={show}
        aria-label={show ? t('common.hidePw') : t('common.showPw')}
        onClick={() => setShow((prev) => !prev)}
      >
        {show ? t('common.hide') : t('common.show')}
      </button>
    </div>
  );
});
