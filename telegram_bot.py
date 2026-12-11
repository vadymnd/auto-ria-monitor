"""Private, read-only Telegram companion for an existing AUTO.RIA monitor."""
import argparse
from contextlib import closing
from datetime import datetime
from functools import lru_cache
import getpass
import hmac
import json
import os
from pathlib import Path
import plistlib
import secrets
import sqlite3
import ssl
import subprocess
import sys
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import monitor


HOME_DIR = Path.home() / "Library" / "Application Support" / "auto-ria-telegram"
LABEL = "local.auto-ria.telegram"
HELP = "Напиши «шо там?» для статусу або «фіналісти» для останнього звіту."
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


def api(token, method, **params):
    request = Request(f"https://api.telegram.org/bot{token}/{method}",
                      data=json.dumps(params).encode(),
                      headers={"Content-Type": "application/json"})
    try:
        with urlopen(request, timeout=45, context=tls_context()) as response:
            result = json.load(response)
    except HTTPError as exc:
        raise RuntimeError(f"Telegram HTTP {exc.code}") from None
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


def reports(root):
    return sorted((root / "recommendations").glob("[0-9]*.md"))


def chunks(report):
    body = report.read_text().strip()
    for section in body.split("\n## ")[1:]:
        while len(section) > MAX_TEXT:
            end = section.rfind("\n", 0, MAX_TEXT)
            if end < 1:
                end = MAX_TEXT
            yield section[:end]
            section = section[end:].lstrip()
        if section:
            yield section.strip()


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


def handle(config, message, root, send):
    chat = message.get("chat", {})
    if chat.get("type") != "private" or chat.get("id") != message.get("from", {}).get("id"):
        return
    chat_id = chat.get("id")
    if not isinstance(chat_id, int):
        return
    text = message.get("text", "").strip()
    if not config.get("chat"):
        code = config.get("pair")
        if not code or not hmac.compare_digest(text.encode(), f"/start {code}".encode()):
            return
        files = reports(root)
        config.update(chat=chat_id, cursor=files[-1].name if files else "", part=0)
        config.pop("pair")
        save(config)
        send(chat_id, "Чат підключено. " + HELP)
        return
    if chat_id != config["chat"]:
        return
    command = text.lower().rstrip("?! .")
    if command in {"/status", "статус", "шо там", "що там"}:
        send(chat_id, status(root))
    elif command in {"/latest", "фіналісти", "кандидати"}:
        files = reports(root)
        if files:
            send(chat_id, "Останній збережений звіт · " + files[-1].stem)
            for part in chunks(files[-1]):
                send(chat_id, part)
        else:
            send(chat_id, "Звітів із кандидатами ще немає.")
    else:
        send(chat_id, HELP)


def deliver(config, root, send):
    if not config.get("chat"):
        return
    for report in reports(root):
        if report.name <= config["cursor"] or time.time() - report.stat().st_mtime < 3:
            continue
        for index, part in enumerate(chunks(report)):
            if index < config.get("part", 0):
                continue
            send(config["chat"], part)
            config["part"] = index + 1
            save(config)
        config.update(cursor=report.name, part=0)
        save(config)


def run():
    config = json.loads((HOME_DIR / "config.json").read_text())
    root = Path(config["root"])
    token = config["token"]

    def send(chat_id, text):
        api(token, "sendMessage", chat_id=chat_id, text=text,
            link_preview_options={"is_disabled": True})

    while True:
        try:
            deliver(config, root, send)
            updates = api(token, "getUpdates", offset=config.get("offset", 0),
                          timeout=20, allowed_updates=["message"])
            for update in updates:
                handle(config, update.get("message", {}), root, send)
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
    config.update(token=token, root=str(root), bot_id=bot["id"])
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
