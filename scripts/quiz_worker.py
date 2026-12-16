"""Publish completed lecture quizzes independently of web requests and Telegram."""

import argparse
from contextlib import contextmanager
import fcntl
import json
import logging
import os
from pathlib import Path
import time
from urllib.request import HTTPRedirectHandler, ProxyHandler, build_opener

from lectro import quiz_bank, quiz_files, quiz_provider
from scripts import build_quiz_bank as build


LOG = logging.getLogger("lectro.quiz")
JOBS = Path("/app/quiz-jobs")
INTERVAL = 300
DAY = 86400
MAX_CATALOG = 8 * 1024 * 1024


class LimitReached(Exception):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def lectures():
    # Fixed internal public endpoint. Never send credentials or store the full state.
    with build_opener(ProxyHandler({}), NoRedirect).open("http://web:8080/api/state", timeout=15) as response:
        raw = response.read(MAX_CATALOG + 1)
    if len(raw) > MAX_CATALOG:
        raise ValueError("Catalog too large")
    state = json.loads(raw)
    if state.get("demo") is not True:
        raise ValueError("Expected public catalog")
    fields = ("course", "title", "date", "lecture_number", "links")
    return [
        {key: r[key] for key in fields}
        for r in state["library"]
        if r.get("kind") == "lecture" and r.get("group_id") is None and r.get("links")
    ]


def job_id(row):
    # Supplemental video links or reordered files do not reset paid work or retry limits.
    documents = sorted({item["url"] for item in row["links"] if quiz_files.eligible([item])})
    return quiz_bank.asset(json.dumps([row["course"], row["date"], row["lecture_number"], documents]))


@contextmanager
def locked(root):
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (root / "worker.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def current_bank(live):
    # The worker is the only writer. Fail closed if its previous output cannot be verified.
    base = quiz_bank._load(str(build.BANK))
    if not live.exists():
        return list(base[0].values())
    if live.stat().st_size > quiz_bank._MAX_BANK_BYTES:
        raise ValueError("Invalid live bank")
    current = quiz_bank._index(json.loads(live.read_text(encoding="utf-8")), base)
    return list(current[0].values())


def cycle(root, live, daily_limit):
    with locked(root):
        rows = lectures()
        entries = current_bank(live)
        files = {(r["course"], r["asset"]): r for r in entries}
        ledger = root / "state.json"
        state = json.loads(ledger.read_text()) if ledger.exists() else {"requests": [], "jobs": {}}
        now = int(time.time())
        state["requests"] = [t for t in state["requests"] if t > now - DAY]
        active = {job_id(row) for row in rows}
        state["jobs"] = {k: v for k, v in state["jobs"].items() if k in active}
        report = {"lectures": len(rows), "ready": 0, "waiting": 0, "published": 0, "errors": 0}

        def reserve():
            if len(state["requests"]) >= daily_limit:
                raise LimitReached
            # Reserve before each attempt so a crash or a failed response still costs a slot.
            state["requests"].append(int(time.time()))
            build.save(ledger, state)

        for row in rows:
            matches = {
                quiz_bank.asset(link["url"])
                for link in row["links"]
                if (row["course"], quiz_bank.asset(link["url"])) in files
            }
            if matches:
                if len(matches) == 1:
                    known = files[row["course"], next(iter(matches))]
                    if all(known[k] == row[k] for k in ("date", "lecture_number")):
                        report["ready"] += 1
                        continue
                report["errors"] += 1
                continue
            if not quiz_files.eligible(row["links"]):
                report["waiting"] += 1
                continue
            key = job_id(row)
            job = state["jobs"].get(key, {})
            if (
                job.get("after", 0) > now
                or state.get("pause", 0) > now
                or len(state["requests"]) >= daily_limit
            ):
                report["waiting"] += 1
                continue
            try:
                entry = build.build_entry(row, root / key, reserve)
                if entry is None:
                    raise ValueError("No readable material")
                quiz_bank._index([entry])
                if any(row[k] != entry[k] for k in ("course", "date", "lecture_number")) or not any(
                    quiz_bank.asset(link["url"]) == entry["asset"] for link in row["links"]
                ):
                    raise ValueError("Wrong source")
                # A transcript could have been removed while the model was running.
                if row not in lectures():
                    raise ValueError("Catalog changed")
            except LimitReached:
                report["waiting"] += 1
                continue
            except Exception as exc:
                attempts = job.get("attempts", 0) + 1
                delay = min(900 * (2 ** min(attempts - 1, 7)), DAY)
                status = exc.status if isinstance(exc, quiz_provider.ProviderError) else None
                if status in (429, 503):
                    state["pause"] = int(time.time()) + 3600
                state["jobs"][key] = {
                    "attempts": attempts,
                    "after": int(time.time()) + delay,
                    "failure": status or type(exc).__name__,
                }
                build.save(ledger, state)
                LOG.warning(
                    "Deferred lecture %s (%s), retry in %ds", key[:12], status or type(exc).__name__, delay
                )
                report["errors"] += 1
                continue
            # Keep large banks out of the web workers until they have passed the same size check.
            next_bank = entries + [entry]
            if len(json.dumps(next_bank, ensure_ascii=False, indent=2).encode()) + 1 > quiz_bank._MAX_BANK_BYTES:
                raise ValueError("New bank exceeds web limit")
            build.save(live, next_bank)
            entries.append(entry)
            files[entry["course"], entry["asset"]] = entry
            state["jobs"].pop(key, None)
            report["published"] += 1
            report["ready"] += 1
            LOG.info("Published lecture %s", key[:12])
            build.save(ledger, state)

        report["requests_24h"] = len(state["requests"])
        report["checked_at"] = int(time.time())
        build.save(ledger, state)
        build.save(root / "status.json", report)
        return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--once", action="store_true")
    mode.add_argument("--health", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    os.umask(0o077)
    if args.health:
        path = JOBS / "status.json"
        if not path.exists():
            return 1
        status = json.loads(path.read_text())
        print(json.dumps(status))
        return int(time.time() - status["checked_at"] > 3600)
    if not quiz_provider.configured():
        raise SystemExit("OpenAI key missing from quiz-worker")
    limit = int(os.getenv("LECTRO_QUIZ_DAILY_REQUESTS", "40"))
    if limit < 1:
        raise SystemExit("Expected positive daily request limit")
    live = Path(os.environ["LECTRO_QUIZ_LIVE_BANK"])
    while True:
        try:
            if os.getenv("LECTRO_QUIZ_ENABLED", "1") == "0":
                build.save(JOBS / "status.json", {"disabled": True, "checked_at": int(time.time())})
            else:
                result = cycle(JOBS, live, limit)
                LOG.info("Quiz sync %s", result)
                if args.once:
                    return int(bool(result["errors"]))
        except Exception as exc:
            LOG.error("Quiz sync failed (%s)", type(exc).__name__)
            if args.once:
                return 1
        if args.once:
            return 0
        time.sleep(INTERVAL)


if __name__ == "__main__":
    raise SystemExit(main())
