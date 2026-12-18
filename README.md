# Phone Backup Exporter: Export iMessages, Text Messages and Apple Notes From an iPhone Backup

An open-source **AI agent skill** that gets your own data out of an iPhone backup, a Mac, or an iCloud data download, and turns it into files you can read, keep and move. Ask your AI assistant in plain words: export my texts with Mom to PDF, move my notes to Obsidian, get the photos out of my old phone's backup, find the message with the gate code, rebuild my iCloud photo download with the right dates.

Apple keeps this data in SQLite databases, binary plists and protocol buffers, often encrypted, and the tools that read it are mostly paid apps. This skill gives your assistant **tested Python scripts** that read the real files (`Manifest.db`, `sms.db`, `chat.db`, `NoteStore.sqlite`) on your own computer, with nothing uploaded.

Works with **Claude Code, Claude.ai, ChatGPT, OpenAI Codex, Cursor, GitHub Copilot, Gemini CLI** and any agent that supports the open [Agent Skills](https://agentskills.io) format. Plain Python 3.9+, no dependencies, works offline. Not affiliated with Apple; iPhone, iMessage and iCloud are Apple's trademarks.

**Guide and FAQ:** [lorchlabs.com/skills/phone-backup-exporter](https://lorchlabs.com/skills/phone-backup-exporter)

## Questions it answers

### How do I export iMessages or text messages to PDF?
`messages.py BACKUP --chat "Mom" -o "Texts with Mom" --pdf` makes a page per conversation that looks like Messages (bubbles, photos and videos inline, reactions, edits, group changes, searchable), a PDF when Chrome or Edge is installed, a `.txt` transcript and `messages.csv`. Works from an iPhone backup or straight from a Mac (`mac`). `--xlsx` adds Excel.

### How do I export Apple Notes to Markdown or Obsidian?
`notes.py mac -o "My notes"` (or a backup) writes every note as Markdown in one folder per Notes folder, with headings, checklists, lists, links, tables and images, front matter with dates, plus HTML pages and `notes.csv`. Locked notes open with your Notes password. Notion, Bear and Google Docs import the Markdown too.

### How do I open or extract an iPhone backup?
`info.py` finds the backups on your computer and says what's in each. `extract.py BACKUP -o out --what photos,contacts,calls,voicemail,voice-memos,safari` pulls those out; `--what all-files` rebuilds the whole backup as normal folders.

### How do I decrypt an encrypted iPhone backup?
Put the backup password in an environment variable and pass `--password-env VAR` to any script. The skill implements the backup encryption (PBKDF2, AES key wrap, AES-256) in plain Python, so it works without extra installs. A forgotten password can't be recovered; `references/making-a-backup.md` explains the reset.

### How do I get photos out of an iCloud data download with the right dates?
Apple's privacy site delivers iCloud Photos as many zip parts plus `Photo Details.csv`. `icloud.py FOLDER --photos -o "Photo library"` reads all parts in place, files photos by year and month, sets each file's date from the CSV, skips Recently Deleted, rebuilds albums and warns about missing parts.

### Where are iPhone backups stored?
Mac: `~/Library/Application Support/MobileSync/Backup/`. Windows: `%USERPROFILE%\Apple\MobileSync\Backup\` or `%APPDATA%\Apple Computer\MobileSync\Backup\`. `info.py` with no input looks in all of them.

An **iPhone backup extractor**, **iMessage exporter**, **Apple Notes exporter** and **iPhone backup viewer** your AI assistant runs on your own files.

## Example output

`messages.py ~/Backups/00008110-001A --chat "Hiking" -o hiking-texts`:

```text
**Done:** 1 conversations, 6 messages exported to `hiking-texts`

| Attachments copied | 1 |
| Attachments missing | 1 |

Open `index.html` to browse. Files: `index.html`, `messages.csv`, `conversations/`, `attachments/`

- Warning: 1 attachments are listed in the messages but aren't in this backup (deleted, offloaded to iCloud, or never downloaded).
```

## Install

### Claude Code

```text
/plugin marketplace add LorchZachery/phone-backup-exporter
/plugin install phone-backup-exporter@phone-backup-exporter
```

### Codex, Cursor, GitHub Copilot, Gemini CLI and other agents

```bash
npx skills add LorchZachery/phone-backup-exporter
```

This uses the open-source [`skills`](https://github.com/vercel-labs/skills) installer (needs Node.js) and asks which agents to install for.

### Claude.ai and the Claude desktop app

1. Download `phone-backup-exporter.zip` from this repo's [Releases](https://github.com/LorchZachery/phone-backup-exporter/releases) page.
2. In Claude, open **Customize > Skills** (on some plans and versions this is under **Settings**), choose **Add**, then **Upload skill**, and select the zip.
3. Turn the skill on. Skills need code execution enabled; on Team and Enterprise plans an admin may need to allow uploads.

A backup is usually far too big to upload to a chat: use the skill in an agent that runs on your computer (Claude Code, Codex, Cursor, the Claude desktop app with your folder connected) for whole backups, and upload single files (`sms.db`, `chat.db`, `NoteStore.sqlite`) to chat apps.

### ChatGPT

1. Download `phone-backup-exporter.zip` from [Releases](https://github.com/LorchZachery/phone-backup-exporter/releases).
2. In ChatGPT, open **Skills** (at the time of writing: **Plugins** in the sidebar, then the **Skills** tab), choose **Add**, then **Upload from your computer**.
3. Skills in ChatGPT are currently available on Business, Enterprise, Healthcare and Edu workspaces, and a workspace admin may need to enable skill uploads. Menu names change; check OpenAI's help center if yours differ.

### Remote MCP server: ChatGPT, Claude and other apps, nothing to install

The same scripts also run as a free remote MCP server. No account, no sign-in:

```text
https://phonebackup-mcp.lorchlabs.com/mcp
```

- **ChatGPT**: open **Plugins**, choose **+**, then **Add custom MCP server**, paste the URL and pick **No authentication**.
- **Claude**: **Customize > Connectors > Add custom connector**, paste the URL, choose **No sign-in**.
- **Claude Code**: `claude mcp add --transport http phone-backup-exporter https://phonebackup-mcp.lorchlabs.com/mcp`
- **Codex**: `codex mcp add phone-backup-exporter --url https://phonebackup-mcp.lorchlabs.com/mcp`

Files are processed in memory and deleted when the tool finishes. Setup for VS Code, Cursor and other clients: [lorchlabs.com/mcp](https://lorchlabs.com/mcp).

### Manual install

Copy the `skills/phone-backup-exporter` folder into your agent's skills folder (for example `~/.claude/skills/` for Claude Code).

## How to use it

Point the assistant at a backup (or say "my Mac") and ask, for example:

- "What backups do I have, and what's in the newest one?"
- "Export all my texts with Alex to PDF, with the photos."
- "Move all my notes to Obsidian."
- "My backup is encrypted. The password is in the BACKUP_PASSWORD variable. Get the voice memos out."
- "When did Sam send me the address of the cabin?"
- "Put my contacts from the old phone's backup into a VCF I can import into Gmail."
- "I downloaded my iCloud data, 14 zip files. Make one photo library with the right dates."

## The scripts

All in `skills/phone-backup-exporter/scripts/`, Python 3.9+ standard library only, each with `--help`, a markdown report by default and `--json`:

| Script | What it does |
|---|---|
| `info.py` | Find backups on this computer; say what any input is and count messages, notes, photos, contacts and calls |
| `messages.py` | List, search, count and export texts and iMessages (HTML pages, PDF, TXT, CSV, Excel, JSON, attachments) |
| `notes.py` | List, search, show and export notes (Markdown, HTML, TXT, CSV, JSON, attachments), locked notes, old notes.sqlite |
| `extract.py` | Photos, contacts (VCF), call history, voicemail, voice memos, Safari history, any file, or the whole backup |
| `icloud.py` | Inventory, photo library with dates and albums, notes, and merged folders from an iCloud data download |

Every script only reads its input and writes into a new folder. Run the tests with `python3 -m unittest discover -s tests`; `tests/make_fixtures.py` builds a plain and an encrypted sample backup, a Mac Messages and Notes folder, and a sample iCloud download. Note bodies and tables in the samples are real Notes data from [apple_cloud_notes_parser](https://github.com/threeplanetssoftware/apple_cloud_notes_parser) (MIT).

## FAQ

**Does it upload anything?**
No. The scripts make no network requests. Exports are plain files and pages that load nothing from the internet.

**Some photos in my messages are missing.**
With Messages in iCloud or Optimize Storage, older attachments live only in iCloud and aren't in a backup. The report counts them. A Mac signed in to the same account may have more (`messages.py mac`).

**Messages from my backup are empty or few.**
With Messages in iCloud turned on, backups can leave messages out because they sync instead. Export from a Mac that has the full history, or turn Messages in iCloud off, let the phone download everything, and back up again.

**Can it read a locked note?**
Yes, with the Notes password (`--notes-password-env`). Notes locked with the device passcode (an iOS 16+ option) use a key that never leaves the phone and can't be opened from a backup.

**Does it work on Windows?**
Yes. Backups made by iTunes or the Apple Devices app on Windows use the same format.

**What about iOS 9 and older backups?**
Those use the older `Manifest.mbdb` format, which isn't supported.

## License

[MIT](LICENSE)

More free skills from Lorch Labs: [MBOX viewer (open Gmail Takeout email archives)](https://github.com/LorchZachery/mbox-viewer) · [Outlook MSG file viewer](https://github.com/LorchZachery/msg-file-viewer) · [VCF contacts converter](https://github.com/LorchZachery/vcf-contacts-converter) · [Photo date fixer](https://github.com/LorchZachery/photo-date-fixer) · [Wrapped for any app](https://github.com/LorchZachery/wrapped-anything) · [CSV to ICS converter](https://github.com/LorchZachery/csv-to-ics-converter)

<sub>Made by Lorch Labs LLC · [lorchlabs.com](https://lorchlabs.com) · [admin@lorchlabs.com](mailto:admin@lorchlabs.com)</sub>
