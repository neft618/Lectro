import { useEffect, useState } from 'react';
import { ArrowLeft } from 'lucide-react';
import { viewPath } from './navigation.js';
import './analytics.css';

const number = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1 });
const percent = value => value == null ? '—' : `${number.format(value)} %`;

export default function Analytics({ onSchedule }) {
  const [metrics, setMetrics] = useState(null);
  const [attempt, setAttempt] = useState(0);
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    const controller = new AbortController();
    setFailed(false);
    fetch('/api/metrics', { signal: controller.signal, credentials: 'omit', cache: 'no-store' })
      .then(response => {
        if (!response.ok) throw new Error('metrics');
        return response.json();
      })
      .then(data => { if (!controller.signal.aborted) setMetrics(data); })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [attempt]);

  const returnToSchedule = event => {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    onSchedule();
  };
  return (
    <section className="lx-metrics">
      <a className="lx-metrics__back" href={viewPath('schedule')} onClick={returnToSchedule}><ArrowLeft size={16} aria-hidden="true" />Расписание</a>
      <header className="lx-metrics__head">
        <h1>Подготовка к семинарам</h1>
        <span>Последние 30 дней</span>
      </header>
      {failed ? (
        <div role="alert"><p>Не удалось загрузить показатели.</p>
          <button type="button" onClick={() => setAttempt(n => n + 1)}>Повторить</button>
        </div>
      ) : !metrics ? <p role="status">Загружаем показатели…</p> : (
        <>
          <dl className="lx-metrics__grid">
            <div><dt>Отправлено напоминаний</dt><dd>{number.format(metrics.sent)}</dd></div>
            <div><dt>Открыли из напоминания</dt><dd>{percent(metrics.open_pct)}</dd>
              <small>{number.format(metrics.opened)} из {number.format(metrics.sent)}</small></div>
            <div><dt>Отметили «Подготовился»</dt><dd>{percent(metrics.prepared_pct)}</dd>
              <small>{number.format(metrics.prepared)} из {number.format(metrics.sent)}</small></div>
          </dl>
          <p className="lx-metrics__note">{metrics.sent
            ? 'Одно напоминание связывает студента, пропущенную лекцию и семинар. Учитываем действия между отправкой и началом семинара.'
            : 'За этот период бот ещё не отправил напоминаний. Доли появятся после первой отправки.'}</p>
        </>
      )}
    </section>
  );
}
