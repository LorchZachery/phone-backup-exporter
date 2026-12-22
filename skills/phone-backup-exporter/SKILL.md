---
name: phone-backup-exporter
description: iPhone backup extractor and iMessage exporter that runs tested scripts on the real files instead of guessing. Use when someone wants to export iMessages or text messages from an iPhone or Mac (to PDF, HTML, CSV or Excel, with photos and reactions), search old texts or save and print a text conversation, read the texts in a backup after a phone broke, export Apple Notes (to Markdown for Obsidian, HTML or text, with checklists, tables, images and locked notes), open or browse an iPhone backup made by Finder or iTunes, decrypt an encrypted iPhone backup with its password, get photos, contacts, call history, voicemail or voice memos out of a backup, find where iPhone backups are stored, or sort out an iCloud data download from privacy.apple.com (merge the zip parts, rebuild the photo library with the right dates and albums from Photo Details.csv). Reads sms.db, chat.db, NoteStore.sqlite and Manifest.db directly, offline; nothing is uploaded and the input is never changed. Not affiliated with Apple.
license: MIT
compatibility: Python 3.9+ standard library only. Works offline on macOS, Windows and Linux. Encrypted backups decrypt faster when the cryptography package or the openssl command is present; PDFs use Chrome, Edge or Chromium if installed.
metadata:
  author: Lorch Labs LLC
  version: "1.0.1"
---

# Phone Backup Exporter

Read a phone backup, a Mac's Messages and Notes, or an iCloud data download with deterministic scripts. These are SQLite databases, binary plists, protobufs and (for encrypted backups) AES: **never guess at their contents, hand-write SQL against them, or retype messages into a file.** Run the scripts, then report what they printed.

## Ground rules (always)

- **Start with `info.py`.** With no argument it finds the backups on this computer; with a path it says what the input is (backup, sms.db, chat.db, NoteStore.sqlite, iCloud download) and counts messages, notes, photos, contacts and calls.
- **This is private data.** Work locally. Quote only what the user asked about; don't paste whole conversations, phone numbers or notes into the chat unless asked.
- **Never change the input.** Scripts only read it and write into a new output folder (`-o`). They refuse a folder that already has files; `--overwrite` only replaces an earlier export made by these scripts.
- **Passwords never go on the command line or into the chat log.** For an encrypted backup ask the user to put the password in an environment variable or a file, then pass `--password-env VAR` or `--password-file FILE`. (`BACKUP_PASSWORD` is read automatically.) The backup password is the one set in Finder/iTunes for "Encrypt local backup", not the phone passcode. Locked notes use the Notes password: `--notes-password-env VAR`.
- **Report every count and warning** the scripts print (attachments missing from the backup, locked notes skipped, missing zip parts, incomplete backups). Never summarize a warning away.

## Where the data is

