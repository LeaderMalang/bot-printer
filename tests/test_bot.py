import io
import json
import sqlite3
import subprocess
import tempfile
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
from pypdf import PdfWriter

from bot import Config, Jobs, Telegram, handle_update, load_config, poll
from printing import MAX_BYTES, SIZE_ERROR, queue_paper_kind, submit_pdf


def pdf(pages=1, encrypted=False):
    writer = PdfWriter()
    for _ in range(pages):
        writer.add_blank_page(595, 842)
    if encrypted:
        writer.encrypt("password", algorithm="AES-256")
    output = io.BytesIO()
    writer.write(output)
    return output.getvalue()


class LargeStream(httpx.SyncByteStream):
    def __iter__(self):
        chunk = b"x" * 65_536
        for _ in range(MAX_BYTES // len(chunk) + 1):
            yield chunk


class BotTests(unittest.TestCase):
    def setUp(self):
        self.config = Config("1:test", "EPSON ET-4750 Series", Path("SumatraPDF.exe"))
        self.body = pdf()
        self.requests = []
        self.replies = []
        self.directory = self.enterContext(tempfile.TemporaryDirectory())
        self.db_path = Path(self.directory) / "jobs.sqlite3"
        self.jobs = Jobs(self.enterContext(closing(sqlite3.connect(self.db_path))), "1")
        client = self.enterContext(httpx.Client(transport=httpx.MockTransport(self.telegram_response)))
        self.api = Telegram(client, self.config.token)
        self.submit = self.enterContext(patch("bot.submit_pdf", return_value="submitted"))

    def telegram_response(self, request):
        method = request.url.path.rsplit("/", 1)[-1]
        self.requests.append(method)
        if method == "getFile":
            return httpx.Response(200, json={"ok": True, "result": {"file_path": "documents/file.pdf"}})
        if method == "file.pdf":
            if isinstance(self.body, bytes):
                return httpx.Response(200, content=self.body)
            return httpx.Response(200, stream=self.body)
        if method == "sendMessage":
            self.replies.append(json.loads(request.content)["text"])
            return httpx.Response(200, json={"ok": True, "result": {}})
        self.fail(f"Unexpected method: {method}")

    def update(self, message_id=1, user=42, chat_type="private", size=None, **message_fields):
        message = {
            "message_id": message_id,
            "chat": {"id": user, "type": chat_type},
            "from": {"id": user},
            "document": {"file_id": "file", "file_size": size},
        }
        message.update(message_fields)
        handle_update(self.api, self.config, self.jobs, {"message": message})

    def test_ignores_group_chats_and_messages_without_documents(self):
        self.update(chat_type="group")
        self.update(text="hello", document=None)
        self.assertEqual(self.requests, [])
        self.submit.assert_not_called()

    def test_any_private_user_can_print_even_with_legacy_configuration(self):
        config_path = Path(self.directory) / "config.toml"
        sumatra = config_path.with_name("SumatraPDF.exe")
        sumatra.touch()
        config_path.write_text(
            'bot_token = "1:test"\nprinter_name = "Epson"\nsumatra_path = "SumatraPDF.exe"\n'
            'allowed_user_ids = [42]\n', encoding="utf-8",
        )
        self.config = load_config(config_path)
        self.update(user=42)
        self.update(user=99)
        self.assertEqual(self.replies, ["Submitted to Windows print queue."] * 2)
        self.assertEqual(self.submit.call_count, 2)

    def test_size_limit_applies_to_metadata_and_the_download_stream(self):
        self.update(size=MAX_BYTES + 1)
        self.assertEqual(self.requests, ["sendMessage"])
        self.body = LargeStream()
        self.update(message_id=2)
        self.assertEqual(self.replies, [SIZE_ERROR, SIZE_ERROR])
        self.submit.assert_not_called()

    def test_rejects_invalid_encrypted_and_out_of_range_pdfs(self):
        invalid = (b"not a PDF", b"%PDF-1.7\ninvalid", pdf(encrypted=True), pdf(0), pdf(51))
        for message_id, body in enumerate(invalid):
            with self.subTest(message_id=message_id):
                self.body = body
                self.update(message_id=message_id)
        self.assertEqual(len(self.replies), len(invalid))
        self.assertIn("Encrypted PDFs", self.replies[2])
        self.assertIn("1 to 50 pages", self.replies[-1])
        self.submit.assert_not_called()

    def test_prints_50_pages_and_cleans_up_the_temporary_file(self):
        self.body = pdf(50)

        def check_input(sumatra, queue, path):
            self.assertEqual(queue, self.config.queue)
            self.assertEqual(path.read_bytes(), self.body)
            self.assertEqual(self.jobs.status(42, 1), "submitting")
            return "submitted"

        self.submit.side_effect = check_input
        self.update()
        self.assertFalse(self.submit.call_args.args[2].exists())
        self.assertEqual(self.replies, ["Submitted to Windows print queue."])

    def test_redelivery_after_restart_is_deduplicated_but_resend_prints(self):
        self.update()
        with closing(sqlite3.connect(self.db_path)) as reopened:
            self.jobs = Jobs(reopened, "1")
            self.update()
            self.update(message_id=2)
        self.assertEqual(self.submit.call_count, 2)
        self.assertEqual(self.requests.count("getFile"), 2)

    def test_uncertain_attempt_is_never_automatically_resubmitted(self):
        self.jobs.claim(42, 1)
        self.update()
        self.submit.return_value = "uncertain"
        self.update(message_id=2)
        self.update(message_id=2)
        self.assertEqual(self.submit.call_count, 1)
        self.assertTrue(all("uncertain" in text for text in self.replies))

    def test_poll_acknowledges_only_after_processing(self):
        api = self.enterContext(patch("bot.Telegram", autospec=True)).return_value
        api.call.side_effect = [[{"update_id": 101}], KeyboardInterrupt]
        with patch("bot.handle_update") as handle, self.assertRaises(KeyboardInterrupt):
            poll(api, self.config, self.jobs)
        handle.assert_called_once_with(api, self.config, self.jobs, {"update_id": 101})
        self.assertEqual([call.kwargs["offset"] for call in api.call.call_args_list], [0, 102])
        self.assertEqual(api.call.call_args.kwargs["timeout"], 25)


class PrintCommandTests(unittest.TestCase):
    def test_reads_queue_paper_size_with_global_fallback(self):
        for user_size, expected_calls in ((9, 1), (None, 2)):
            with self.subTest(user_size=user_size):
                user = SimpleNamespace(PaperSize=user_size) if user_size else None
                printer = Mock()
                printer.GetPrinter.side_effect = [{"pDevMode": user}, {"pDevMode": SimpleNamespace(PaperSize=9)}]
                modules = {"win32print": printer, "pywintypes": SimpleNamespace(error=OSError)}
                with patch.dict("sys.modules", modules):
                    self.assertEqual(queue_paper_kind("Epson"), 9)
                self.assertEqual(printer.GetPrinter.call_count, expected_calls)
                printer.ClosePrinter.assert_called_once_with(printer.OpenPrinter.return_value)

    @patch("printing.subprocess.run")
    @patch("printing.queue_paper_kind", return_value=9)
    def test_sends_one_copy_to_named_queue_without_pdf_preferences(self, paper, run):
        run.return_value = subprocess.CompletedProcess([], 0)
        result = submit_pdf(Path("SumatraPDF.exe"), "EPSON ET-4750 Series", Path("a document.pdf"))
        self.assertEqual(result, "submitted")
        paper.assert_called_once_with("EPSON ET-4750 Series")
        self.assertEqual(run.call_args.args[0], [
            "SumatraPDF.exe", "-silent", "-print-to", "EPSON ET-4750 Series",
            "-print-settings", "ignore-pdf-print-settings,1x,paperkind=9", "a document.pdf",
        ])

    @patch("printing.subprocess.run")
    @patch("printing.queue_paper_kind", return_value=9)
    def test_timeout_is_distinguished_from_failure(self, paper, run):
        with self.assertLogs("printing"):
            run.side_effect = subprocess.TimeoutExpired([], 120)
            self.assertEqual(submit_pdf(Path("sumatra"), "Epson", Path("a.pdf")), "uncertain")
            run.side_effect = None
            run.return_value = subprocess.CompletedProcess([], 4)
            self.assertEqual(submit_pdf(Path("sumatra"), "Epson", Path("a.pdf")), "failed")
