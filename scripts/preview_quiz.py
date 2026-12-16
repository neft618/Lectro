"""Loopback-only Lectro study demo. Never included in the Docker image."""

import argparse
from datetime import datetime, timedelta, timezone
import os
from pathlib import Path
import secrets
from tempfile import TemporaryDirectory
from wsgiref.simple_server import make_server

from lectro import quiz, quiz_provider, web
from lectro.schedule import COURSE, Lesson
from tests.test_web import signed

ROOT = Path(__file__).resolve().parents[1]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--before", action="store_true", help="Show the original notes without the trainer.")
    mode.add_argument("--ai", action="store_true", help="Enable billable calls using the local project configuration.")
    parser.add_argument("--port", type=int)
    args = parser.parse_args()
    port = args.port or (8780 if args.before else 8781)
    host = f"127.0.0.1:{port}"
    origin = f"http://{host}"
    if not (ROOT / "frontend/dist/app.js").is_file():
        parser.error("Сначала соберите интерфейс командой npm --prefix frontend run build.")
    if args.ai and not quiz_provider.configured():
        parser.error("Для режима --ai нужна локальная конфигурация OpenAI.")

    # Use only the bundled lecture examples and a temporary identity. No access to bot data or metrics.
    web.STATIC = ROOT / "frontend/dist"
    for font in web.STATIC.glob("*.woff2"):
        web.FILES["/" + font.name] = (font.name, "font/woff2")
    os.environ["LECTRO_QUIZ_ENABLED"] = "0" if args.before else "1"
    os.environ["TELEGRAM_BOT_TOKEN"] = secrets.token_hex(32)
    os.environ.pop("LECTRO_GOOGLE_CLIENT_ID", None)
    if not args.ai:
        os.environ.pop("OPENAI_API_KEY", None)
    token = signed(1, token=os.environ["TELEGRAM_BOT_TOKEN"])

    def serve(env, respond):
        path = env["PATH_INFO"]
        if (env.get("HTTP_HOST") != host or env.get("HTTP_ORIGIN", origin) != origin
                or (env["REQUEST_METHOD"] == "POST" and env.get("HTTP_ORIGIN") != origin)
                or (path not in web.FILES and path not in quiz.ROUTES and path not in
                    {"/api/state", "/api/attendance", "/api/prepared", "/healthz"})):
            respond("403 Forbidden", [("Content-Type", "text/plain")])
            return [b"Local study demo only"]
        env["HTTP_AUTHORIZATION"] = token
        return web.application(env, respond)

    with TemporaryDirectory(prefix="lectro-preview-") as directory:
        os.environ["LECTRO_DB"] = str(Path(directory) / "preview.sqlite3")
        store = web.database()
        lessons = []
        for date, notes in quiz._NOTES.items():
            start = datetime.fromisoformat(date + "T19:40:00+03:00")
            lessons.append(Lesson(date, notes["title"].removeprefix("ИИ-конспект · "), "lecture", None,
                                  start, start + timedelta(minutes=80), COURSE))
        now = datetime.now(timezone.utc)
        store.replace_schedule(lessons, now)
        store.subscribe(1, COURSE, 0, now)
        store.mark_lesson(1, "2026-12-03", 1, False, None, now)
        try:
            with make_server("127.0.0.1", port, serve) as server:
                print(origin + "/?view=library", flush=True)
                server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            store.close()


if __name__ == "__main__":
    main()
