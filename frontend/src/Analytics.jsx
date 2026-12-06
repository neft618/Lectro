import { useEffect, useRef, useState } from 'react';
import { ArrowLeft } from 'lucide-react';
import { viewPath } from './navigation.js';
import './analytics.css';

const number = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1 });
const percent = value => value == null ? '—' : `${number.format(value)} %`;

export default function Analytics({ onSchedule }) {
  const [metrics, setMetrics] = useState(null);
  const [failed, setFailed] = useState(false);
  const retry = useRef(null);

  useEffect(() => {
    let pending = null;
    let disposed = false;

    async function refresh() {
      if (pending || document.hidden) return;
      pending = new AbortController();
      const timeout = setTimeout(() => pending.abort(), 25000);
      try {
        const response = await fetch('/api/metrics', {
          signal: pending.signal, credentials: 'omit', cache: 'no-store',
        });
        if (!response.ok) throw new Error('metrics');
        const data = await response.json();
        if (!data.users || !data.notifications || !data.attendance) throw new Error('metrics');
        if (!disposed) {
          setMetrics(data);
          setFailed(false);
        }
      } catch {
        if (!disposed) setFailed(true);
      } finally {
        clearTimeout(timeout);
        pending = null;
      }
    }

    retry.current = refresh;
    refresh();
    const interval = setInterval(refresh, 60000);
    window.addEventListener('focus', refresh);
    document.addEventListener('visibilitychange', refresh);
    const webApp = window.Telegram?.WebApp;
    webApp?.onEvent?.('activated', refresh);
    return () => {
      disposed = true;
      retry.current = null;
      pending?.abort();
      clearInterval(interval);
      window.removeEventListener('focus', refresh);
      document.removeEventListener('visibilitychange', refresh);
      webApp?.offEvent?.('activated', refresh);
    };
  }, []);

  function returnToSchedule(event) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    onSchedule();
  }

  return (
    <section className="lx-metrics">
      <a className="lx-metrics__back" href={viewPath('schedule')} onClick={returnToSchedule}>
        <ArrowLeft size={16} aria-hidden="true" />Расписание
      </a>
      <header className="lx-metrics__head">
        <h1>Статистика Lectro</h1>
      </header>
      {failed && (
        <div className="lx-metrics__feedback" role="status">
          <p>{metrics ? 'Обновление не удалось. Показаны последние полученные данные.' : 'Не удалось загрузить показатели.'}</p>
          <button type="button" onClick={() => retry.current?.()}>Повторить</button>
        </div>
      )}
      {!metrics && !failed && <p role="status">Загружаем показатели…</p>}
      {metrics && (
        <>
          <dl className="lx-metrics__totals" aria-label="Общие показатели">
            <div>
              <dt>Пользователи за всё время</dt>
              <dd>{number.format(metrics.users.total)}</dd>
              <dd className="lx-metrics__detail">Сейчас с подпиской на предметы — {number.format(metrics.users.subscribed)}</dd>
            </div>
            <div>
              <dt>Отправлено уведомлений</dt>
              <dd>{number.format(metrics.notifications.total)}</dd>
              <dd className="lx-metrics__detail">Telegram подтвердил отправку</dd>
            </div>
            <div>
              <dt>Отметки посещаемости</dt>
              <dd>{number.format(metrics.attendance.marked)}</dd>
              <dd className="lx-metrics__detail">Одна отметка на студента и пару</dd>
            </div>
          </dl>

          <div className="lx-metrics__breakdowns">
            <section>
              <h2>Уведомления</h2>
              <p className="lx-metrics__period">За всё время</p>
              <dl className="lx-metrics__rows">
                <div><dt>Напоминания за 10 минут</dt><dd>{number.format(metrics.notifications.before_class)}</dd></div>
                <div><dt>Вопросы после пары</dt><dd>{number.format(metrics.notifications.attendance)}</dd></div>
                <div><dt>Напоминания о подготовке</dt><dd>{number.format(metrics.notifications.preparation)}</dd></div>
              </dl>
            </section>
            <section>
              <h2>Посещаемость</h2>
              <p className="lx-metrics__period">С учётом исправлений студентов</p>
              <dl className="lx-metrics__rows">
                <div><dt>Был(а) на паре</dt><dd>{number.format(metrics.attendance.present)}</dd></div>
                <div><dt>Пропустил(а) пару</dt><dd>{number.format(metrics.attendance.absent)}</dd></div>
              </dl>
            </section>
          </div>

          <section className="lx-metrics__prep">
            <h2>Подготовка к семинарам</h2>
            <p className="lx-metrics__period">Последние {number.format(metrics.days)} дней</p>
            <dl className="lx-metrics__rows">
              <div><dt>Отправлено напоминаний о подготовке</dt><dd>{number.format(metrics.sent)}</dd></div>
              <div>
                <dt>Открыли подготовку из напоминания</dt>
                <dd><small>{number.format(metrics.opened)} из {number.format(metrics.sent)}</small>{percent(metrics.open_pct)}</dd>
              </div>
              <div>
                <dt>Отметили «Подготовился»</dt>
                <dd><small>{number.format(metrics.prepared)} из {number.format(metrics.sent)}</small>{percent(metrics.prepared_pct)}</dd>
              </div>
            </dl>
            <p className="lx-metrics__note">{metrics.sent
              ? 'Доли рассчитаны от отправленных напоминаний о подготовке. Учитываются действия до начала семинара.'
              : 'Доли появятся после первой подтверждённой отправки напоминания о подготовке за этот период.'}</p>
          </section>
        </>
      )}
    </section>
  );
}
