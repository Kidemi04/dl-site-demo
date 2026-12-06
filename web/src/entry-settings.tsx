import { flushSync } from 'react-dom';
import { createRoot } from 'react-dom/client';
import './styles/swiss.css';
import './lib/transition';
import { Settings } from './pages/Settings';

// 同步渲染 + HTML 里的 blocking="render"：跨页过渡拍「新页面」快照时内容已经在了
const root = createRoot(document.getElementById('root')!);
flushSync(() => root.render(<Settings />));
