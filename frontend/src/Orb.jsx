import React, { useEffect, useRef } from 'react';
import Threads from './bits/Threads.jsx';
import { createKnotRenderer } from './asciiKnot.js';
import ART from './knot.txt?raw';

const THREAD_COLOR = [0.52, 0.68, 0.49];
const FRAME_MS = 50;
const LOOP_MS = 18_000;

export default function Orb({ reduced }) {
  const artRef = useRef(null);

  useEffect(() => {
    if (reduced || !window.IntersectionObserver) return;
    const pre = artRef.current;
    const text = pre.firstChild;
    let renderFrame;
    let timer = null;
    let inView = false;
    let elapsed = 0;
    let lastFrame;

    function draw() {
      const now = performance.now();
      elapsed = (elapsed + Math.min(now - lastFrame, FRAME_MS * 2)) % LOOP_MS;
      lastFrame = now;
      renderFrame ??= createKnotRenderer();
      text.data = renderFrame((elapsed / LOOP_MS) * 2 * Math.PI);
    }

    function updatePlayback() {
      if (inView && !document.hidden) {
        if (timer !== null) return;
        lastFrame = performance.now();
        timer = window.setInterval(draw, FRAME_MS);
      } else {
        window.clearInterval(timer);
        timer = null;
      }
    }

    const observer = new IntersectionObserver(([entry]) => {
      inView = entry.isIntersecting;
      updatePlayback();
    });
    observer.observe(pre);
    document.addEventListener('visibilitychange', updatePlayback);
    return () => {
      observer.disconnect();
      observer.takeRecords();
      document.removeEventListener('visibilitychange', updatePlayback);
      window.clearInterval(timer);
      text.data = ART;
    };
  }, [reduced]);

  return (
    <div className="orb" aria-hidden="true">
      <div className="threadField">
        {!reduced && (
          <Threads
            color={THREAD_COLOR}
            lineCount={28}
            thickness={0.7}
            amplitude={0.8}
            distance={0.3}
            speed={0.28}
            enableMouseInteraction={false}
          />
        )}
      </div>
      <pre ref={artRef}>{ART}</pre>
    </div>
  );
}
