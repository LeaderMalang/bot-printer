import argparse
import logging
import re
import sqlite3
import sys
import tempfile
import time
import tomllib
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx

from printing import MAX_BYTES, SIZE_ERROR, InvalidDocument, submit_pdf, validate_pdf

LOG = logging.getLogger(__name__)
API_ROOT = "https://api.telegram.org"
REPLIES = {
    "submitted": "Submitted to Windows print queue.",
    "failed": "Windows print submission failed. Check the Epson queue before resending.",
    "submitting": "Print submission is uncertain. Check the Epson queue before resending.",
    "uncertain": "Print submission is uncertain. Check the Epson queue before resending.",
}


@dataclass(frozen=True)
class Config:
    token: str
    queue: str
    sumatra: Path


def load_config(path: Path) -> Config:
    with path.open("rb") as file:
        data = tomllib.load(file)
    token = data.get("bot_token")
    queue = data.get("printer_name")
    sumatra = data.get("sumatra_path")
    if not isinstance(token, str) or not re.fullmatch(r"[0-9]+:[A-Za-z0-9_-]+", token):
        raise ValueError("Set bot_token to the token from BotFather.")
    if not isinstance(queue, str) or not queue.strip():
        raise ValueError("Set printer_name to the exact Windows queue name.")
    if not isinstance(sumatra, str) or not sumatra.strip():
        raise ValueError("Set sumatra_path to the path to SumatraPDF.exe.")
    executable = (path.parent / sumatra).resolve()
    if not executable.is_file():
        raise ValueError("SumatraPDF.exe was not found at sumatra_path.")
    return Config(token, queue, executable)


class TelegramError(Exception):
    def __init__(self, code: int, retry_after: int = 0):
        super().__init__(f"Telegram request failed ({code})")
        self.code = code
        self.retry_after = retry_after


class Telegram:
    def __init__(self, client: httpx.Client, token: str):
        self.client = client
        self.token = token

    def call(self, method: str, *, request_timeout: float = 15, **parameters):
        response = self.client.post(
            f"{API_ROOT}/bot{self.token}/{method}", json=parameters, timeout=request_timeout
        )
        try:
            payload = response.json()
        except ValueError:
            raise TelegramError(response.status_code) from None
        if response.is_success and payload.get("ok"):
            return payload["result"]
        raise TelegramError(
            payload.get("error_code", response.status_code),
            payload.get("parameters", {}).get("retry_after", 0),
        )

    def download(self, file_id: str, destination: Path) -> None:
        info = self.call("getFile", file_id=file_id)
        if (info.get("file_size") or 0) > MAX_BYTES:
            raise InvalidDocument(SIZE_ERROR)
        file_path = info.get("file_path")
        if not file_path:
            raise TelegramError(502)
        url = f"{API_ROOT}/file/bot{self.token}/{quote(file_path, safe='/')}"
        deadline = time.monotonic() + 60
        with self.client.stream("GET", url) as response:
            response.raise_for_status()
            length = response.headers.get("content-length", "")
            if length.isdecimal() and int(length) > MAX_BYTES:
                raise InvalidDocument(SIZE_ERROR)
            size = 0
            with destination.open("wb") as file:
                for chunk in response.iter_bytes(chunk_size=65_536):
                    if time.monotonic() > deadline:
                        raise TelegramError(504)
                    size += len(chunk)
                    if size > MAX_BYTES:
                        raise InvalidDocument(SIZE_ERROR)
                    file.write(chunk)

    def reply(self, chat_id: int, message_id: int, text: str) -> None:
        try:
            self.call(
                "sendMessage", chat_id=chat_id, text=text,
                reply_parameters={"message_id": message_id, "allow_sending_without_reply": True},
            )
        except (httpx.HTTPError, TelegramError):
            LOG.warning("Could not send Telegram reply for message %d", message_id)


