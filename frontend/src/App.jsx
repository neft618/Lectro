import React, { useCallback, useEffect, useId, useRef, useState } from 'react';
import {
  ArrowRight,
  ArrowUpRight,
  BookOpen,
  CalendarDays,
  Check,
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  Clock3,
  Layers3,
  RotateCw,
  SlidersHorizontal,
  X,
} from 'lucide-react';
import DecryptedText from './bits/DecryptedText.jsx';
import SpotlightCard from './bits/SpotlightCard.jsx';
import Disclosure from './Disclosure.jsx';
import StudySheet from './StudySheet.jsx';
import CalendarSync from './CalendarSync.jsx';
import { QuizButton, QuizProvider } from './Quiz.jsx';
import Orb from './Orb.jsx';
import Analytics from './Analytics.jsx';
import { readView, viewPath } from './navigation.js';
import { AnimatePresence, motion, useIsPresent } from 'motion/react';
import './styles.css';
import './selection-motion.css';

const MOSCOW = 'Europe/Moscow';
const BOT = 'https://t.me/lectro_bot';
const TAB = [
  ['schedule', 'Расписание', CalendarDays],
  ['prep', 'Подготовка', Layers3],
  ['library', 'Библиотека', BookOpen],
  ['deadlines', 'Дедлайны', Clock3],
  ['courses', 'Предметы', SlidersHorizontal],
];
const TYPES = { lecture: 'Лекция', seminar: 'Семинар', class: 'Занятие' };
const WEEKDAYS = ['Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс'];
const dateOf = (v) => new Intl.DateTimeFormat('sv-SE', { timeZone: MOSCOW }).format(new Date(v));
const dayTime = (d) => new Date(`${d}T12:00:00Z`);
const shift = (d, n) => {
  const t = dayTime(d);
  t.setUTCDate(t.getUTCDate() + n);
  return t.toISOString().slice(0, 10);
};
const monday = (d) => shift(d, -((dayTime(d).getUTCDay() + 6) % 7));
const format = (v, opts) =>
  new Intl.DateTimeFormat('ru-RU', { timeZone: MOSCOW, ...opts }).format(new Date(v));
const time = (v) => format(v, { hour: '2-digit', minute: '2-digit' });
const shortDate = (v) => format(v, { day: 'numeric', month: 'short' }).replace(/\.$/, '');
const longDate = (d) => format(dayTime(d), { weekday: 'long', day: 'numeric', month: 'long' });
const kind = (l) => TYPES[l.kind] || 'Занятие';
const term = (l) => (l.title && l.title !== l.course ? l.title : '');
const groupName = (n) => (n == null ? 'Весь поток' : `Группа ${n}`);
async function request(path, auth, payload, signal) {
  const headers = {};
  if (auth) headers.Authorization = `tma ${auth}`;
  if (payload !== undefined) headers['Content-Type'] = 'application/json';
  const response = await fetch(path, {
    method: payload === undefined ? 'GET' : 'POST',
    headers,
    body: payload === undefined ? undefined : JSON.stringify(payload),
    cache: 'no-store',
    signal,
  });
  const json = await response.json().catch(() => null);
  if (!response.ok)
    throw Object.assign(new Error(json?.error || 'Сервис временно недоступен. Попробуйте ещё раз.'), {
      status: response.status,
    });
  if (!json || typeof json !== 'object' || Array.isArray(json)) throw new Error('Ответ Lectro не получен.');
  return json;
}
function BotLink({ href = BOT, children = 'Открыть в Telegram', className = '' }) {
  return (
    <a className={className} href={href} target="_blank" rel="noopener noreferrer">
      {children}
      <ArrowUpRight size={14} />
    </a>
  );
}
function conferenceUrl(lesson, demo) {
  if (demo || !lesson?.join_url) return null;
  try {
    const url = new URL(lesson.join_url);
    if (url.protocol === 'https:' && !url.username && !url.password) return url.href;
  } catch {
    // An invalid source link must never replace the normal lesson details.
  }
  return null;
}
function countdown(startsAt, now) {
  const minutes = Math.ceil((Date.parse(startsAt) - now) / 60000);
  return minutes > 0 && minutes <= 90 ? `Через ${minutes} мин` : '';
}
function ConferenceLink({ lesson, href, className }) {
  const label =
    lesson.kind === 'lecture' ? 'Войти в лекцию' : lesson.kind === 'seminar' ? 'На семинар' : 'Подключиться';
  function open(event) {
    const webApp = window.Telegram?.WebApp;
    if (
      !webApp?.openLink ||
      event.defaultPrevented ||
      event.button !== 0 ||
      event.metaKey ||
      event.ctrlKey ||
      event.shiftKey ||
      event.altKey
    )
      return;
    try {
      webApp.openLink(href);
      event.preventDefault();
    } catch {
      // Clients without openLink support use the anchor's default action.
    }
  }
  return (
    <a className={className} href={href} target="_blank" rel="noopener noreferrer" onClick={open}>
      {label}
      <ArrowUpRight size={16} aria-hidden="true" />
    </a>
  );
}
function SelectionMark({ id, reduced }) {
  if (reduced) return null;
  return (
    <motion.span
      aria-hidden="true"
      className="lxSelectionMark"
      layoutId={id}
      initial={false}
      transition={{ type: 'spring', duration: 0.24, bounce: 0 }}
    />
  );
}

