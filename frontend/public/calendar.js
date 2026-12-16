// Remove the one-time handoff before loading Google Identity Services.
const ticket = location.hash.slice(1);
history.replaceState(null, '', location.pathname);
window.addEventListener('hashchange', () => { if (location.hash) location.reload(); });
const byId = (id) => document.getElementById(id);
const heading = byId('heading');
const message = byId('status');
const book = byId('book');
const manual = byId('manual');
const draft = byId('draft');
const confirmNew = byId('confirm');
const reuse = byId('reuse');
const calendarId = byId('calendarId');
calendarId.oninput = () => { confirmNew.checked = false; };
confirmNew.onchange = () => { if (confirmNew.checked) calendarId.value = ''; };
const scope = 'https://www.googleapis.com/auth/calendar.app.created';
const zone = { timeZone: 'Europe/Moscow' };
const date = new Intl.DateTimeFormat('ru-RU', { ...zone, day: 'numeric', month: 'long' });
const clock = new Intl.DateTimeFormat('ru-RU', { ...zone, hour: '2-digit', minute: '2-digit' });
const when = (dt) => date.format(dt) + ', ' + clock.format(dt);
const retry = () => { book.disabled = false; };

async function submit(accessToken) {
  const response = await fetch('/api/calendar-google', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ticket, access_token: accessToken, confirm_new_calendar: confirmNew.checked,
      calendar_id: accessToken && !reuse.hidden ? calendarId.value.trim() : undefined }),
    cache: 'no-store',
  });
  const result = await response.json();
  if (!response.ok) throw Object.assign(new Error(result.error), { status: response.status });
  return result;
}

function fail(error) {
  message.textContent = error.status ? error.message : 'Нет связи с Lectro. Проверьте соединение и повторите попытку.';
  if (!book.onclick) heading.textContent = 'Не удалось открыть бронь';
  if ([400, 409, 410].includes(error.status)) book.hidden = true;
  retry();
}

function preview(data) {
  heading.textContent = data.moving ? 'Перенести подготовку?' : 'Забронировать время?';
  const start = new Date(data.starts_at);
  const end = new Date(data.ends_at);
  const overnight = date.format(start) !== date.format(end);
  byId('course').textContent = data.course;
  byId('when').textContent = when(start) + '–' + (overnight ? when(end) : clock.format(end)) + ' МСК';
  byId('seminar').textContent = 'Семинар · ' + when(new Date(data.seminar_at)) + ' МСК';
  byId('preview').hidden = false;
}

function showRecovery(state) {
  reuse.hidden = state.linked !== false;
  if (state.uncertain) {
    message.textContent = 'Проверьте, появился ли календарь «Lectro» в Google. Если да, укажите его идентификатор, чтобы не создать копию.';
    reuse.open = true;
  }
  byId('recovery').hidden = !state.uncertain;
}

async function startBooking() {
  const info = await submit();
  preview(info);
  let draftOpened = false;
  if (info.template_url && !info.moving) {
    draft.href = info.template_url;
    manual.hidden = false;
    draft.onclick = () => {
      draftOpened = true;
      book.hidden = reuse.hidden = byId('recovery').hidden = true;
      heading.textContent = 'Подготовка в Google Календаре';
      message.textContent = 'Если событие уже сохранено, не добавляйте его повторно.';
      draft.textContent = 'Открыть форму ещё раз ↗';
    };
  }
  message.textContent = 'Подключаем Google…';
  const script = document.createElement('script');
  script.src = 'https://accounts.google.com/gsi/client';
  script.onerror = () => {
    if (!draftOpened) message.textContent = manual.hidden
      ? 'Google не загрузился. Вернитесь в Lectro и снова выберите время.'
      : 'Автобронь недоступна. Сохраните событие в Google Календаре по ссылке ниже.';
  };
  script.onload = () => {
    if (draftOpened) return;
    const client = google.accounts.oauth2.initTokenClient({
      client_id: info.client_id, scope, include_granted_scopes: false,
      callback: async (response) => {
        if (draftOpened) return;
        if (!response.access_token || !google.accounts.oauth2.hasGrantedAllScopes(response, scope)) {
          message.textContent = 'Для автоброни разрешите доступ к календарю Lectro.';
          retry();
          return;
        }
        // Once a write might have reached Google, a new draft could duplicate it.
        manual.hidden = true;
        message.textContent = 'Сохраняем событие…';
        try {
          const result = await submit(response.access_token);
          byId('open').href = result.url;
          byId('open').hidden = false;
          book.hidden = true;
          reuse.hidden = true;
          byId('recovery').hidden = true;
          heading.textContent = info.moving ? 'Подготовка перенесена' : 'Время забронировано';
          message.textContent = 'Событие сохранено в календаре «Lectro». Google покажет время в часовом поясе вашего аккаунта.';
        } catch (error) {
          confirmNew.checked = false;
          fail(error);
          if (!error.status || error.status >= 500) {
            try {
              const state = await submit();
              showRecovery(state);
            } catch (checkError) {
              if (checkError.status === 410) {
                message.textContent = 'Ссылка уже использована или истекла. Проверьте бронь в Lectro.';
                book.hidden = true;
                return;
              }
            }
          }
        }
      },
      error_callback: () => {
        if (draftOpened) return;
        message.textContent = 'Вход не завершён. Разрешите всплывающие окна и попробуйте ещё раз.';
        retry();
      },
    });
    message.textContent = info.moving
      ? 'Выберите аккаунт, в котором сохранили бронь. Изменится только время этого события.'
      : info.linked
        ? 'Выберите аккаунт, в котором уже есть календарь «Lectro». Личные календари останутся закрытыми.'
        : 'В выбранном аккаунте Google появится отдельный календарь «Lectro». Личные календари останутся закрытыми.';
    showRecovery(info);
    book.textContent = info.moving ? 'Перенести' : 'Забронировать';
    book.hidden = false;
    book.onclick = () => {
      if (!byId('recovery').hidden && !confirmNew.checked && !calendarId.value.trim()) {
        message.textContent = 'Сначала проверьте, не появился ли уже календарь «Lectro».';
        return;
      }
      book.disabled = true;
      client.requestAccessToken({ prompt: 'select_account' });
    };
  };
  document.head.appendChild(script);
}
startBooking().catch(fail);