class Jobs:
    def __init__(self, db: sqlite3.Connection, bot_id: str):
        self.db = db
        self.bot_id = bot_id
        with db:
            db.execute("""
                CREATE TABLE IF NOT EXISTS jobs (
                    bot_id TEXT NOT NULL,
                    chat_id INTEGER NOT NULL,
                    message_id INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    PRIMARY KEY (bot_id, chat_id, message_id)
                )
            """)

    def status(self, chat_id: int, message_id: int) -> str | None:
        row = self.db.execute(
            "SELECT status FROM jobs WHERE bot_id = ? AND chat_id = ? AND message_id = ?",
            (self.bot_id, chat_id, message_id),
        ).fetchone()
        return row[0] if row else None

    def claim(self, chat_id: int, message_id: int) -> bool:
        with self.db:
            result = self.db.execute(
                "INSERT OR IGNORE INTO jobs VALUES (?, ?, ?, 'submitting')",
                (self.bot_id, chat_id, message_id),
            )
        return result.rowcount == 1

    def finish(self, chat_id: int, message_id: int, status: str) -> None:
        with self.db:
            self.db.execute(
                "UPDATE jobs SET status = ? WHERE bot_id = ? AND chat_id = ? AND message_id = ?",
                (status, self.bot_id, chat_id, message_id),
            )


def handle_update(api: Telegram, config: Config, jobs: Jobs, update: dict) -> None:
    message = update.get("message", {})
    chat = message.get("chat", {})
    sender = message.get("from", {})
    if chat.get("type") != "private" or not sender or sender.get("is_bot"):
        return

    document = message.get("document")
    if document is None:
        return

    chat_id, message_id = chat["id"], message["message_id"]
    previous = jobs.status(chat_id, message_id)
    if previous is not None:
        api.reply(chat_id, message_id, REPLIES[previous])
        return

    if (document.get("file_size") or 0) > MAX_BYTES:
        api.reply(chat_id, message_id, SIZE_ERROR)
        return

    try:
        with tempfile.TemporaryDirectory(prefix="telegram-print-") as temp:
            path = Path(temp) / "document.pdf"
            api.download(document["file_id"], path)
            validate_pdf(path)
            if jobs.claim(chat_id, message_id):
                status = submit_pdf(config.sumatra, config.queue, path)
                jobs.finish(chat_id, message_id, status)
                LOG.info("Print job for message %d is %s", message_id, status)
            else:
                status = jobs.status(chat_id, message_id) or "uncertain"
    except InvalidDocument as error:
        api.reply(chat_id, message_id, str(error))
    except (httpx.HTTPError, TelegramError):
        api.reply(chat_id, message_id, "Could not download the file from Telegram. Please resend it.")
    else:
        api.reply(chat_id, message_id, REPLIES[status])


def poll(api: Telegram, config: Config, jobs: Jobs) -> None:
    offset = 0
    delay = 1
    while True:
        try:
            updates = api.call(
                "getUpdates", request_timeout=40, offset=offset, limit=10,
                allowed_updates=["message"], timeout=25,
            )
        except (httpx.HTTPError, TelegramError) as error:
            if isinstance(error, TelegramError) and error.code in {401, 404, 409}:
                raise
            wait = max(delay, getattr(error, "retry_after", 0))
            LOG.warning("Telegram polling failed. Retrying in %d seconds.", wait)
            time.sleep(wait)
            delay = min(delay * 2, 30)
            continue

        delay = 1
        for update in updates:
            # Telegram acknowledges an update when the next poll sends a higher offset.
            handle_update(api, config, jobs, update)
            offset = update["update_id"] + 1


def main() -> int:
    parser = argparse.ArgumentParser(description="Print PDFs from private Telegram chats on Windows.")
    parser.add_argument("--config", type=Path, default=Path(__file__).with_name("config.toml"))
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    # HTTP request URLs contain the bot token.
    for name in ("httpx", "httpcore", "pypdf"):
        logging.getLogger(name).setLevel(logging.CRITICAL)
    if sys.platform != "win32":
        LOG.error("Run the bot on the Windows PC with the Epson print queue installed.")
        return 1

    try:
        path = args.config.resolve()
        config = load_config(path)
    except tomllib.TOMLDecodeError:
        LOG.error("Invalid TOML in the configuration file. Compare it with config.example.toml.")
        return 1
    except ValueError as error:
        LOG.error("%s", error)
        return 1
    except OSError:
        LOG.error("Could not read the configuration file. Create it from config.example.toml.")
        return 1

    try:
        with closing(sqlite3.connect(path.parent / "print-jobs.sqlite3")) as db, httpx.Client() as client:
            LOG.info("Waiting for Telegram documents in private chats")
            poll(Telegram(client, config.token), config, Jobs(db, config.token.split(":", 1)[0]))
    except KeyboardInterrupt:
        return 0
    except TelegramError as error:
        LOG.error("%s. Check the token, active bot instances, and Telegram webhook configuration.", error)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
