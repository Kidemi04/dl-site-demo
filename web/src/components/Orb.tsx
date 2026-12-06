import { ThinkingOrb, type OrbSize, type OrbState, type OrbTheme } from 'thinking-orbs';
import { prefersReducedMotion } from '../lib/ui';

export const RED = '#DA291C';

/** 等待指示：减少动态效果时冻结在当前帧（仍然看得出「在忙」的形状）。 */
export function Orb({state, size = 20, red = false, theme = 'auto', className}: {
  state: OrbState; size?: OrbSize; red?: boolean; theme?: OrbTheme; className?: string;
}) {
  return (
    <span className={'orb' + (className ? ' ' + className : '')} aria-hidden="true">
      <ThinkingOrb state={state} size={size} theme={theme} color={red ? RED : undefined}
        paused={prefersReducedMotion()} />
    </span>
  );
}
