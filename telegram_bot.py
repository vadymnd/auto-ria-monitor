"""Private, read-only Telegram companion for an existing AUTO.RIA monitor."""
import argparse
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime
from functools import lru_cache
import getpass
import hmac
import json
import os
from pathlib import Path
import plistlib
import re
import secrets
import sqlite3
import ssl
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import monitor
import telegram_cards as cards

from telegram_cards import reports


HOME_DIR = Path.home() / "Library" / "Application Support" / "auto-ria-telegram"
LABEL = "local.auto-ria.telegram"
HELP = "Обери дію в меню або напиши «топ 7». Під кожною карткою є кнопки для запитань і відгуків."
MAX_TEXT = 2000  # Also fits Telegram's limit when every character is a surrogate pair.


@lru_cache(maxsize=1)
def tls_context():
    context = ssl.create_default_context()
    mac_bundle = Path("/etc/ssl/cert.pem")
    if sys.platform == "darwin" and mac_bundle.is_file():
        context.load_verify_locations(cafile=str(mac_bundle))
    return context


class TelegramConnectionError(RuntimeError):
    """Diagnostic safe to show even when the request URL contains a token."""


class ChatUnavailable(RuntimeError):
    pass


def api(token, method, **params):
    while True:
        try:
            return request_api(token, method, params)
        except HTTPError as exc:
            if method == "sendMessage" and exc.code == 403:
                raise ChatUnavailable() from None
            if exc.code == 429:
                try:
                    delay = int(json.load(exc)["parameters"]["retry_after"])
                except (KeyError, ValueError, TypeError):
                    delay = 10
                finally:
                    exc.close()
                time.sleep(max(1, delay))
                continue
            raise RuntimeError(f"Telegram HTTP {exc.code}") from None


def request_api(token, method, params):
    request = Request(f"https://api.telegram.org/bot{token}/{method}",
                      data=json.dumps(params).encode(),
                      headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=45, context=tls_context()) as response:
            result = json.load(response)
    except HTTPError:
        raise
    except URLError as exc:
        reason = exc.reason
        if isinstance(reason, ssl.SSLCertVerificationError):
            detail = f"перевірка TLS: {reason.verify_message}"
        else:
            detail = f"мережеве з’єднання: {type(reason).__name__}"
        raise TelegramConnectionError(f"Telegram {method}: {detail}") from None
    if not result.get("ok"):
        raise RuntimeError("Telegram відхилив запит")
    return result["result"]


def save(config):
    target = HOME_DIR / "config.json"
    tmp = target.with_suffix(".tmp")
    tmp.write_text(json.dumps(config))
    tmp.replace(target)


def chunks(report):
    for section in cards.sections(report):
        yield from card_parts(section)


def card_parts(section):
    match = cards.LINK.search(section)
    footer = f"\n\nКартка #{match[2]}" if match else ""
    limit = MAX_TEXT - len(footer)
    while len(section) > limit:
        end = section.rfind("\n", 0, limit)
        if end < 1:
            end = limit
        yield section[:end] + footer
        section = section[end:].lstrip()
    yield section + footer


def status(root):
    uri = (root / "market.sqlite3").as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as db:
        db.execute("BEGIN")
        s = monitor.status(db)
    last = s["last_delta"]
    if last:
        last = datetime.fromisoformat(last.replace("Z", "+00:00")).astimezone().strftime("%d.%m %H:%M %Z")
    return (f"У базі {s['total_ids']} авто. Завантажено {s['details_fetched']}, "
            f"очікують деталей {s['waiting_details']}.\n"
            f"У черзі на оцінку: {s['by_verdict'].get('pending', 0)}.\n"
            f"Остання перевірка нових оголошень: {last or 'ще не виконувалась'}.")


def member(config, chat_id):
    if config.get("chat") == chat_id:
        return config
    return config.get("guests", {}).get(str(chat_id))


def join(chat_id, root):
    files = reports(root)
    return dict(chat=chat_id, cursor=files[-1].name if files else "", part=0)


def keyboard(config, chat_id, text):
    tag = cards.TAG.search(text)
    if tag:
        def button(title, action):
            return {"text": title, "callback_data": f"{action}:{tag[1]}"}
        return {"inline_keyboard": [
            [button("Повна картка", "open")],
            [button("Запитати", "ask"), button("Написати відгук", "note")],
            [button("👍", "like"), button("👎", "dislike"), button("Мій відгук", "show")]]}
    rows = [["Топ 5", "Топ N", "Фіналісти"], ["Статус", "Сповіщення"]]
    if chat_id == config.get("chat"):
        rows.append(["Запросити"])
    return {"keyboard": rows, "resize_keyboard": True, "is_persistent": True}