function Header({ tab, go, state, reduced }) {
  const indicatorId = useId();
  return (
    <>
      <div className="utility">
        <div className="wrap utilityInner">
          <span>
            <i className="statusLight" />
            {state ? (state.demo ? 'Режим просмотра' : 'Личный кабинет') : 'Учебное расписание'}
          </span>
          {state?.demo ? (
            <BotLink href={state.bot_url} />
          ) : (
            <span>{state?.now ? `${time(state.now)} МСК` : 'МСК'}</span>
          )}
        </div>
      </div>
      <header className="mast wrap">
        <button className="wordmark" onClick={() => go('schedule')} aria-label="Lectro, к расписанию">
          <img src="/lectro-wordmark.png" width="540" height="180" alt="" />
        </button>
        <motion.nav layoutRoot className="navigation lxSelectionTrack" aria-label="Основные разделы">
          {TAB.map(([key, label, Icon]) => (
            <button
              key={key}
              aria-current={tab === key ? 'page' : undefined}
              className={tab === key ? 'selected' : ''}
              onClick={() => go(key)}
            >
              {tab === key && <SelectionMark id={indicatorId} reduced={reduced} />}
              <Icon size={16} strokeWidth={1.7} />
              <span>{label}</span>
            </button>
          ))}
        </motion.nav>
      </header>
    </>
  );
}
function Hero({ state, go, chooseLesson, reduced }) {
  const now = Date.parse(state.now),
    next = state.next_lesson || null;
  const deadline = state.deadlines.find((item) => Date.parse(item.due_at) >= now);
  const current = next && Date.parse(next.starts_at) <= now && now < Date.parse(next.ends_at);
  const join = conferenceUrl(next, state.demo);
  const selected = state.courses.some((c) => c.selected !== null);
  const title = next
    ? current
      ? ['Сейчас', 'идёт пара']
      : ['Следующая', 'пара']
    : deadline
      ? ['Ближайший', 'дедлайн']
      : ['Моё', 'расписание'];
  const meta = next
    ? `${countdown(next.starts_at, now) || shortDate(next.starts_at)} · ${time(next.starts_at)}–${time(next.ends_at)} МСК`
    : deadline
      ? `${shortDate(deadline.due_at)} · ${time(deadline.due_at)} МСК`
      : longDate(state.today);
  return (
    <section className="hero">
      <Orb reduced={reduced} />
      <div className="wrap heroInner">
        <div className="heroCopy">
          <div className="heroMeta">
            <span />
            {meta}
          </div>
          <h1>
            {title.map((line, i) => (
              <React.Fragment key={line}>
                {i > 0 && <br />}
                {reduced ? (
                  line
                ) : (
                  <DecryptedText
                    text={line}
                    animateOn="view"
                    characters="/.:+01"
                    speed={24}
                    maxIterations={4}
                    loop={false}
                  />
                )}
              </React.Fragment>
            ))}
          </h1>
          <p>
            {next
              ? `${kind(next)} · ${next.course}`
              : deadline
                ? deadline.title
                : selected
                  ? 'В расписании пока нет предстоящих пар.'
                  : 'Выберите предметы и учебные группы для личного расписания.'}
          </p>
          <div className="heroActions">
            {join && <ConferenceLink lesson={next} href={join} className="heroButton" />}
            {next && state.demo && <BotLink href={state.bot_url} className="heroButton" />}
            <button
              className={next && (join || state.demo) ? 'heroSecondary' : 'heroButton'}
              onClick={() =>
                next
                  ? chooseLesson(next)
                  : deadline
                    ? go('deadlines')
                    : selected
                      ? document.getElementById('week')?.scrollIntoView({ block: 'start' })
                      : go('courses')
              }
            >
              {next ? 'О занятии' : deadline ? 'К дедлайнам' : selected ? 'К неделе' : 'Выбрать предметы'}
              <ArrowRight size={15} />
            </button>
          </div>
          {next && !state.demo && !join && (
            <p className="heroHint">Ссылка для подключения пока недоступна.</p>
          )}
        </div>
      </div>
    </section>
  );
}
function Empty({ children, action }) {
  return (
    <div className="emptyPanel">
      <p>{children}</p>
      {action}
    </div>
  );
}
function TextAction({ children, onClick }) {
  return (
    <button className="textAction" onClick={onClick}>
      {children}
      <ArrowRight size={15} />
    </button>
  );
}
function Material({ data, fallback }) {
  const [questionsOpen, setQuestionsOpen] = useState(false);
  const questionsId = React.useId();
  if (!data && !fallback) return <p className="muted">Материалы к занятию пока не найдены.</p>;
  const missing = fallback && !data?.links?.length;
  if (missing) data = { ...data, links: fallback.links };
  return (
    <div className="materialBody">
      {data.quiz && <QuizButton quiz={data.quiz} />}
      {missing && <p className="muted">Не удалось точно определить файлы занятия. Проверьте папку предмета.</p>}
      {data.bullets?.length > 0 && (
        <>
          <h4>Краткий конспект</h4>
          <ul>
            {data.bullets.map((b, i) => (
              <li key={i}>{b}</li>
            ))}
          </ul>
        </>
      )}
      {data.questions?.length > 0 && (
        <div className="questions">
          <button
            type="button"
            className="lectroQuestionToggle"
            id={`${questionsId}-trigger`}
            aria-controls={questionsId}
            aria-expanded={questionsOpen}
            onClick={() => setQuestionsOpen(value => !value)}
          >
            Вопросы для самопроверки <ChevronDown size={15} aria-hidden="true" />
          </button>
          <Disclosure id={questionsId} open={questionsOpen}>
            <ol>
              {data.questions.map((q, i) => (
                <li key={i}>{q}</li>
              ))}
            </ol>
          </Disclosure>
        </div>
      )}
      {data.links?.length > 0 && (
        <div className="resourceLinks">
          {data.links.map((link) => (
            <a key={link.url} href={link.url} target="_blank" rel="noopener noreferrer">
              {link.label}
              <ArrowUpRight size={15} />
            </a>
          ))}
        </div>
      )}
    </div>
  );
}
function LessonRow({ lesson, later, expanded, toggle, state, save, busy, calendarRequest }) {
  const panelId = React.useId();
  const l = lesson;
  const now = Date.parse(state.now);
  const join = later ? conferenceUrl(l, state.demo) : null;
  const timing = later && (Date.parse(l.starts_at) <= now ? 'Идёт сейчас' : countdown(l.starts_at, now));
  return (
    <article className={'lessonRow' + (expanded ? ' opened' : '')} id={'lesson-' + l.key}>
      <button
        className="lessonMain"
        id={`${panelId}-trigger`}
        aria-controls={panelId}
        aria-expanded={expanded}
        onClick={toggle}
      >
        <span className="lessonTime">
          <strong>{time(l.starts_at)}</strong>
          <small>{time(l.ends_at)}</small>
        </span>
        <span className="lessonName">
          <span className="lessonType">
            {kind(l)} <i /> {groupName(l.group_id)}
            {timing && (
              <>
                {' '}
                <i /> {timing}
              </>
            )}
          </span>
          <strong>{l.course}</strong>
          {term(l) && <small>{term(l)}</small>}
          {l.attended !== null && <small className="recorded">{l.attended ? 'Посещено' : 'Пропуск'}</small>}
        </span>
        <ChevronDown size={18} className="expandIcon" />
      </button>
      {join && (
        <div className="lessonJoin">
          <ConferenceLink lesson={l} href={join} className="solidButton" />
        </div>
      )}
      <Disclosure id={panelId} open={expanded}>
        <div className="lessonDetail">
          {later ? (
            <div className="connectionInfo">
              {state.demo ? (
                <BotLink href={state.bot_url} className="textAction" />
              ) : (
                !join && <p className="muted">Ссылка для подключения пока недоступна.</p>
              )}
              <p className="muted">Посещение можно отметить после окончания занятия.</p>
            </div>
          ) : state.demo ? (
            <BotLink href={state.bot_url} className="textAction">
              Отметить посещение в Telegram
            </BotLink>
          ) : (
            <div className="attend">
              <span>Вы были на занятии?</span>
              <div>
                {[
                  [true, 'Был(а)', Check],
                  [false, 'Пропустил(а)', X],
                ].map(([v, label, Icon]) => (
                  <button
                    key={label}
                    disabled={busy}
                    className={l.attended === v ? 'on' : ''}
                    aria-pressed={l.attended === v}
                    onClick={() =>
                      save(
                        '/api/attendance',
                        { key: l.key, revision: l.revision, attended: v, expected: l.attended ?? null },
                        'Отметка сохранена',
                      )
                    }
                  >
                    <Icon size={15} />
                    {label}
                  </button>
                ))}
              </div>
            </div>
          )}
          {!state.demo && l.calendar && l.kind === 'seminar' && Date.parse(l.calendar.starts_at) > now && (
            <CalendarSync seminar={l.calendar} current calendarRequest={calendarRequest} />
          )}
          {(l.materials || l.materials_fallback) && <Material data={l.materials} fallback={l.materials_fallback} />}
        </div>
      </Disclosure>
    </article>
  );
}
function DeadlineNotice({ state }) {
  const checked = state.deadlines_checked_at;
  if (!checked || Date.parse(state.now) - Date.parse(checked) < 24 * 60 * 60 * 1000) return null;
  return (
    <p className="notice">
      Сроки могли измениться. Последняя проверка — {shortDate(checked)}, {time(checked)} МСК.{' '}
      <a className="textAction" href={state.deadlines_url} target="_blank" rel="noopener noreferrer">
        Сверить с таблицей <ArrowUpRight size={14} aria-hidden="true" />
      </a>
    </p>
  );
}

