import { useCallback, useEffect, useRef, useState } from 'react';
import { ArrowLeft, LockKeyhole } from 'lucide-react';
import DailyChart from './DailyChart.jsx';
import { viewPath } from './navigation.js';
import './analytics.css';

const number = new Intl.NumberFormat('ru-RU', { maximumFractionDigits: 1 });
const percent = value => value == null ? '—' : `${number.format(value)} %`;
const locked = { open: false, metrics: null, busy: false, error: '' };

export default function Analytics({ onSchedule }) {
  const [view, setView] = useState(locked);
  const credential = useRef('');
  const pending = useRef(null);
  const { metrics } = view;

  const clear = useCallback(() => {
    credential.current = '';
    pending.current?.abort();
    pending.current = null;
  }, []);

  const lock = useCallback((error = '') => {
    clear();
    setView({ ...locked, error });
  }, [clear]);

  const load = useCallback(async (password) => {
    if (!password || pending.current || document.hidden) return;
    if (!/^[!-~]+$/.test(password)) {
      lock('Неверный пароль.');
      return;
    }
    const controller = new AbortController();
    pending.current = controller;
    const timeout = setTimeout(() => controller.abort(), 25000);
    setView(previous => ({ ...previous, busy: true, error: '' }));
    let receivedResponse = false;
    try {
      const response = await fetch('/api/metrics', {
        signal: controller.signal, credentials: 'omit', cache: 'no-store', redirect: 'error',
        headers: { Authorization: 'Bearer ' + password },
      });
      receivedResponse = true;
      if (pending.current !== controller) return;
      if (response.status === 401 || response.status === 403) {
        lock(credential.current ? 'Доступ закрыт. Введите пароль ещё раз.' : 'Неверный пароль.');
        return;
      }
      if (!response.ok) throw new Error('metrics');
      const data = await response.json();
      if (pending.current !== controller) return;
      if (!data.users || !data.notifications || !data.attendance || !Array.isArray(data.daily) || !data.undated) throw new Error('metrics');
      credential.current = password;
      setView({ open: true, metrics: data, busy: false, error: '' });
    } catch (error) {
      if (pending.current === controller) {
        const networkFailure = !receivedResponse || controller.signal.aborted || error instanceof TypeError;
        setView(previous => {
          const lastReport = previous.open && networkFailure ? previous.metrics : null;
          return { ...previous, metrics: lastReport, busy: false,
            error: lastReport ? 'Не удалось обновить показатели. Показаны последние полученные данные.'
              : 'Статистика временно недоступна. Попробуйте ещё раз.' };
        });
      }
    } finally {
      clearTimeout(timeout);
      if (pending.current === controller) pending.current = null;
    }
  }, [lock]);

  useEffect(() => {
    const refresh = () => load(credential.current);
    const onPageHide = () => lock();
    const interval = setInterval(refresh, 60000);
    window.addEventListener('focus', refresh);
    window.addEventListener('pagehide', onPageHide);
    document.addEventListener('visibilitychange', refresh);
    const webApp = window.Telegram?.WebApp;
    webApp?.onEvent?.('activated', refresh);
    return () => {
      clear();
      clearInterval(interval);
      window.removeEventListener('focus', refresh);
      window.removeEventListener('pagehide', onPageHide);
      document.removeEventListener('visibilitychange', refresh);
      webApp?.offEvent?.('activated', refresh);
    };
  }, [clear, load, lock]);

  function signIn(event) {
    event.preventDefault();
    const form = event.currentTarget;
    const password = form.elements.password.value;
    form.reset();
    load(password);
  }

  function returnToSchedule(event) {
    if (event.button !== 0 || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
    event.preventDefault();
    onSchedule();
  }

  return (
    <section className="lx-metrics">
      <div className="lx-metrics__actions">
        <a className="lx-metrics__back" href={viewPath('schedule')} onClick={returnToSchedule}>
          <ArrowLeft size={16} aria-hidden="true" />Расписание
        </a>
        {view.open && <button type="button" className="lx-metrics__exit" onClick={() => lock()}>Выйти из статистики</button>}
      </div>
      <header className="lx-metrics__head">
        <h1>Статистика Lectro</h1>
      </header>
      {!view.open && (
        <form className="lx-metrics__login" method="post" onSubmit={signIn}>
          <label htmlFor="metrics-password"><LockKeyhole size={17} aria-hidden="true" />Пароль для доступа</label>
          <div className="lx-metrics__loginFields">
            <input id="metrics-password" name="password" type="password" autoComplete="current-password" required
              aria-describedby={view.error ? 'metrics-login-error' : undefined} disabled={view.busy} />
            <button type="submit" disabled={view.busy}>{view.busy ? 'Проверяем…' : 'Войти'}</button>
          </div>
          {view.error && <p id="metrics-login-error" role="alert">{view.error}</p>}
        </form>
      )}
      {view.open && view.error && (
        <div className="lx-metrics__feedback" role="status">
          <p>{view.error}</p>
          <button type="button" onClick={() => load(credential.current)}>Повторить</button>
        </div>
      )}
      {view.open && !metrics && view.busy && <p role="status">Загружаем показатели…</p>}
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

          <DailyChart daily={metrics.daily} undated={metrics.undated} />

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
