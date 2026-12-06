import { createRoot } from 'react-dom/client';
import { MotionConfig } from 'motion/react';
import App from './App.jsx';
import { beginTelegramSession } from './navigation.js';
import './styles.css';
import './fonts.css';
import './interactions.css';

const auth = beginTelegramSession(window);
createRoot(document.getElementById('root')).render(
  <MotionConfig reducedMotion="user">
    <App auth={auth} />
  </MotionConfig>,
);