function Schedule({ state, day, setDay, open, setOpen, go, save, busy, waiting, reduced, calendarRequest }) {
  const indicatorId = useId();
  const start = monday(day),
    end = shift(start, 6);
  const lessons = state.week_start === start ? state.lessons : [];
  const list = lessons.filter((l) => dateOf(l.starts_at) === day);
  const upcoming = state.deadlines.filter((d) => Date.parse(d.due_at) >= Date.parse(state.now)).slice(0, 3);
  return (
    <div className="wrap content scheduleGrid" id="week">
      <section className="scheduleMain">
        <div className="sectionHead">
          <div className="smallDate">
            {shortDate(dayTime(start))} — {shortDate(dayTime(end))}
          </div>
          <div className="weekControls">
            <button aria-label="Предыдущая неделя" onClick={() => setDay(shift(day, -7))}>
              <ChevronLeft size={17} />
            </button>
            <button onClick={() => setDay(state.today)}>Сегодня</button>
            <button aria-label="Следующая неделя" onClick={() => setDay(shift(day, 7))}>
              <ChevronRight size={17} />
            </button>
          </div>
        </div>
        <h2>Расписание недели</h2>
        <div className="weekStrip lxSelectionTrack" role="group" aria-label="Дни недели">
          {WEEKDAYS.map((wd, i) => {
            const d = shift(start, i),
              has = lessons.some((l) => dateOf(l.starts_at) === d);
            return (
              <button
                key={wd}
                onClick={() => {
                  setDay(d);
                  setOpen('');
                }}
                className={day === d ? 'active' : ''}
                aria-label={longDate(d) + (d === state.today ? ', сегодня' : '')}
                aria-pressed={day === d}
              >
                {day === d && <SelectionMark id={indicatorId} reduced={reduced} />}
                <span>{wd}</span>
                <strong>{Number(d.slice(-2))}</strong>
                <i className={has ? 'hasLessons' : ''} />
              </button>
            );
          })}
        </div>
        <div className="dayLabel">
          <h3>{longDate(day)}</h3>
          <span>МСК</span>
        </div>
        {waiting && state.week_start !== start ? (
          <p className="muted" role="status">
            Загрузка занятий…
          </p>
        ) : list.length ? (
          list.map((l) => (
            <LessonRow
              key={l.key}
              lesson={l}
              later={Date.parse(l.ends_at) > Date.parse(state.now)}
              expanded={l.key === open}
              toggle={() => setOpen(l.key === open ? '' : l.key)}
              state={state}
              save={save}
              busy={busy}
              calendarRequest={calendarRequest}
            />
          ))
        ) : (
          <Empty
            action={
              !state.courses.some((c) => c.selected !== null) && (
                <TextAction onClick={() => go('courses')}>Выбрать предметы</TextAction>
              )
            }
          >
            На этот день занятий в выбранных предметах нет.
          </Empty>
        )}
      </section>
      <aside className="rail">
        <SpotlightCard
          theme="light"
          className="railCard"
          spotlightColor="#dcebd4"
          intensity={0.18}
          spotlightSize={170}
          ambient={false}
          flare={false}
        >
          <div className="railHead">
            <Clock3 size={17} />
            <h3>Ближайшие дедлайны</h3>
          </div>
          <DeadlineNotice state={state} />
          {upcoming.length ? (
            upcoming.map((d) => (
              <div className="railItem" key={d.course + d.title + d.due_at}>
                <time>
                  {shortDate(d.due_at)} · {time(d.due_at)}
                </time>
                <strong>{d.title}</strong>
                <small>{d.course}</small>
              </div>
            ))
          ) : (
            <p className="muted">Предстоящих дедлайнов пока нет.</p>
          )}
          <TextAction onClick={() => go('deadlines')}>Все дедлайны</TextAction>
        </SpotlightCard>
      </aside>
    </div>
  );
}
function PageTitle({ title, extra }) {
  return (
    <div className="pageHead">
      <h1>{title}</h1>
      {extra}
    </div>
  );
}
function SeminarDate({ lesson, state, calendarRequest }) {
  const { seminar, calendar } = lesson;
  if (!state.demo && calendar && Date.parse(calendar.starts_at) > Date.parse(state.now)) {
    return <CalendarSync seminar={calendar} calendarRequest={calendarRequest} />;
  }
  if (!seminar) return null;
  return (
    <p className="seminarDate">
      <CalendarDays size={15} />
      Семинар после занятия · {shortDate(seminar.starts_at)}, {time(seminar.starts_at)} МСК
      {seminar.group_id ? ' · Группа ' + seminar.group_id : ''}
    </p>
  );
}
function Prep({ state, go, save, busy, deepRef, expanded, setExpanded, deepKey, assemble, calendarRequest }) {
  const rows = state.preparation || [];
  const next = state.next_seminar;
  const expandedSeminar = rows.find((row) => row.key === expanded)?.calendar;
  return (
    <section className="wrap content innerPage">
      <PageTitle title="Подготовка" />
      {state.demo ? (
        <div className="prepCalendar prepCalendarFeatured">
          <div className="prepCalendarSummary">
            <div className="prepCalendarInfo">
              <strong>Подготовка к семинару</strong>
              <p>Откройте Lectro в Telegram и выберите группу. Предложим время для подготовки до ближайшего семинара.</p>
            </div>
            <BotLink href={state.bot_url} className="solidButton" />
          </div>
        </div>
      ) : !next ? (
        <p className="notice">
          {state.courses.some((course) => course.selected !== null)
            ? 'В расписании выбранных групп пока нет будущих семинаров. Когда появится семинар, здесь можно будет выбрать время подготовки.'
            : 'Чтобы забронировать время подготовки, выберите предмет и группу в разделе «Предметы».'}
        </p>
      ) : next.key !== expandedSeminar?.key && Date.parse(next.starts_at) > Date.parse(state.now) && (
        <CalendarSync seminar={next} featured calendarRequest={calendarRequest} />
      )}
      {deepKey && !rows.some((l) => l.key === deepKey) && !state.demo && (
        <p className="notice">Лекция из напоминания сейчас недоступна в вашем списке пропусков.</p>
      )}
      {rows.length ? (
        <div className="readingList">
          {rows.map((l) => (
            <article key={l.key} ref={l.key === deepKey ? deepRef : undefined} className="readingCard">
              <button
                className="readingHead"
                id={`prep-panel-${l.key}-trigger`}
                aria-controls={`prep-panel-${l.key}`}
                aria-expanded={expanded === l.key}
                onClick={() => setExpanded(expanded === l.key ? '' : l.key)}
              >
                <span>
                  <span className="smallDate">
                    {shortDate(l.starts_at)} · {kind(l)} · {l.prepared ? 'Подготовлено' : 'Пропуск'}
                    {l.materials?.quiz && ' · Тренажёр'}
                  </span>
                  <strong>{term(l) || l.course}</strong>
                  {term(l) && <small>{l.course}</small>}
                </span>
                <ChevronDown size={20} className={expanded === l.key ? 'flip' : ''} />
              </button>
              <Disclosure id={`prep-panel-${l.key}`} open={expanded === l.key}>
                <div className="readContent">
                  <SeminarDate lesson={l} state={state} calendarRequest={calendarRequest} />
                  <Material data={l.materials} fallback={l.materials_fallback} />
                  <StudySheet lesson={l} courses={state.courses} assemble={assemble} />
                  {l.prepared ? (
                    <p className="completed">
                      <Check size={16} />
                      Подготовлено
                    </p>
                  ) : (
                    <button
                      className="solidButton"
                      disabled={busy}
                      onClick={() => save('/api/prepared', { key: l.key }, 'Подготовка отмечена')}
                    >
                      <Check size={16} />Я подготовился(ась)
                    </button>
                  )}
                </div>
              </Disclosure>
            </article>
          ))}
        </div>
      ) : !state.demo && (
        <Empty action={<TextAction onClick={() => go('schedule')}>В расписание</TextAction>}>
          Здесь появятся пропущенные занятия. Собрать лист без отметки о пропуске можно в библиотеке.
        </Empty>
      )}
    </section>
  );
}
function Library({ state, go, assemble, calendarRequest }) {
  const [expanded, setExpanded] = useState('');
  const [filter, setFilter] = useState('');
  const subjects = state.courses.filter((c) => c.selected != null);
  const active = subjects.some((c) => c.name === filter) ? filter : '';
  if (filter !== active) {
    setFilter('');
    setExpanded('');
  }
  const visible = (item) => !active || item.course === active;
  const folders = (state.course_folders || []).filter((item) => visible(item) || item.aliases?.includes(active));
  const reading = (state.library || []).filter(visible);
  return (
    <section className="wrap content innerPage">
      <PageTitle title="Библиотека" />
      {subjects.length > 1 && (
        <div className="subjectFilter">
          <select aria-label="Предмет в библиотеке" value={active} onChange={(e) => {
            setFilter(e.target.value);
            setExpanded('');
          }}>
            <option value="">Все предметы</option>
            {subjects.map((s) => <option key={s.name} value={s.name}>{s.name}</option>)}
          </select>
          <ChevronDown size={16} />
        </div>
      )}
      <div className="libraryGrid">
        <div>
          <h2 className="subhead">Материалы занятий</h2>
          {reading.length ? (
            reading.map((l) => {
              const key = l.lesson_key || [l.course, l.date, l.kind, l.group_id, l.title, l.links?.[0]?.url].join('|');
              const panelId = `library-panel-${encodeURIComponent(key)}`;
              return (
                <article className="readingCard" key={key}>
                  <button
                    className="readingHead"
                    id={`${panelId}-trigger`}
                    aria-controls={panelId}
                    aria-expanded={expanded === key}
                    onClick={() => setExpanded(expanded === key ? '' : key)}
                  >
                    <span>
                      <span className="smallDate">
                        {shortDate(dayTime(l.date))} · {l.bullets?.length ? 'Конспект' : 'Материалы'}
                        {l.quiz && ' · Тренажёр'}
                      </span>
                      <strong>{l.title}</strong>
                      <small>{l.course}</small>
                    </span>
                    <ChevronDown size={18} className={expanded === key ? 'flip' : ''} />
                  </button>
                  <Disclosure id={panelId} open={expanded === key}>
                    <div className="readContent">
                      <SeminarDate lesson={l} state={state} calendarRequest={calendarRequest} />
                      <Material data={l} />
                      {!state.demo && l.lesson_key && <StudySheet lesson={l} courses={state.courses} assemble={assemble} />}
                    </div>
                  </Disclosure>
                </article>
              );
            })
          ) : (
            <Empty>{folders.length ? 'Проверьте папку предмета. Отдельных файлов для выбранной группы пока нет.'
              : 'Для выбранных предметов материалы пока не найдены.'}</Empty>
          )}
        </div>
        <aside>
          <h2 className="subhead">Папки предметов</h2>
          {folders.length ? (
            folders.map((f) => (
              <a href={f.url} target="_blank" rel="noopener noreferrer" key={f.url} className="folderLink">
                <span>
                  <small>{f.module}</small>
                  <strong>{f.course}</strong>
                </span>
                <ArrowUpRight size={17} />
              </a>
            ))
          ) : (
            <Empty action={<TextAction onClick={() => go('courses')}>К предметам</TextAction>}>
              {subjects.length ? 'Папка для выбранного предмета пока не найдена на Диске.'
                : 'Доступные папки появятся после выбора предметов.'}
            </Empty>
          )}
        </aside>
      </div>
    </section>
  );
}
function Deadlines({ state, reduced }) {
  const indicatorId = useId();
  const [past, setPast] = useState(false);
  const due = (state.deadlines || [])
    .filter((d) => Date.parse(d.due_at) < Date.parse(state.now) === past)
    .sort((a, b) => (past ? -1 : 1) * (Date.parse(a.due_at) - Date.parse(b.due_at)));
  return (
    <section className="wrap content innerPage">
      <PageTitle title="Дедлайны" />
      <DeadlineNotice state={state} />
      <div className="switcher lxSelectionTrack" role="group" aria-label="Период дедлайнов">
        {[false, true].map((showPast) => (
          <button key={String(showPast)} onClick={() => setPast(showPast)} aria-pressed={past === showPast}>
            {past === showPast && <SelectionMark id={indicatorId} reduced={reduced} />}
            {showPast ? 'Прошедшие' : 'Предстоящие'}
          </button>
        ))}
      </div>
      {due.length ? (
        due.map((d) => (
          <article className="deadlineRow" key={d.course + d.title + d.due_at}>
            <time>
              <strong>{shortDate(d.due_at)}</strong>
              <small>{time(d.due_at)} МСК</small>
            </time>
            <div>
              <strong>{d.title}</strong>
              <small>{d.course}</small>
            </div>
            <a
              href={d.source_url}
              target="_blank"
              rel="noopener noreferrer"
              aria-label={'Открыть источник дедлайна ' + d.title}
            >
              <ArrowUpRight size={18} />
            </a>
          </article>
        ))
      ) : (
        <Empty>
          {past
            ? 'Для выбранных предметов нет прошедших дедлайнов.'
            : 'Предстоящих дедлайнов для выбранных предметов пока нет.'}
        </Empty>
      )}
    </section>
  );
}
function Courses({ state, save, busy }) {
  const reminder = state.class_reminders_enabled;
  const hasPreference = !state.demo && typeof reminder === 'boolean';
  return (
    <section className="wrap content innerPage">
      <PageTitle title="Мои предметы" />
      <p className="intro">
        Выберите группу для каждого предмета. В расписании будут её пары и общие занятия потока.
      </p>
      {state.demo && (
        <div className="demoLine">
          Для выбора групп и настройки напоминаний откройте бота.
          <BotLink href={state.bot_url} />
        </div>
      )}
      <div className="classReminderRow">
        <div>
          <span id="class-reminder-name">Напоминания о занятиях</span>
          <small id="class-reminder-time">За 10 минут до пары</small>
        </div>
        {hasPreference ? (
          <label className="classReminderControl">
            <span aria-hidden="true">{busy ? 'Обновляем…' : reminder ? 'Вкл.' : 'Выкл.'}</span>
            <input
              type="checkbox"
              role="switch"
              aria-labelledby="class-reminder-name"
              aria-describedby="class-reminder-time"
              checked={reminder}
              disabled={busy}
              onChange={(e) => save('/api/class-reminders', { enabled: e.target.checked }, 'Настройка напоминаний сохранена')}
            />
          </label>
        ) : (
          <small>{state.demo ? 'Только в Telegram' : 'Настройка недоступна'}</small>
        )}
      </div>
      {state.courses.length ? (
        state.courses.map((c) => (
          <label key={c.name} className="courseRow">
            <span>{c.name}</span>
            <span className="selectWrap">
              <select
                disabled={state.demo || busy}
                value={c.selected ?? 'off'}
                onChange={(e) =>
                  save(
                    '/api/subscription',
                    { course: c.name, group: e.target.value === 'off' ? null : Number(e.target.value) },
                    'Выбор предмета сохранён',
                  )
                }
              >
                <option value="off">Не выбран</option>
                <option value="0">Только общие</option>
                {c.groups.map((n) => (
                  <option key={n} value={n}>
                    Группа {n}
                  </option>
                ))}
              </select>
              <ChevronDown size={14} />
            </span>
          </label>
        ))
      ) : (
        <Empty>Список предметов появится после обновления расписания.</Empty>
      )}
    </section>
  );
}

