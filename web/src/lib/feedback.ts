// 全局反馈：toast（只做「已复制 / 已保存」这类确认）和确认对话框
import { useSyncExternalStore } from 'react';

export type Tone = 'info' | 'success' | 'warning' | 'error';

export interface ToastState { id: number; message: string; tone: Tone; leaving?: boolean }
export interface ConfirmOptions {
  title?: string;
  message?: string;
  confirmLabel?: string;
  cancelLabel?: string;
  destructive?: boolean;
}
interface ConfirmState extends ConfirmOptions { resolve: (ok: boolean) => void }

let toast: ToastState | null = null;
let dialog: ConfirmState | null = null;
let toastTimer = 0;
let seq = 0;
const listeners = new Set<() => void>();
const emit = () => listeners.forEach((fn) => fn());
const subscribe = (fn: () => void) => { listeners.add(fn); return () => { listeners.delete(fn); }; };

export function notify(message: string, tone: Tone = 'info', timeout = 5000) {
  if (!message) return;
  toast = {id: ++seq, message, tone};
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => {
    if (!toast) return;
    toast = {...toast, leaving: true};          // 先播放离场动画
    emit();
    toastTimer = window.setTimeout(() => { toast = null; emit(); }, 220);
  }, timeout);
  emit();
}

export function confirmAction(options: ConfirmOptions): Promise<boolean> {
  dialog?.resolve(false);
  return new Promise((resolve) => {
    dialog = {...options, resolve};
    emit();
  });
}

export function closeDialog(ok: boolean) {
  const current = dialog;
  dialog = null;
  emit();
  current?.resolve(ok);
}

export const useToast = () => useSyncExternalStore(subscribe, () => toast);
export const useDialog = () => useSyncExternalStore(subscribe, () => dialog);
