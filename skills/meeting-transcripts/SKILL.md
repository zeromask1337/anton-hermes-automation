---
name: meeting-transcripts
description: "Find and read meeting transcripts the client drops into /opt/meetings. Use when asked about a meeting or call, who said or decided what, or when recent meetings are needed as context."
version: 1.0.0
metadata:
  hermes:
    tags: [meetings, transcripts, context]
---

# Meeting transcripts

The client puts meeting transcripts into `/opt/meetings` by hand. There is no audio and no transcription step here: the files are already text. The folder is mounted read-only. Never write, move, rename or delete anything in it.

## Discover

- List newest first: `ls -lt /opt/meetings`, or `find /opt/meetings -type f | sort` for subfolders.
- Any file can be a transcript. Supported: `.txt`, `.md`, `.srt`, `.vtt`, `.json`, `.docx`, `.pdf`.
- For `.docx` and `.pdf`, extract text with Python (`python-docx`, `pypdf`) before reading.

## Find and read

- Match by filename, date in the name, participants, or a keyword: `grep -ril "<term>" /opt/meetings`.
- Read only what the question needs. For long files use `sed -n 'a,bp'` or `head`/`tail` in ranges.
- Cite the file name and date in every answer that uses a transcript.
- If no transcript matches, say so. Do not guess what was said.

## Privacy

- Transcripts contain employees' and clients' personal data.
- Share only the part that answers the question. Do not paste whole transcripts into chat, especially group chats.