def handle(config, message, root, send, ask=None, action=None):
    chat = message.get("chat", {})
    chat_id = chat.get("id")
    if chat.get("type") != "private" or not isinstance(chat_id, int) or chat_id != message.get("from", {}).get("id"):
        return
    text = (message.get("text") or "").strip()
    state = member(config, chat_id)
    if state is None:
        if action:
            return
        if not config.get("chat"):
            code = config.get("pair")
            if not code or not hmac.compare_digest(text.encode(), f"/start {code}".encode()):
                return
            config.update(join(chat_id, root))
            config.pop("pair")
        else:
            invite = config.get("invite", {})
            if (not invite or time.time() > invite["until"] or
                    not hmac.compare_digest(text.encode(), f"/start {invite['code']}".encode())):
                if text.startswith("/start"):
                    send(chat_id, "Попроси власника натиснути «Запросити» й надіслати тобі посилання.")
                return
            config.setdefault("guests", {})[str(chat_id)] = join(chat_id, root)
            del config["invite"]
        save(config)
        send(chat_id, "Чат підключено. " + HELP)
        return
    command = text.lower().rstrip("?! .")
    if action:
        match = re.fullmatch(r"(open|ask|note|like|dislike|show):(\d+)", action)
        if not match:
            return
        kind, listing_id = match.groups()
        card = cards.catalog(root).get(listing_id)
        if not card:
            send(chat_id, "Цю картку не знайдено у звітах.")
            return
        if kind == "open":
            for part in card_parts(card):
                send(chat_id, part)
        elif kind in ("ask", "note"):
            state.update(mode=kind, selected=listing_id)
            verb = "запитання" if kind == "ask" else "відгук"
            send(chat_id, f"{card.splitlines()[0]}\nНапиши {verb} наступним повідомленням.")
        else:
            feedback = state.setdefault("feedback", {}).setdefault(listing_id, {})
            if kind in ("like", "dislike"):
                feedback["vote"] = "👍" if kind == "like" else "👎"
            summary = "\n".join(filter(None, [feedback.get("vote"), feedback.get("note")]))
            send(chat_id, f"{card.splitlines()[0]}\nТвій відгук: {summary or 'ще немає'}")
        return
    if not text:
        return
    if command in ("запросити", "/invite") and chat_id == config["chat"]:
        username = config.get("username") or api(config["token"], "getMe")["username"]
        config["username"] = username
        code = secrets.token_urlsafe(24)
        config["invite"] = {"code": code, "until": time.time() + 86400}
        save(config)
        send(chat_id, f"Надішли це одноразове посилання іншому користувачу. Воно діє добу. "
                      f"Для підключення треба натиснути Start.\nhttps://t.me/{username}?start={code}")
        return
    if command in ("сповіщення", "/alerts"):
        state["muted"] = not state.get("muted", False)
        files = reports(root)
        state.update(cursor=files[-1].name if files else "", part=0)
        send(chat_id, "Сповіщення вимкнено." if state["muted"] else "Сповіщення про нові добірки увімкнено.")
        return
    if command in ("/status", "статус", "шо там", "що там"):
        send(chat_id, status(root))
        return
    if command in ("/latest", "фіналісти", "кандидати"):
        files = reports(root)
        if files:
            send(chat_id, "Останній збережений звіт · " + files[-1].stem)
            for part in chunks(files[-1]):
                send(chat_id, part)
        else:
            send(chat_id, "Звітів із кандидатами ще немає.")
        return
    if command in ("топ n", "топ", "/top"):
        state["mode"] = "top"
        send(chat_id, "Скільки авто показати? Введи число від 1 до 30.")
        return
    count = re.fullmatch(r"(?:топ|/top|top)\s*(\d{1,3})", command)
    if count or state.get("mode") == "top" and command.isdecimal():
        n = int(count[1] if count else command[:4])
        if not 1 <= n <= 30:
            send(chat_id, "Введи число від 1 до 30.")
            return
        state.pop("mode", None)
        ranked = cards.top(root, n)
        send(chat_id, f"Авто в добірці: {len(ranked)}. Спочатку фіналісти, потім авто для перевірки "
                      "CarPlay. У кожній групі порядок за балом сканера. Ціни й статус зі збережених даних.")
        for index, (listing_id, card) in enumerate(ranked, 1):
            title, rest = card.split("\n", 1)
            link = cards.LINK.search(card)[1]
            send(chat_id, f"{index}. {title}\n{rest.splitlines()[0]}\n{link}\n\nКартка #{listing_id}")
        return
    if command in ("/start", "/help", "/cancel", "меню"):
        state.pop("mode", None)
        send(chat_id, HELP)
        return
    reply = message.get("reply_to_message", {})
    tag = cards.TAG.search(reply.get("text") or "") if reply.get("from", {}).get("id") == config.get("bot_id") else None
    mode = state.get("mode")
    listing_id = tag[1] if tag else state.get("selected")
    if listing_id and (tag or mode in ("ask", "note")):
        card = cards.catalog(root).get(listing_id)
        if card:
            if mode == "note" and listing_id == state.get("selected"):
                state.setdefault("feedback", {}).setdefault(listing_id, {})["note"] = text[:4000]
                state.pop("mode", None)
                send(chat_id, f"Відгук збережено.\n\nКартка #{listing_id}")
            elif ask:
                state.update(selected=listing_id, mode="ask")
                ask(chat_id, listing_id, card, text)
            return
    send(chat_id, HELP)


