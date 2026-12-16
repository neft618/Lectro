import { useState } from 'react';
import { ArrowUpRight, Check, Copy, Download, FileText, RotateCw } from 'lucide-react';

function external(event) {
  const app = window.Telegram?.WebApp;
  if (!app?.openLink || event.metaKey || event.ctrlKey || event.shiftKey || event.altKey) return;
  try {
    app.openLink(event.currentTarget.href, { try_instant_view: false });
    event.preventDefault();
  } catch {
    // Older clients can still follow the link.
  }
}

function download(sheet) {
  const bytes = Uint8Array.from(atob(sheet.docx), (ch) => ch.charCodeAt(0));
  const file = new Blob([bytes], { type: 'application/vnd.openxmlformats-officedocument.wordprocessingml.document' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(file);
  a.download = sheet.title.replace(/[\\/:*?"<>|]/g, '-').slice(0, 100) + '.docx';
  a.click();
  setTimeout(() => URL.revokeObjectURL(a.href), 30000);
}

export default function StudySheet({ lesson, courses, assemble }) {
  // The same common lecture can lead to different seminars for different groups.
  // Discard the old file, clipboard and pending response only when its inputs change.
  const group = courses.find((course) => course.name === lesson.course)?.selected;
  const context = JSON.stringify([
    group, lesson.key || lesson.lesson_key, lesson.revision, lesson.starts_at, lesson.title,
    lesson.seminar, lesson.materials, lesson.materials_fallback, lesson.links, lesson.bullets, lesson.questions,
  ]);
  return <SheetActions key={context} lesson={lesson} assemble={assemble} />;
}

function SheetActions({ lesson, assemble }) {
  const [sheet, setSheet] = useState(null);
  const [error, setError] = useState('');
  const [pending, setPending] = useState(false);
  const [copied, setCopied] = useState(false);
  const url = lesson.document_url || sheet?.document_url;
  const key = lesson.key || lesson.lesson_key;
  const build = async () => {
    setPending(true);
    setError('');
    try {
      setSheet(await assemble(key));
      setCopied(false);
    } catch (e) {
      setError(e.status ? e.message : 'Нет связи с Lectro. Попробуйте ещё раз.');
    } finally {
      setPending(false);
    }
  };
  const copy = async () => {
    setError('');
    try {
      if (navigator.clipboard?.write && window.ClipboardItem) {
        await navigator.clipboard.write([new ClipboardItem({
          'text/plain': new Blob([sheet.text], {type: 'text/plain'}),
          'text/html': new Blob([sheet.html], {type: 'text/html'}),
        })]);
      } else {
        await navigator.clipboard.writeText(sheet.text);
      }
      setCopied(true);
    } catch {
      setError('Копирование недоступно. Скачайте лист в формате DOCX.');
    }
  };
  if (!key) return null;
  return (
    <div className="studySheet" aria-busy={pending}>
      <div className="studySheetTitle"><FileText size={17} />Лист подготовки</div>
      {url ? (
        <a className="solidButton" href={url} onClick={external} target="_blank" rel="noopener noreferrer">
          Открыть в Google Docs <ArrowUpRight size={15} />
        </a>
      ) : sheet ? (
        <>
          {sheet.ticket ? (
            <a className="solidButton" href={'/study#' + sheet.ticket} onClick={external} target="_blank" rel="noopener noreferrer">
              Сохранить в Google Docs <ArrowUpRight size={15} />
            </a>
          ) : (
            <p className="muted">Лист готов. Для работы в Google Docs загрузите DOCX или скопируйте текст в новый документ.</p>
          )}
          <div className="sheetActions">
            <button type="button" onClick={() => download(sheet)}><Download size={15} />Скачать DOCX</button>
            <button type="button" onClick={copy}>
              {copied ? <><Check size={15} />Скопировано</> : <><Copy size={15} />Копировать</>}
            </button>
            {copied && <a href="https://docs.google.com/document/create" onClick={external} target="_blank" rel="noopener noreferrer">
              Новый документ <ArrowUpRight size={14} /></a>}
          </div>
          {sheet.ticket && <button className="sheetRenew" type="button" disabled={pending} onClick={build}>
            <RotateCw size={13} />{pending ? 'Обновляем…' : 'Обновить ссылку'}</button>}
        </>
      ) : (
        <>
          <p className="muted">
            {lesson.bullets?.length || lesson.materials?.bullets?.length
              ? 'Конспект, вопросы, ссылки и план подготовки в одном документе.'
              : 'Даты, место для заметок и план подготовки в одном документе.'}
          </p>
          <button type="button" className="solidButton" disabled={pending} onClick={build}>
            {pending ? 'Собираем…' : error ? 'Повторить' : 'Собрать материалы'}
          </button>
        </>
      )}
      {error && <p role="alert">{error}</p>}
    </div>
  );
}
