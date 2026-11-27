import logging
import subprocess
from pathlib import Path

from pypdf import PdfReader
from pypdf.errors import FileNotDecryptedError, PdfReadError, WrongPasswordError

MAX_BYTES = 10_000_000
MAX_PAGES = 50
SIZE_ERROR = "The file exceeds the 10 MB limit."
LOG = logging.getLogger(__name__)


class InvalidDocument(Exception):
    pass


def validate_pdf(path: Path) -> None:
    try:
        with path.open("rb") as file:
            reader = PdfReader(file, strict=True)
            if reader.is_encrypted:
                raise InvalidDocument("Encrypted PDFs are not supported.")
            pages = len(reader.pages)
    except (FileNotDecryptedError, WrongPasswordError):
        raise InvalidDocument("Encrypted PDFs are not supported.") from None
    except (PdfReadError, ValueError, TypeError, KeyError, IndexError, RecursionError):
        raise InvalidDocument("Send a readable PDF as a Telegram document.") from None

    if not 1 <= pages <= MAX_PAGES:
        raise InvalidDocument("The PDF must have 1 to 50 pages.")


def queue_paper_kind(queue: str) -> int:
    import pywintypes
    import win32print

    try:
        handle = win32print.OpenPrinter(queue)
        try:
            defaults = win32print.GetPrinter(handle, 9)["pDevMode"]
            if defaults is None:
                defaults = win32print.GetPrinter(handle, 8)["pDevMode"]
        finally:
            win32print.ClosePrinter(handle)
    except pywintypes.error as error:
        raise OSError("Could not read the Windows printer preferences.") from error

    if defaults is None or defaults.PaperSize <= 0:
        raise OSError("Select a paper size in the Windows printer preferences.")
    return defaults.PaperSize


def submit_pdf(sumatra: Path, queue: str, path: Path) -> str:
    try:
        paper = queue_paper_kind(queue)
    except OSError as error:
        LOG.error("%s", error)
        return "failed"

    # SumatraPDF otherwise derives the paper size from the first PDF page.
    command = [
        str(sumatra),
        "-silent",
        "-print-to",
        queue,
        "-print-settings",
        f"ignore-pdf-print-settings,1x,paperkind={paper}",
        str(path),
    ]
    try:
        result = subprocess.run(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            timeout=120,
            check=False,
        )
    except subprocess.TimeoutExpired:
        LOG.warning("Print command timed out")
        return "uncertain"
    except OSError as error:
        LOG.error("Could not start SumatraPDF (%s)", type(error).__name__)
        return "failed"

    if result.returncode == 0:
        return "submitted"

    LOG.warning("SumatraPDF exited with code %d", result.returncode)
    return "failed"
