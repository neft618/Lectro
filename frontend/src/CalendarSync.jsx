import { useEffect, useId, useRef, useState } from 'react';
import { ArrowUpRight, CalendarClock, Check, ChevronDown, X } from 'lucide-react';

const zone = { timeZone: 'Europe/Moscow' };
const date = new Intl.DateTimeFormat('ru-RU', { ...zone, day: 'numeric', month: 'short' });
const clock = new Intl.DateTimeFormat('ru-RU', { ...zone, hour: '2-digit', minute: '2-digit' });
const day = new Intl.DateTimeFormat('sv-SE', zone);
const shortDate = (v) => date.format(new Date(v)).replace(/\.$/, '');
const time = (v) => clock.format(new Date(v));
const localInput = (v) => day.format(new Date(v)) + 'T' + time(v);

function interval({ starts_at: start, ends_at: end }) {
  const overnight = day.format(new Date(start)) !== day.format(new Date(end));
  return shortDate(start) + ', ' + time(start) + '–' + (overnight ? shortDate(end) + ', ' : '') + time(end);
}

function openBrowser(event) {
  const app = window.Telegram?.WebApp;
  if (!app?.openLink || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  try {
    app.openLink(event.currentTarget.href, { try_instant_view: false });
    event.preventDefault();
  } catch {
    // Older clients can follow the link directly.
  }
}

function TimePicker({ seminar, calendarRequest }) {
  const [minutes, setMinutes] = useState(45);
  const [options, setOptions] = useState(null);
  const [choice, setChoice] = useState('');
  const [custom, setCustom] = useState('');
  const [attempt, setAttempt] = useState(0);
  const [pending, setPending] = useState(false);
  const [error, setError] = useState('');
  const [handoff, setHandoff] = useState(null);
  const [draftOpened, setDraftOpened] = useState(false);
  const submitting = useRef(null);

  useEffect(() => {
    const controller = new AbortController();
    const { signal } = controller;
    calendarRequest('options', { key: seminar.key, minutes }, signal)
      .then((result) => {
        if (signal.aborted) return;
        setOptions(result);
        if (!result.slots.length) setChoice('custom');
      })
      .catch((e) => {
        if (!signal.aborted) setError(e.status ? e.message : 'Не удалось загрузить варианты времени.');
      });
    return () => controller.abort();
  }, [seminar.key, minutes, attempt, calendarRequest]);

  useEffect(() => () => submitting.current?.abort(), []);
  useEffect(() => {
    if (!handoff || handoff.url) return;
    const timer = setTimeout(() => {
      setHandoff(null);
      setError('Проверьте время и продолжите ещё раз.');
    }, Math.min(10 * 60 * 1000, Date.parse(handoff.starts_at) - Date.now()));
    return () => clearTimeout(timer);
  }, [handoff]);

  const earliest = options && Math.ceil(Date.parse(options.earliest) / 60000) * 60000;
  const latest = options && Date.parse(options.latest);
  const start = choice === 'custom' ? (custom && custom + '+03:00') : choice;
  const allowed = start && Date.parse(start) >= earliest && Date.parse(start) <= latest;

  function changeDuration(value) {
    if (value === minutes) return;
    setOptions(null);
    setError('');
    setChoice('');
    setCustom('');
    setMinutes(value);
  }

  async function prepare(event) {
    event.preventDefault();
    if (!allowed || submitting.current) return;
    const controller = new AbortController();
    submitting.current = controller;
    setPending(true);
    setError('');
    try {
      const result = await calendarRequest('prepare', {
        key: seminar.key, minutes, starts_at: new Date(start).toISOString(),
      }, controller.signal);
      if (!(result.url || result.template_url || result.ticket) || !result.starts_at || !result.ends_at) {
        throw new Error('Некорректный ответ');
      }
      if (!controller.signal.aborted) {
        setDraftOpened(false);
        setHandoff(result);
      }
    } catch (e) {
      if (!controller.signal.aborted) setError(e.status ? e.message : 'Нет связи с Lectro. Попробуйте ещё раз.');
    } finally {
      submitting.current = null;
      setPending(false);
    }
  }

  if (handoff?.template_url) return (
    <div className="prepTimePicker">
      <div className="prepCalendarActions">
        <strong role="status">{interval(handoff)} МСК</strong>
        <button type="button" className="textAction" onClick={() => setHandoff(null)}>Изменить время</button>
      </div>
      <p aria-live="polite">
        {draftOpened
          ? 'Если вы уже сохранили событие, меняйте его в Google. Повторное сохранение создаст копию.'
          : 'Мы заполнили событие. В Google нажмите «Сохранить». Давать Lectro доступ к календарю не нужно.'}
      </p>
      <div className="prepCalendarActions">
        <a className="solidButton" href={handoff.template_url} target="_blank" rel="noopener noreferrer"
           onClick={(event) => { openBrowser(event); setDraftOpened(true); }}>
          {draftOpened ? 'Открыть форму ещё раз' : 'Открыть в Google Календаре'} <ArrowUpRight size={15} aria-hidden="true" />
        </a>
        {handoff.ticket && !draftOpened && (
          <a className="textAction" href={'/calendar#' + handoff.ticket} target="_blank"
             rel="noopener noreferrer" onClick={openBrowser}>
            Автобронь для тестировщиков <ArrowUpRight size={14} aria-hidden="true" />
          </a>
        )}
      </div>
    </div>
  );

  if (handoff) return (
    <div className="prepTimePicker">
      <strong role="status">{interval(handoff)} МСК</strong>
      <p>{handoff.url ? 'Это время уже забронировано.' : 'Подтвердите время в браузере. Ссылка действует 10 минут.'}</p>
      <div className="prepCalendarActions">
        <a className="solidButton" href={handoff.url || '/calendar#' + handoff.ticket} target="_blank"
           rel="noopener noreferrer" onClick={openBrowser}>
          В Google Календарь <ArrowUpRight size={15} aria-hidden="true" />
        </a>
        <button type="button" className="textAction" onClick={() => setHandoff(null)}>Изменить время</button>
      </div>
    </div>
  );

  return (
    <form className="prepTimePicker" onSubmit={prepare}>
      <div className="prepTimeChoice" role="group" aria-label="Длительность подготовки">
        {[30, 45, 60, 90].map((n) => (
          <button type="button" key={n} aria-pressed={minutes === n} disabled={pending}
                  onClick={() => changeDuration(n)}>{n} мин</button>
        ))}
      </div>
      {!options && !error && <p role="status">Ищем время между занятиями…</p>}
      {options && (earliest > latest ? (
        <p role="status">
          {minutes > 30 ? 'Времени до семинара мало. Выберите меньшую длительность.'
            : 'До семинара уже не хватает времени даже на 30 минут подготовки.'}
        </p>
      ) : (
        <>
          <div className="prepTimeSlots" role="group" aria-label="Время подготовки по Москве">
            {options.slots.slice(0, 3).map((slot) => (
              <button key={slot.starts_at} type="button" disabled={pending}
                      aria-pressed={choice === slot.starts_at}
                      onClick={() => { setChoice(slot.starts_at); setError(''); }}>
                {interval(slot)}
                {choice === slot.starts_at && <Check size={15} aria-hidden="true" />}
              </button>
            ))}
            {options.slots.length > 0 && (
              <button type="button" aria-pressed={choice === 'custom'} disabled={pending}
                      onClick={() => { setChoice('custom'); setError(''); }}>
                Своё время <ChevronDown size={15} aria-hidden="true" />
              </button>
            )}
          </div>
          {choice === 'custom' && (
            <label className="prepCustomTime">
              Дата и время начала по Москве
              <input type="datetime-local" value={custom} required min={localInput(earliest)} max={localInput(latest)}
                     disabled={pending} onChange={(e) => { setCustom(e.target.value); setError(''); }} />
              {custom && !allowed && <span role="alert">Выберите начало с {shortDate(earliest)}, {time(earliest)} до {shortDate(latest)}, {time(latest)} МСК.</span>}
            </label>
          )}
          <p>Время по Москве. Сверяем только с расписанием Lectro. Личный календарь Google не читаем.</p>
          <button type="submit" className="solidButton" disabled={!allowed || pending}>
            {pending ? 'Готовим ссылку…' : 'Продолжить'}
          </button>
        </>
      ))}
      {error && <p role="alert">{error}</p>}
      {error && !options && (
        <button type="button" className="textAction" onClick={() => { setError(''); setAttempt(attempt + 1); }}>
          Повторить
        </button>
      )}
    </form>
  );
}

function SeminarBooking({ seminar, featured, current, calendarRequest }) {
  const [open, setOpen] = useState(false);
  const id = useId();
  const booking = seminar.booking;
  return (
    <div className={'prepCalendar' + (featured ? ' prepCalendarFeatured' : '')}>
      <div className="prepCalendarSummary">
        <div className="prepCalendarInfo">
          <div className="prepCalendarLabel">
            <CalendarClock size={16} aria-hidden="true" />
            {current ? 'Подготовка к семинару' : 'Следующий семинар'}
          </div>
          {featured && <strong>{seminar.course}</strong>}
          <span>
            {shortDate(seminar.starts_at)}, {time(seminar.starts_at)} МСК · {seminar.group_id ? 'Группа ' + seminar.group_id : 'Весь поток'}
          </span>
          {booking && <span className="prepBooked">Подготовка · {interval(booking)} МСК</span>}
        </div>
        <div className="prepCalendarActions">
          {booking?.url && (
            <a className="textAction" href={booking.url} onClick={openBrowser} target="_blank" rel="noopener noreferrer">
              Открыть в календаре <ArrowUpRight size={14} aria-hidden="true" />
            </a>
          )}
          <button type="button" className={booking || open ? 'textAction' : 'solidButton'}
                  aria-controls={id} aria-expanded={open} onClick={() => setOpen(!open)}>
            {open ? <>Закрыть <X size={14} aria-hidden="true" /></> : booking ? 'Перенести' : 'Забронировать время'}
          </button>
        </div>
      </div>
      <div id={id} hidden={!open}>
        {open && <TimePicker seminar={seminar} calendarRequest={calendarRequest} />}
      </div>
    </div>
  );
}

export default function CalendarSync(props) {
  const { seminar } = props;
  // A new seminar or a confirmed booking invalidates the previous selection and its link.
  const key = [seminar.key, seminar.starts_at, seminar.booking?.starts_at, seminar.booking?.ends_at].join('|');
  return <SeminarBooking key={key} {...props} />;
}
