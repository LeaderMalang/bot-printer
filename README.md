# Telegram PDF printer for Windows

The bot runs on the Windows PC that already prints to the Epson ET-4750 at `192.168.0.209`. Anyone who can message the bot can send a PDF as a document in a private Telegram chat. The bot submits one copy using the Epson queue’s Windows defaults. PDFs must be readable, unencrypted, at most 10 MB (10,000,000 bytes), and between 1 and 50 pages.

## Set up on the Windows PC

1. Install [Python 3.12 or newer](https://www.python.org/downloads/windows/) and [SumatraPDF 3.6.1 or newer](https://www.sumatrapdfreader.org/download-free-pdf-viewer). Open PowerShell in the project folder.
2. Find the exact Epson queue name and inspect its port. If Windows uses a discovery port that does not show the IP, verify the queue by printing a one-page PDF to it and checking the target Epson. Set the paper size, color, and duplex defaults in this queue’s **Printing preferences**.

   ```powershell
   Get-Printer | Format-Table Name, PortName, DriverName
   Get-PrinterPort | Format-Table Name, PrinterHostAddress
   ```

3. Create the environment and local configuration.

   ```powershell
   py -3 -m venv .venv
   .\.venv\Scripts\python.exe -m pip install -r requirements.txt
   Copy-Item config.example.toml config.toml
   notepad config.toml
   ```

4. Create a bot with [@BotFather](https://t.me/BotFather) and enter its token in `config.toml`. Set `printer_name` to the exact Windows queue name and `sumatra_path` to the executable’s full path. Keep the single quotes around the Windows path. Keep `config.toml` private.
5. Start the bot. If you’re upgrading an existing installation, restart the bot after copying the updated files. You can keep your current `config.toml`. The old `allowed_user_ids` setting is ignored and can be removed.

   ```powershell
   .\.venv\Scripts\python.exe bot.py
   ```

6. Send a one-page PDF in a private chat with the bot and verify that one copy comes out of the Epson at `192.168.0.209`.

## Run automatically

In **Task Scheduler**, create a task triggered **At log on** for the Windows account that passed the test print. Use that same account to run the task.

- **Program/script** — The project’s full path to `.venv\Scripts\python.exe`.
- **Add arguments** — The full path to `bot.py` in double quotes.
- **Start in** — The full path to the project folder.
- Under **Settings**, clear **Stop the task if it runs longer than**, enable a restart on failure, and set the task to avoid starting a new instance when one is already running.

Stop the foreground bot before starting the scheduled task, then repeat the one-page test with the task running. The PC needs to stay awake, signed in with this setup, and connected to Telegram and the printer. Run only one polling instance for the bot token. A token already configured with a Telegram webhook must have that webhook removed before this bot can poll.

## Job status

- **Submitted to Windows print queue** means the print command succeeded. Windows may hold a job while the printer is offline or out of paper. Inspect the Epson queue before resending.
- A failed or uncertain submission is reported in Telegram. The bot does not automatically submit it again. Check the Windows queue and the physical printer before resending.
- `print-jobs.sqlite3` records submitted, failed, and uncertain attempts so Telegram redelivery of the same message does not print another copy. Keep this database alongside `config.toml` when restarting or updating the bot. Sending the PDF as a new message requests a new print.

The application tests run with `python -m unittest discover -s tests`. They use a simulated Telegram API and print command.
