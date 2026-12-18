# Formats and limits

## Backup layout (iOS 10 and later)

- `Info.plist`: device name, model, iOS version, backup date, installed apps.
- `Manifest.plist`: `IsEncrypted`, and for encrypted backups the `BackupKeyBag` and `ManifestKey`.
- `Manifest.db`: SQLite table `Files(fileID, domain, relativePath, flags, file)`. `fileID` is
  SHA-1 of `domain-relativePath`; the data sits at `<first 2 hex>/<fileID>`. `file` is an
  NSKeyedArchiver plist with size, dates, protection class and (encrypted) the wrapped file key.
- Backups from iOS 9 and earlier use `Manifest.mbdb`; they aren't supported.

Common files: `HomeDomain/Library/SMS/sms.db` (messages), `MediaDomain/Library/SMS/Attachments/`,
`AppDomainGroup-group.com.apple.notes/NoteStore.sqlite` (notes) and `Accounts/<id>/Media/` (note
attachments), `HomeDomain/Library/AddressBook/AddressBook.sqlitedb` (contacts),
`HomeDomain/Library/CallHistoryDB/CallHistory.storedata` (calls), `CameraRollDomain/Media/DCIM/`
(camera roll), `HomeDomain/Library/Voicemail/`, `MediaDomain/Media/Recordings/` (voice memos),
`HomeDomain/Library/Safari/History.db`.

## Encryption

Password -> PBKDF2-HMAC-SHA256 (salt DPSL, DPIC rounds, usually 10,000,000) -> PBKDF2-HMAC-SHA1
(salt SALT, ITER rounds) = key that unwraps (RFC 3394) each protection-class key in the keybag. The
class key unwraps the Manifest.db key and each file's own key; data is AES-256-CBC with a zero IV, cut
to the recorded size. A wrong password fails the unwrap check and the scripts say "wrong backup password".

## Messages (sms.db on a phone, chat.db on a Mac)

Tables `message`, `handle` (phone numbers and emails), `chat`, `chat_message_join`,
`chat_handle_join`, `attachment`, `message_attachment_join`. Dates are seconds or nanoseconds since
2001-01-01 UTC. Since iOS 16 / macOS Ventura most `text` values are empty and the words are in
`attributedBody` (an NSArchiver typedstream). Reactions (tapbacks) are rows with
`associated_message_type` 2000-2007 (3000+ removes one) pointing at the target's GUID; they're folded
into the message they react to. Shown: edited marks, unsent messages, send effects, group renames and
member changes, audio messages. Not decoded: Apple Pay amounts, app (iMessage extension) payloads,
handwriting and Digital Touch drawings (labeled instead).

## Notes (NoteStore.sqlite)

Each note body in `ZICNOTEDATA.ZDATA` is a gzipped protocol buffer: the text plus attribute runs
(lengths in UTF-16 units) with paragraph style (title 0, heading 1, subheading 2, monospaced 4, dotted
list 100, dashed 101, numbered 102, checklist 103), indent, checklist state, block quote, bold/italic,
underline, strikethrough, links and attachment IDs. Tables are separate CRDT protobufs in
`ZMERGEABLEDATA`. Attachment files are under `Accounts/<account>/Media/<media id>/`; drawings and scans
fall back to their preview image under `FallbackImages/` when present.

Locked notes: PBKDF2-SHA256 of the Notes password -> AES key unwrap -> AES-GCM. Notes locked with the
**device passcode** (iOS 16+ option) use a key in the phone's Secure Enclave and can't be opened from a
backup. Text recognized inside scans and handwriting isn't exported.

Old notes.sqlite (iOS 8 and earlier): `ZNOTE` + `ZNOTEBODY.ZCONTENT` HTML.

## iCloud data download

Zip parts named like `iCloud Photos Part 3 of 9.zip`. Photos parts hold `Photos/` media plus
`Photo Details.csv` (`imgName, fileChecksum, favorite, hidden, deleted, originalCreationDate,
viewCount, importDate`; dates like `Saturday December 12,2020 8:11 AM GMT`) and `Albums/*.csv`
lists. Matching uses the CSV in the same part first, then a unique file name across parts.
