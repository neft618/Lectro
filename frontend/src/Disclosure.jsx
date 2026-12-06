import { useLayoutEffect, useRef } from 'react';
import './disclosure.css';

export default function Disclosure({ id, open, children }) {
  const panel = useRef(null);

  useLayoutEffect(() => {
    const node = panel.current;
    if (!open && node.contains(document.activeElement)) {
      document.getElementById(`${id}-trigger`)?.focus({ preventScroll: true });
    }
    node.inert = !open;
  }, [id, open]);

  return (
    <div
      ref={panel}
      id={id}
      role="region"
      aria-labelledby={`${id}-trigger`}
      className="lectroDisclosure"
      data-expanded={open ? 'true' : 'false'}
    >
      <div className="lectroDisclosure__clip">{children}</div>
    </div>
  );
}
