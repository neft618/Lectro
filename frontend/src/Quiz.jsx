import { createContext, useContext, useLayoutEffect, useRef, useState } from 'react';
import { ArrowLeft, ArrowRight, BookOpen, Check, ListChecks, LoaderCircle, RotateCw, X } from 'lucide-react';
import { advanceQuiz, beginQuiz, hasPractice, readNotes, showFeedback } from './quizFlow.js';
import './quiz.css';

const OpenQuiz = createContext(null);
const levels = { basic: 'Базовый', medium: 'Средний', hard: 'Сложный' };
const MATERIAL_TIMEOUT = 120000;

// Keep the dialog outside animated disclosures and independent of background schedule refreshes.
export function QuizProvider({ request, children }) {
  const [quiz, setQuiz] = useState(null);
  return (
    <OpenQuiz.Provider value={setQuiz}>
      {children}
      {quiz && <QuizDialog quiz={quiz} request={request} dismiss={() => setQuiz(null)} />}
    </OpenQuiz.Provider>
  );
}

export function QuizButton({ quiz }) {
  const open = useContext(OpenQuiz);
  return (
    <div className="quizLaunch">
      <button type="button" className="solidButton" aria-haspopup="dialog" onClick={() => open(quiz)}>
        <ListChecks size={17} aria-hidden="true" /> Проверить знания
      </button>
      <span>{quiz.mode === 'ai' ? 'ИИ-тренажёр' : 'Готовые вопросы'}</span>
    </div>
  );
}

function Options({ legend, values, active, onChange, disabled }) {
  if (values.length === 1) {
    return <p className="quizFixedOption">{legend} — {levels[active] || active}</p>;
  }
  return (
    <fieldset className="quizOptions" disabled={disabled}>
      <legend>{legend}</legend>
      <div>
        {values.map((value) => (
          <label key={value}>
            <input type="radio" name={legend} value={value} checked={value === active} onChange={() => onChange(value)} />
            <span>{levels[value] || value}</span>
          </label>
        ))}
      </div>
    </fieldset>
  );
}

function Question({ session, disabled, choose }) {
  const { question, count, choice, feedback } = session;
  const right = feedback?.correct === choice;
  return (
    <>
      <div className="quizProgress">
        <span>Вопрос {question.index + 1} из {count}</span>
        <progress value={question.index + 1} max={count} aria-label="Ход теста" />
      </div>
      <h2 className="quizQuestion" id="quiz-question">{question.text}</h2>
      <div className="quizAnswers" role="radiogroup" aria-labelledby="quiz-question">
        {question.choices.map((option, i) => {
          const correct = feedback?.correct === i;
          const wrong = feedback && choice === i && !correct;
          return (
            <label key={i} className={correct ? 'isCorrect' : wrong ? 'isWrong' : ''}>
              <input type="radio" name="answer" checked={choice === i} onChange={() => choose(i)}
                     disabled={disabled || Boolean(feedback)} />
              <span>
                <b aria-hidden="true">{'АБВГ'[i]}</b>
                <span>{option}</span>
                {correct && <Check size={18} aria-label="Верный ответ" />}
                {wrong && <X size={18} aria-label="Ваш ответ неверен" />}
              </span>
            </label>
          );
        })}
      </div>
      {feedback && (
        <section className="quizFeedback" tabIndex={-1} aria-labelledby="quiz-verdict">
          <h3 id="quiz-verdict" className={right ? 'isCorrect' : 'isWrong'}>
            {right ? 'Верно' : 'Неверно. Правильный ответ — ' + question.choices[feedback.correct]}
          </h3>
          <p>{feedback.explanation}</p>
          <details onToggle={({ currentTarget }) => {
            if (currentTarget.open) currentTarget.scrollIntoView({ block: 'nearest' });
          }}>
            <summary><BookOpen size={15} aria-hidden="true" /> {feedback.source_label || 'Из конспекта'}</summary>
            <blockquote>{feedback.source_text}</blockquote>
          </details>
        </section>
      )}
    </>
  );
}

function Results({ summary }) {
  return (
    <>
      <h2 className="quizScore">
        <strong>{Math.round(summary.score / summary.count * 100)}%</strong>
        <span>Верно {summary.score} из {summary.count}</span>
      </h2>
      <ul className="quizTopics" aria-label="Результаты по темам">
        {summary.topics.map(({ topic, correct, total }, index) => (
          <li key={index}>
            {correct === total
              ? <Check className="isCorrect" size={17} aria-label="Без ошибок" />
              : <RotateCw className="isWrong" size={15} aria-label="Стоит повторить" />}
            {topic}
            <span>{correct} из {total}</span>
          </li>
        ))}
      </ul>
      <p className="quizAdvice">{summary.recommendation}</p>
    </>
  );
}