| What | Where |
|---|---|
| iPhone backups on a Mac | `~/Library/Application Support/MobileSync/Backup/<id>/` (Terminal needs Full Disk Access) |
| iPhone backups on Windows | `%APPDATA%\Apple Computer\MobileSync\Backup\` or `%USERPROFILE%\Apple\MobileSync\Backup\` (Microsoft Store iTunes / Apple Devices) |
| Messages on a Mac | pass `mac` (reads `~/Library/Messages/chat.db`; needs Full Disk Access) |
| Notes on a Mac | pass `mac` (reads `~/Library/Group Containers/group.com.apple.notes/NoteStore.sqlite`) |
| iCloud data download | the zip parts from privacy.apple.com > Get a copy of your data |

No backup yet? See `references/making-a-backup.md` (Finder or the Apple Devices app; tick "Encrypt local backup" to include passwords and Health, and remember that password).

## Running the scripts

Scripts are in `scripts/` next to this file. Every script has `--help`, prints a markdown report by default and JSON with `--json`. Exit code 0 is success; 1 is bad input (the message says why); 2 is a mistyped option. Input for the backup scripts: a backup folder, the Backup folder that holds several (pick with `--backup NAME_OR_NUMBER`, default newest), a .zip of one, `mac`, or a single database file. On Windows, use `py` (or `python`) if `python3` isn't found.

### info.py: what is this, what's in it
```bash
python3 scripts/info.py                       # list backups on this computer
python3 scripts/info.py "/path/to/Backup/00008110-..." --password-env BACKUP_PASSWORD
```

### messages.py: texts and iMessages
```bash
python3 scripts/messages.py BACKUP                              # conversations, newest first
python3 scripts/messages.py BACKUP --search "address" --context 2
python3 scripts/messages.py BACKUP --chat "Mom" --after 2024-01-01 -o "Texts with Mom"
python3 scripts/messages.py mac --chat "+1 555 555 0101" -o out --pdf --xlsx
python3 scripts/messages.py BACKUP --count-by month --chat "Alex"
```
Export makes `index.html`, one page per conversation (chat bubbles, photos and videos inline, reactions, edits, group events; searchable), a `.txt` transcript per conversation, `messages.csv`, and `attachments/`. `--pdf` prints each conversation with Chrome/Edge; `--xlsx` and `--json-file` add more. `--chat` takes a name, number, email or the list number and can repeat. Contact names come from the backup's own contacts; for `mac` or a bare chat.db add `--contacts contacts.vcf`. HEIC photos show inline only in Safari (others get a link).

### notes.py: notes
```bash
python3 scripts/notes.py BACKUP                       # list notes, folders, dates
python3 scripts/notes.py BACKUP --search "wifi password"
python3 scripts/notes.py BACKUP --show "Packing list"
python3 scripts/notes.py mac -o "Notes export"        # Markdown + HTML + notes.csv + attachments
```
Markdown keeps headings, checklists (`- [x]`), lists, links, bold/italic, tables and images, with front matter (title, folder, dates) for Obsidian; files get the note's modified date. `--only md,html,txt,csv,json,attachments`, `--folder NAME`, `--flat`, `--include-deleted`. Also reads the old iOS 8 notes.sqlite.

### extract.py: photos, contacts, calls and more
```bash
python3 scripts/extract.py BACKUP --list                                   # what the backup holds
python3 scripts/extract.py BACKUP -o out --what photos,contacts,calls       # also voicemail, voice-memos, safari
python3 scripts/extract.py BACKUP -o out --what all-files                   # whole backup as normal folders (decrypted)
python3 scripts/extract.py BACKUP -o out --domain AppDomain-net.whatsapp --path "*.sqlite"
```
Contacts come out as `contacts.vcf` (imports into Android, Gmail, Outlook) plus `contacts.csv`; calls as `calls.csv`; voicemail and voice memos named by date and caller or title. `--dry-run` counts first.

### icloud.py: the data download from privacy.apple.com
```bash
python3 scripts/icloud.py "~/Downloads/iCloud export"                # what's inside, missing parts
python3 scripts/icloud.py "~/Downloads/iCloud export" --photos -o "Photo library"
python3 scripts/icloud.py "~/Downloads/iCloud export" --merge -o everything
```
`--photos` reads every zip part in place, puts photos and videos in `Photos/YEAR/MONTH`, sets each file's date from `Photo Details.csv` (originalCreationDate), leaves Recently Deleted out (`--include-deleted`), and rebuilds albums as folders (hard links, no extra space). For EXIF dates inside the files, follow up with the photo-date-fixer skill. Contacts (.vcf), calendars (.ics) and mail (.mbox) in the download are standard files: name them for the user.

## Answering common asks

- "Export my texts with X to PDF": `messages.py SRC --chat X -o OUT --pdf`; give the PDF path. No Chrome: point at the conversation `.html` and Print > Save as PDF.
- "Find the message where..." : `messages.py SRC --search "..." --context 2` and quote only the hits.
- "Move my notes to Obsidian / Notion / Google Docs": `notes.py SRC -o OUT --only md,attachments` (Notion and Docs import Markdown).
- "My backup is encrypted and I forgot the password": it can't be recovered here; the only fix is resetting the encryption on the phone (Settings > General > Transfer or Reset > Reset > Reset All Settings) and making a new backup.
- "Where is my backup?": `info.py` with no input.

## References

- `references/making-a-backup.md`: making a backup on Mac and Windows, encryption, Full Disk Access, getting the iCloud data download.
- `references/formats.md`: what each database holds, encryption details, and known limits (iOS 9 and earlier, device-passcode locked notes, handwriting and scan text).
