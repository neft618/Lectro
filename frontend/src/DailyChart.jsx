import { useState } from 'react';

const dateFormat = new Intl.DateTimeFormat('ru-RU', { day: 'numeric', month: 'short', timeZone: 'UTC' });
const displayDate = iso => dateFormat.format(new Date(iso + 'T00:00:00Z'));
const count = new Intl.NumberFormat('ru-RU');

export default function DailyChart({ daily, undated }) {
  const [period, setPeriod] = useState(7);
  const [selectedDate, setSelectedDate] = useState(null);
  const rows = daily.slice(-period);
  const selected = rows.find(row => row.date === selectedDate) ?? rows.at(-1);
  const maximum = Math.max(2, 2 * Math.ceil(Math.max(...rows.map(row => Math.max(row.new_users, row.notifications))) / 2));

  function navigate(event, index) {
    const keys = { ArrowRight: index + 1, ArrowLeft: index - 1, Home: 0, End: rows.length - 1 };
    if (!Object.hasOwn(keys, event.key)) return;
    event.preventDefault();
    const next = Math.max(0, Math.min(rows.length - 1, keys[event.key]));
    event.currentTarget.parentElement.children[next].focus();
  }

  return (
    <section className="lx-chart" aria-labelledby="daily-title">
      <div className="lx-chart__head">
        <div>
          <h2 id="daily-title">По дням</h2>
          {selected && <p className="lx-chart__period">{displayDate(rows[0].date)} — {displayDate(rows.at(-1).date)} · МСК</p>}
        </div>
        <div className="lx-chart__switch" role="group" aria-label="Период графика">
          {[[7, 'Неделя'], [30, 'Месяц']].map(([days, label]) => (
            <button type="button" key={days} aria-pressed={period === days} onClick={() => setPeriod(days)}>
              {label}
            </button>
          ))}
        </div>
      </div>
      {selected && (
        <>
          <div className="lx-chart__legend">
            <span><i className="usersBar" />Новые пользователи</span>
            <span><i className="sentBar" />Уведомления</span>
          </div>
          <div className="lx-chart__plot">
            <div className="lx-chart__axis" aria-hidden="true"><span>{count.format(maximum)}</span><span>{count.format(maximum / 2)}</span><span>0</span></div>
            <div className="lx-chart__bars" role="group" aria-label="Выбор дня на графике">
              {rows.map((row, i) => (
                <button key={row.date} type="button" tabIndex={row === selected ? 0 : -1}
                  aria-pressed={row === selected} aria-label={displayDate(row.date) + ', новых пользователей ' + row.new_users + ', уведомлений ' + row.notifications}
                  onFocus={() => setSelectedDate(row.date)} onClick={() => setSelectedDate(row.date)} onKeyDown={event => navigate(event, i)}>
                  <i className="usersBar" style={{ height: (100 * row.new_users / maximum) + '%' }} />
                  <i className="sentBar" style={{ height: (100 * row.notifications / maximum) + '%' }} />
                </button>
              ))}
            </div>
          </div>
          <div className="lx-chart__dates" aria-hidden="true">
            {[rows[0], rows[Math.floor(rows.length / 2)], rows.at(-1)].map((row, i) => <span key={i}>{displayDate(row.date)}</span>)}
          </div>
          <p className="lx-chart__readout">
            <time dateTime={selected.date}>{displayDate(selected.date)}</time>
            <span>Новые пользователи <b>{count.format(selected.new_users)}</b></span>
            <span>Уведомления <b>{count.format(selected.notifications)}</b></span>
          </p>
        </>
      )}
      {(undated.users > 0 || undated.notifications > 0) && (
        <p className="lx-metrics__note">В общих итогах есть записи без даты. В график не вошли пользователи ({count.format(undated.users)}) и уведомления ({count.format(undated.notifications)}) из этих записей.</p>
      )}
      <details className="lx-chart__table">
        <summary>Таблица по дням</summary>
        <table>
          <thead><tr><th scope="col">Дата</th><th scope="col">Новые пользователи</th><th scope="col">Уведомления</th></tr></thead>
          <tbody>{rows.map(row => <tr key={row.date}><th scope="row">{displayDate(row.date)}</th><td>{count.format(row.new_users)}</td><td>{count.format(row.notifications)}</td></tr>)}</tbody>
        </table>
      </details>
    </section>
  );
}