function ReadingList({ notes, title, pending, error, retry, back, prebuilt }) {
  return (
    <>
      <div className="quizBody" tabIndex={-1}>
        <h2 className="quizHeading">{title}</h2>
        {pending && (
          <p role="status"><LoaderCircle size={16} aria-hidden="true" />{pending}</p>
        )}
        {error && <p role="alert">{error}</p>}
        {notes && (
          <>
            <p className="muted">{notes.label} · {prebuilt ? 'Ключевые тезисы' : 'Фрагменты для подготовки'}</p>
            <ol className="quizFragments">
              {notes.fragments.map((text, index) => <li key={index}>{text}</li>)}
            </ol>
          </>
        )}
      </div>
      <div className="quizFooter">
        <button type="button" className="solidButton" onClick={back}>
          <ArrowLeft size={16} aria-hidden="true" /> Вернуться к тесту
        </button>
        {error && <button type="button" className="textAction" onClick={retry}>Повторить загрузку</button>}
      </div>
    </>
  );
}

function QuizDialog({ quiz, request, dismiss }) {
  const prebuilt = quiz.prebuilt === true;
  const material = quiz.material_label || (prebuilt ? 'Конспект' : '');
  const difficulties = quiz.difficulties || Object.keys(levels);
  const [count, setCount] = useState(quiz.lengths[0]);
  const [difficulty, setDifficulty] = useState(
    quiz.mode !== 'ai' ? 'basic' : difficulties.includes('medium') ? 'medium' : difficulties[0],
  );
  const [session, setSession] = useState(null);
  const [pending, setPending] = useState('');
  const [error, setError] = useState('');
  const [reading, setReading] = useState(false);
  const [notes, setNotes] = useState(null);
  const [notesError, setNotesError] = useState('');
  const readButton = useRef(null);
  const returning = useRef(false);
  const active = useRef(null);
  const dialog = useRef(null);
  const body = useRef(null);
  const { question, choice, feedback, summary, review } = session || {};
  const ai = (session?.mode || quiz.mode) === 'ai';

  useLayoutEffect(() => {
    const node = dialog.current;
    node.showModal();
    return () => {
      active.current?.abort();
      active.current = null;
      node.close();
    };
  }, []);

  useLayoutEffect(() => {
    const area = body.current;
    const target = feedback ? area.querySelector('.quizFeedback') : area;
    target.focus({ preventScroll: true });
    area.scrollTop = feedback ? target.offsetTop - 12 : 0;
  }, [question, feedback, summary]);

  useLayoutEffect(() => {
    if (reading) dialog.current.querySelector('.quizBody:not([hidden])').focus();
    else if (returning.current) {
      readButton.current?.focus({ preventScroll: true });
      returning.current = false;
    }
  }, [reading]);

  async function send(action, payload) {
    if (active.current) return;
    const controller = new AbortController();
    active.current = controller;
    const timer = setTimeout(() => controller.abort(), action === 'answer' ? 20000 : MATERIAL_TIMEOUT);
    const fail = action === 'notes' ? setNotesError : setError;
    if (action === 'notes') {
      setPending(prebuilt ? 'Загружаем тезисы…' : 'Загружаем материал. Это может занять до двух минут.');
    } else if (action === 'answer') {
      setPending('Проверяем ответ…');
    } else {
      setPending(ai && !prebuilt && payload.mode !== 'practice'
        ? 'Готовим вопросы. Это может занять до двух минут.' : 'Загружаем вопросы…');
    }
    fail('');
    try {
      const result = await request(action, payload, controller.signal);
      if (active.current === controller) {
        if (action === 'notes') setNotes(readNotes(result));
        else setSession(action === 'answer' ? showFeedback(session, result) : beginQuiz(result, action === 'review'));
      }
    } catch (e) {
      if (active.current === controller) {
        fail(e.status ? e.message : 'Не удалось получить ответ от Lectro. Попробуйте ещё раз.');
      }
    } finally {
      clearTimeout(timer);
      if (active.current === controller) {
        active.current = null;
        setPending('');
      }
    }
  }

  function study() {
    setReading(true);
    if (!notes) send('notes', { source: quiz.source });
  }

  function backToTest() {
    active.current?.abort();
    active.current = null;
    setPending('');
    returning.current = true;
    setReading(false);
  }

  function restart() {
    setError('');
    setSession(null);
  }

  const title = summary ? 'Результат' : review ? 'Работа над ошибками' : ai ? 'ИИ-тренажёр' : 'Готовые вопросы';
  return (
    <dialog className="quizDialog" ref={dialog} aria-labelledby="quiz-title"
            onCancel={(event) => {
              if (!reading) return dismiss();
              event.preventDefault();
              backToTest();
            }}>
      <div className="quizHeader">
        <span id="quiz-title">
          {reading ? <><BookOpen size={18} aria-hidden="true" />Материал лекции</>
            : <><ListChecks size={18} aria-hidden="true" />{title}</>}
        </span>
        <button type="button" aria-label={reading ? 'Закрыть материал' : 'Закрыть тренажёр'}
                onClick={reading ? backToTest : dismiss}><X size={20} /></button>
      </div>
      {reading && (
        <ReadingList notes={notes} title={quiz.title} pending={pending} error={notesError}
                     retry={study} back={backToTest} prebuilt={prebuilt} />
      )}
      <div className="quizBody" tabIndex={-1} ref={body} hidden={reading}>
        {!session ? (
          <>
            <h2 className="quizHeading">{quiz.title}</h2>
            {prebuilt ? (
              <p className="muted">
                Тесты составлены ИИ заранее по материалам лекции. Можно сначала изучить ключевые тезисы
                или сразу пройти тест с разбором ответов.
              </p>
            ) : material ? (
              <p className="muted">
                Можно сначала прочитать фрагменты лекции или сразу пройти тест с разбором ответов.
                {ai && ' Для составления вопросов Lectro передаст в OpenAI фрагменты материала без данных вашего аккаунта.'}
              </p>
            ) : (
              <p className="muted">
                {ai ? 'ИИ составит тест по конспекту. ' : 'В тесте 5 заранее подготовленных вопросов. '}
                После каждого ответа вы увидите объяснение и сможете свериться с конспектом.
              </p>
            )}
            {material && (
              <button type="button" className="quizStudy" aria-label="Изучить материал"
                      ref={readButton} disabled={Boolean(pending)} onClick={study}>
                <BookOpen size={18} aria-hidden="true" />
                <span>Изучить материал<small>{material}{prebuilt && ' · Ключевые тезисы'}</small></span>
                <ArrowRight size={16} aria-hidden="true" />
              </button>
            )}
            {ai && (
              <>
                <Options legend="Количество вопросов" values={quiz.lengths} active={count}
                         onChange={setCount} disabled={Boolean(pending)} />
                <Options legend="Уровень сложности" values={difficulties} active={difficulty}
                         onChange={setDifficulty} disabled={Boolean(pending)} />
              </>
            )}
          </>
        ) : summary ? (
          <Results summary={summary} />
        ) : (
          <Question session={session} disabled={Boolean(pending || error)}
                    choose={(value) => setSession({ ...session, choice: value })} />
        )}
        {session && material && (
          <button type="button" ref={readButton} className="textAction quizReadAgain"
                  disabled={Boolean(pending)} onClick={study}>
            <BookOpen size={16} aria-hidden="true" /> Перечитать материал
          </button>
        )}
      </div>
      <div className="quizFooter" hidden={reading}>
        {error && <p role="alert">{error}</p>}
        {pending ? (
          <span role="status">
            <LoaderCircle size={16} aria-hidden="true" />
            {pending}
          </span>
        ) : !session ? (
          <>
            <button type="button" className="solidButton"
                    onClick={() => send('start', { source: quiz.source, count, difficulty, mode: quiz.mode })}>
              {error ? 'Повторить' : 'Начать тест'} <ArrowRight size={16} aria-hidden="true" />
            </button>
            {error && ai && hasPractice(quiz) && (
              <button type="button" className="textAction"
                      onClick={() => send('start', { source: quiz.source, count: 5, difficulty: 'basic', mode: 'practice' })}>
                Пройти 5 готовых вопросов
              </button>
            )}
          </>
        ) : summary ? (
          <>
            {summary.review_count > 0 && (
              <button type="button" className="solidButton" onClick={() => send('review', { attempt: session.attempt })}>
                {error ? 'Повторить' : 'Поработать над ошибками'} <ArrowRight size={16} aria-hidden="true" />
              </button>
            )}
            <button type="button" className={summary.review_count ? 'textAction' : 'solidButton'} onClick={restart}>
              <RotateCw size={15} aria-hidden="true" /> Пройти заново
            </button>
            {!summary.review_count && (
              <button type="button" className="textAction" onClick={dismiss}>
                {material ? 'Закрыть' : 'К материалам'}
              </button>
            )}
          </>
        ) : feedback ? (
          <button type="button" className="solidButton" onClick={() => setSession(advanceQuiz(session))}>
            {feedback.summary ? 'Показать результат' : 'Следующий вопрос'} <ArrowRight size={16} aria-hidden="true" />
          </button>
        ) : (
          <>
            <button type="button" className="solidButton" disabled={choice === null}
                    onClick={() => send('answer', { attempt: session.attempt, index: question.index, choice })}>
              {error ? 'Повторить отправку' : 'Ответить'} <ArrowRight size={16} aria-hidden="true" />
            </button>
            {error && <button type="button" className="textAction" onClick={restart}>Начать заново</button>}
          </>
        )}
      </div>
    </dialog>
  );
}
