# Making a backup, finding it, and getting the iCloud data download

## Back up the phone to a computer

**Mac (macOS Catalina or later):** connect the phone, open Finder, click the phone in the sidebar, choose
**General > Back up all of the data on your iPhone to this Mac**, then **Back Up Now**. Tick
**Encrypt local backup** to include saved passwords, Health and Wi-Fi settings; you'll set a password.
Write it down: it can't be recovered.

**Windows:** install **Apple Devices** (Windows 11) or **iTunes** from the Microsoft Store, connect the
phone, select it, choose **Back up all of the data on your iPhone to this computer**, then **Back Up Now**.

A backup takes from minutes to hours. Wait until it says it's done: a half-finished backup has a
Manifest.db but many files without data (info.py warns about that).

## Where backups are stored

| System | Folder |
|---|---|
| macOS | `~/Library/Application Support/MobileSync/Backup/` |
| Windows, Apple Devices / Store iTunes | `%USERPROFILE%\Apple\MobileSync\Backup\` |
| Windows, iTunes from apple.com | `%APPDATA%\Apple Computer\MobileSync\Backup\` |

Each backup is one folder named after the device ID (for example `00008110-001A2B3C4D5E`). Copying that
folder elsewhere (an external drive) is fine: point the scripts at the copy.

## macOS privacy: Full Disk Access

macOS blocks apps from reading the Backup folder, `~/Library/Messages` and the Notes container until
they have Full Disk Access. If a script says it can't read a path, open **System Settings > Privacy &
Security > Full Disk Access** and turn on the app running the agent (Terminal, iTerm, VS Code, the Claude
app), then quit and reopen that app.

## Encrypted backups

- The password is the one chosen for **Encrypt local backup**, not the phone's passcode.
- Put it in an environment variable and pass its name: `export BACKUP_PASSWORD='...'` then
  `--password-env BACKUP_PASSWORD` (or `--password-file file.txt`). This keeps it out of shell history
  and chat logs.
- Forgotten password: it can't be recovered or cracked here. On the phone: **Settings > General >
  Transfer or Reset iPhone > Reset > Reset All Settings** removes it (data stays), then make a new backup.
- Opening an encrypted backup takes a few seconds (10 million rounds of PBKDF2). Large files decrypt
  faster when Python's `cryptography` package or the `openssl` command is present; otherwise a built-in
  AES runs at about 1 MB per second.

## Messages in iCloud

With **Messages in iCloud** turned on, the phone's backup may not include messages (they sync instead),
and old photos may be offloaded. On a Mac signed in to the same account, `messages.py mac` reads the full
synced history. Attachments that were never downloaded to that device are reported as missing.

## The iCloud data download (privacy.apple.com)

1. Sign in at privacy.apple.com, choose **Get a copy of your data**.
2. Pick the kinds of data (iCloud Photos, iCloud Drive, Notes, Contacts, Calendars, Mail...) and the
   largest part size offered.
3. Apple emails when it's ready (up to about a week). Download **every** part into one folder.
4. Run `icloud.py FOLDER` to see what came and whether any part is missing.

Data protected by Advanced Data Protection (end-to-end encrypted) isn't in the download, and Messages
are never included; use a backup or a Mac for those.
