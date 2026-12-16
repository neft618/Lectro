// A separate top-level browser page allows Google consent outside Telegram's webview.
// Clear the scoped, short-lived ticket before loading any third-party script.
const ticket = location.hash.slice(1);
history.replaceState(null, '', location.pathname);
const heading = document.getElementById('topic');
const message = document.getElementById('status');
const create = document.getElementById('create');
const docLink = document.getElementById('open');
const scope = 'https://www.googleapis.com/auth/drive.file';

async function submit(accessToken) {
  const res = await fetch('/api/study-google', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ticket, access_token: accessToken }),
    cache: 'no-store',
  });
  const result = await res.json();
  if (!res.ok) throw Object.assign(new Error(result.error), { status: res.status });
  return result;
}

function failed(error) {
  message.textContent = error.status ? error.message : 'Нет связи с Lectro. Проверьте подключение и повторите попытку.';
  create.disabled = false;
  if (error.status === 410) create.hidden = true;
}

async function save(response) {
  if (!response.access_token || !google.accounts.oauth2.hasGrantedAllScopes(response, scope)) {
    message.textContent = 'Для создания документа разрешите Lectro сохранять файлы в Google Диске.';
    create.disabled = false;
    return;
  }
  message.textContent = 'Сохраняем материалы на вашем Google Диске…';
  try {
    const { document_url } = await submit(response.access_token);
    docLink.href = document_url;
    docLink.hidden = false;
    create.hidden = true;
    message.textContent = 'Документ готов. Ссылка также сохранена в Lectro.';
    location.replace(document_url);
  } catch (error) {
    failed(error);
  }
}

async function start() {
  const { title, client_id } = await submit();
  heading.textContent = title;
  message.textContent = 'Подключаем Google…';
  const script = document.createElement('script');
  script.src = 'https://accounts.google.com/gsi/client';
  script.onerror = () => {
    message.textContent = 'Не удалось загрузить Google. Вернитесь в Lectro, чтобы повторить попытку или скачать DOCX.';
  };
  script.onload = () => {
    const client = google.accounts.oauth2.initTokenClient({
      client_id, scope, include_granted_scopes: false,
      callback: save,
      error_callback: () => {
        message.textContent = 'Вход не завершён. Разрешите всплывающие окна и повторите попытку.';
        create.disabled = false;
      },
    });
    message.textContent = 'Выберите аккаунт Google. Лист сохранится на вашем Диске. Общий доступ к документу не включается.';
    create.hidden = false;
    create.onclick = () => {
      create.disabled = true;
      client.requestAccessToken();
    };
  };
  document.head.appendChild(script);
}
start().catch(failed);