function SaveNotice({ toast, reduced, dismiss }) {
  const present = useIsPresent();
  return (
    <motion.div
      className={'toast' + (toast.bad ? ' bad' : '')}
      role={toast.bad ? 'alert' : 'status'}
      aria-hidden={!present || undefined}
      inert={!present}
      initial={reduced ? false : { opacity: 0, y: 7 }}
      animate={{ opacity: 1, y: 0 }}
      exit={{ opacity: 0, y: reduced ? 0 : 4 }}
      transition={{ duration: reduced ? 0 : present ? 0.18 : 0.12, ease: [0.2, 0.75, 0.25, 1] }}
    >
      {toast.bad ? <X size={15} /> : <Check className="savedTick" size={15} />}
      {toast.message}
      <button aria-label="Закрыть сообщение" onClick={dismiss}>
        <X size={15} />
      </button>
    </motion.div>
  );
}

export default function App({ auth }) {
  const [{ tab, deepKey, rid }, setRoute] = useState(() => readView(location.search));
  const [prepOpen, setPrepOpen] = useState(deepKey || ''),
    [open, setOpen] = useState('');
  const deepRef = useRef(null),
    openedRef = useRef(null),
    scrolled = useRef(false);
  const [state, setState] = useState(null),
    [day, setDay] = useState(null),
    [loading, setLoading] = useState(true),
    [busy, setBusy] = useState(false),
    [error, setError] = useState(null),
    [toast, setToast] = useState(null),
    [reload, setReload] = useState(0);
  const [reduced, setReduced] = useState(
    () => window.matchMedia('(prefers-reduced-motion: reduce)').matches,
  );
  const week = day ? monday(day) : '';
  const locked = useRef(false),
    jump = useRef(null),
    stateRead = useRef(null);
  const refreshState = useCallback(() => {
    stateRead.current?.abort();
    setLoading(true);
    setReload((n) => n + 1);
  }, []);
  const syncRoute = useCallback(() => {
    const route = readView(location.search);
    if (route.tab === 'courses') refreshState();
    if (route.tab === 'prep') {
      scrolled.current = false;
      setPrepOpen(route.deepKey || '');
    }
    setRoute(route);
  }, [refreshState]);
  const go = (key) => {
    if (key !== tab || deepKey) {
      history.pushState(null, '', viewPath(key));
      syncRoute();
    }
    window.scrollTo({ top: 0, behavior: 'instant' });
  };
  useEffect(() => {
    const refresh = () => {
      if (document.visibilityState === 'visible') refreshState();
    };
    const timer = setInterval(refresh, 60000);
    const webApp = window.Telegram?.WebApp;
    webApp?.onEvent?.('activated', refresh);
    window.addEventListener('focus', refresh);
    window.addEventListener('popstate', syncRoute);
    document.addEventListener('visibilitychange', refresh);
    return () => {
      clearInterval(timer);
      webApp?.offEvent?.('activated', refresh);
      window.removeEventListener('focus', refresh);
      window.removeEventListener('popstate', syncRoute);
      document.removeEventListener('visibilitychange', refresh);
    };
  }, [refreshState, syncRoute]);
  useEffect(() => {
    window.Telegram?.WebApp?.ready?.();
    window.Telegram?.WebApp?.expand?.();
    const q = window.matchMedia('(prefers-reduced-motion: reduce)');
    const change = () => setReduced(q.matches);
    q.addEventListener?.('change', change);
    return () => q.removeEventListener?.('change', change);
  }, []);
  useEffect(() => {
    if (tab === 'metrics') return;
    const controller = new AbortController();
    stateRead.current = controller;
    setLoading(true);
    setError(null);
    request(
      '/api/state' + (week ? '?date=' + encodeURIComponent(week) : ''),
      auth,
      undefined,
      controller.signal,
    )
      .then((result) => {
        if (controller.signal.aborted) return;
        if (!result.week_start || !result.today || !result.now ||
            ![result.lessons, result.courses, result.deadlines, result.preparation, result.library].every(Array.isArray)) {
          throw new Error('Неполное расписание');
        }
        setState(result);
      })
      .catch((e) => {
        if (controller.signal.aborted) return;
        if (e.status === 401 || e.status === 403) setState(null);
        setError(e.status ? e : new Error('Нет связи с Lectro. Проверьте подключение и повторите попытку.'));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });
    return () => controller.abort();
  }, [week, reload, auth, tab === 'metrics']);
  useEffect(() => {
    if (!toast) return;
    const id = setTimeout(() => setToast(null), 5500);
    return () => clearTimeout(id);
  }, [toast]);
  useEffect(() => {
    if (tab !== 'schedule' || !jump.current || !state || loading) return;
    const el = document.getElementById('lesson-' + jump.current);
    if (el) {
      el.scrollIntoView({ block: 'center', behavior: reduced ? 'instant' : 'smooth' });
      jump.current = null;
    }
  }, [loading, state, tab, open, day, reduced]);
  useEffect(() => {
    if (
      tab !== 'prep' ||
      !deepKey ||
      state?.demo !== false ||
      !state.preparation.some((l) => l.key === deepKey) ||
      prepOpen !== deepKey ||
      !deepRef.current
    )
      return;
    const target = deepRef.current;
    if (!scrolled.current) {
      target.scrollIntoView({ block: 'start' });
      scrolled.current = true;
    }
    if (!rid || !auth || openedRef.current === rid) return;
    const record = () => {
      if (openedRef.current === rid) return;
      openedRef.current = rid;
      request('/api/prep-open', auth, { key: deepKey, rid }).catch(() => {
        if (openedRef.current === rid) openedRef.current = null;
      });
    };
    if (!('IntersectionObserver' in window)) {
      const r = target.getBoundingClientRect();
      if (r.top < innerHeight && r.bottom > 0) record();
      return;
    }
    const observer = new IntersectionObserver(
      (entries) => {
        if (entries.some((e) => e.isIntersecting)) {
          record();
          observer.disconnect();
        }
      },
      { threshold: 0 },
    );
    observer.observe(target);
    return () => observer.disconnect();
  }, [tab, state, deepKey, rid, auth, prepOpen]);
  const save = async (path, data, message) => {
    if (!state || state.demo || loading || locked.current) return;
    const reminder = path === '/api/class-reminders';
    locked.current = true;
    setBusy(true);
    try {
      const result = await request(path, auth, data);
      if (reminder) {
        if (result?.enabled !== data.enabled) throw new Error('Состояние не подтверждено');
        setState((current) => ({ ...current, class_reminders_enabled: result.enabled }));
      } else if (result.ok !== true) throw new Error('Изменение не подтверждено');
      setToast({ message });
      refreshState();
    } catch (e) {
      const failure = e.status ? e.message : 'Ответ не получен. Проверяем, сохранилось ли изменение.';
      setToast({ message: failure, bad: true });
      // The write may have succeeded even when its response was lost.
      refreshState();
    } finally {
      locked.current = false;
      setBusy(false);
    }
  };
  const assemble = (key) => request('/api/study-sheet', auth, { key });
  const calendarRequest = useCallback(
    (action, data, signal) => request('/api/calendar-' + action, auth, data, signal),
    [auth],
  );
  const quizRequest = useCallback(
    (action, data, signal) => request('/api/quiz-' + action, auth, data, signal),
    [auth],
  );
  const chooseLesson = (l) => {
    const d = dateOf(l.starts_at);
    setDay(d);
    setOpen(l.key);
    jump.current = l.key;
    if ((day || state?.today) === d && open === l.key)
      document
        .getElementById('lesson-' + l.key)
        ?.scrollIntoView({ block: 'center', behavior: reduced ? 'instant' : 'smooth' });
  };
  const focusDay = day || state?.today;
  // Keep mounted controls and their drafts on transient background failures.
  const stale = error && state && (!week || week === state.week_start) && (!error.status || error.status >= 500);
  return (
    <QuizProvider request={quizRequest}>
      <a className="skipLink" href="#mainContent">
        К содержанию
      </a>
      <Header tab={tab} go={go} state={state} reduced={reduced} />
      <main id="mainContent">
        {stale && tab !== 'metrics' && (
          <div className="wrap">
            <p className="notice" role="alert">
              Не удалось обновить расписание. Показываем последние загруженные данные.{' '}
              <button className="textAction" onClick={refreshState}><RotateCw size={14} />Повторить</button>
            </p>
          </div>
        )}
        {tab === 'metrics' ? (
          <div className="metricsSurface">
            <Analytics onSchedule={() => go('schedule')} />
          </div>
        ) : error && !stale ? (
          <section className="wrap content feedback">
            <h1>Не удалось открыть расписание</h1>
            <p role="alert">{error.message || 'Проверьте соединение и повторите попытку.'}</p>
            <button className="solidButton" onClick={() => setReload((n) => n + 1)}>
              <RotateCw size={15} />
              Повторить
            </button>
            {error.status === 401 && <BotLink className="textAction" />}
          </section>
        ) : !state ? (
          <section className="wrap content feedback" role="status">
            Загрузка расписания…
          </section>
        ) : tab === 'schedule' ? (
          <>
            <Hero state={state} go={go} chooseLesson={chooseLesson} reduced={reduced} />
            <Schedule
              calendarRequest={calendarRequest}
              state={state}
              reduced={reduced}
              day={focusDay}
              setDay={setDay}
              open={open}
              setOpen={setOpen}
              go={go}
              save={save}
              busy={busy || loading}
              waiting={loading}
            />
          </>
        ) : tab === 'prep' ? (
          <Prep
            calendarRequest={calendarRequest}
            assemble={assemble}
            state={state}
            go={go}
            save={save}
            busy={busy || loading}
            expanded={prepOpen}
            setExpanded={setPrepOpen}
            deepRef={deepRef}
            deepKey={deepKey}
          />
        ) : tab === 'library' ? (
          <Library state={state} go={go} assemble={assemble} calendarRequest={calendarRequest} />
        ) : tab === 'deadlines' ? (
          <Deadlines state={state} reduced={reduced} />
        ) : (
          <Courses state={state} save={save} busy={busy || loading} />
        )}
      </main>
      <footer className="wrap foot">
        <span>LECTRO</span>
        <button onClick={() => go(tab === 'metrics' ? 'schedule' : 'metrics')}>
          {tab === 'metrics' ? 'В расписание' : 'Статистика проекта'}
          <ArrowUpRight size={13} />
        </button>
      </footer>
      <AnimatePresence initial={false}>
        {toast && <SaveNotice key="save-notice" toast={toast} reduced={reduced} dismiss={() => setToast(null)} />}
      </AnimatePresence>
    </QuizProvider>
  );
}
