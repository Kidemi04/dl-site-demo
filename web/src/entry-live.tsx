import { flushSync } from 'react-dom';
import { createRoot } from 'react-dom/client';
import './styles/swiss.css';
import './lib/transition';
import { Live } from './pages/Live';

const root = createRoot(document.getElementById('root')!);
flushSync(() => root.render(<Live />));