def deliver(config, root, send):
    if not config.get("chat"):
        return
    for state in [config, *config.get("guests", {}).values()]:
        if state.get("muted"):
            continue
        try:
            for report in reports(root):
                if report.name <= state["cursor"]:
                    continue
                if time.time() - report.stat().st_mtime < 3:
                    break
                for index, part in enumerate(chunks(report)):
                    if index >= state.get("part", 0):
                        send(state["chat"], part)
                        state["part"] = index + 1
                        save(config)
                state.update(cursor=report.name, part=0)
                save(config)
        except ChatUnavailable:
            state["muted"] = True
            save(config)


def run():
    config = json.loads((HOME_DIR / "config.json").read_text())
    root = Path(config["root"])
    token = config["token"]
    pool = ThreadPoolExecutor(max_workers=2)
    jobs = {}

    def send(chat_id, text):
        api(token, "sendMessage", chat_id=chat_id, text=text, reply_markup=keyboard(config, chat_id, text),
            link_preview_options={"is_disabled": True})

    def ask(chat_id, listing_id, card, question):
        if chat_id in jobs:
            send(chat_id, "Ще готую відповідь на попереднє запитання.")
            return
        previous = member(config, chat_id).get("last_answer", {})
        context = previous.get("dialog", "") if previous.get("id") == listing_id else ""
        jobs[chat_id] = (listing_id, question, pool.submit(cards.answer, card, question, context))
        send(chat_id, "Переглядаю картку й готую відповідь.")

    while True:
        try:
            for chat_id, (listing_id, question, future) in list(jobs.items()):
                if future.done():
                    try:
                        result = future.result()
                    except (OSError, ValueError, subprocess.SubprocessError):
                        result = "Модель зараз недоступна. Спробуй поставити запитання ще раз."
                    try:
                        send(chat_id, result + f"\n\nКартка #{listing_id}")
                    except ChatUnavailable:
                        pass
                    member(config, chat_id)["last_answer"] = {"id": listing_id, "dialog": question[:600] + "\n" + result}
                    del jobs[chat_id]
                    save(config)
            deliver(config, root, send)
            updates = api(token, "getUpdates", offset=config.get("offset", 0),
                          timeout=2 if jobs else 15, allowed_updates=["message", "callback_query"])
            for update in updates:
                callback = update.get("callback_query")
                try:
                    if callback:
                        try:
                            api(token, "answerCallbackQuery", callback_query_id=callback["id"])
                        except RuntimeError:
                            pass
                        msg = dict(callback.get("message", {}), **{"from": callback.get("from", {})})
                        handle(config, msg, root, send, ask, callback.get("data", ""))
                    else:
                        handle(config, update.get("message", {}), root, send, ask)
                except ChatUnavailable:
                    pass
                config["offset"] = update["update_id"] + 1
                save(config)
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            print("Telegram worker:", str(exc) if isinstance(exc, TelegramConnectionError) else type(exc).__name__, file=sys.stderr, flush=True)
            time.sleep(20)


def install(root):
    root = root.resolve()
    status(root)  # Verify the existing scanner before registering the agent.
    HOME_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    path = HOME_DIR / "config.json"
    config = json.loads(path.read_text()) if path.exists() else {}
    token = getpass.getpass("Токен від BotFather (введення приховано): ").strip()
    bot = api(token, "getMe")
    if api(token, "getWebhookInfo").get("url"):
        raise RuntimeError("Бот уже підключений через webhook. Вибери окремого бота.")
    domain = f"gui/{os.getuid()}"
    agent = Path.home() / "Library" / "LaunchAgents" / (LABEL + ".plist")
    agent.parent.mkdir(parents=True, exist_ok=True)
    if agent.exists() and subprocess.run(["launchctl", "print", f"{domain}/{LABEL}"],
                                        capture_output=True).returncode == 0:
        subprocess.run(["launchctl", "bootout", f"{domain}/{LABEL}"], check=True)
        config = json.loads(path.read_text())
    if config.get("bot_id") != bot["id"]:
        config = {"pair": secrets.token_urlsafe(24)}
    config.update(token=token, root=str(root), bot_id=bot["id"], username=bot["username"])
    save(config)
    agent.write_bytes(plistlib.dumps({"Label": LABEL, "ProgramArguments": [
        sys.executable, str(Path(__file__).resolve()), "run"], "RunAtLoad": True,
        "KeepAlive": True, "ThrottleInterval": 30,
        "StandardErrorPath": str(HOME_DIR / "worker.log")}))
    subprocess.run(["launchctl", "bootstrap", domain, str(agent)], check=True)
    if config.get("pair"):
        print("Відкрий особисте посилання і натисни Start:\n"
              f"https://t.me/{bot['username']}?start={config['pair']}")
    else:
        print(f"Бот @{bot['username']} підключений. Напиши йому «шо там?».")


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser("install").add_argument("scanner_dir", type=Path)
    commands.add_parser("run")
    args = parser.parse_args()
    try:
        if args.action == "install":
            install(args.scanner_dir)
        else:
            run()
    except Exception as exc:
        sys.exit(f"Telegram setup/worker failed ({type(exc).__name__})"
                 + (f": {exc}" if isinstance(exc, RuntimeError) else ""))
