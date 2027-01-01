# SRTTS Telegram bot — build notes

Text and documents to voice notes, on the four SRTTS voices (حسناء، مروان، أحمد، ريان).

## What it is

- `bot.py` — the whole bot: long polling or webhook, text and document handling, chunking, synthesis, ogg/opus conversion.
- `Dockerfile` — python:3.11-slim + ffmpeg + poppler-utils, the ptts 0.10.2 x86_64 Linux binary, and the model files baked in.
- `fetch_models.sh` — pulls `models/ar` and `models/en` (q4k) plus the four voices from
  https://huggingface.co/AhmedWaelOmran/srtts-models at image build time.
- `render.yaml` — Render free web service, Docker runtime, webhook mode.

## Why webhook and not polling

A free Render instance spins down after 15 minutes without inbound traffic. A long-polling
worker makes no inbound requests, so it would never wake. The webhook gives the service a
public HTTPS URL, Telegram's POST wakes it, and the handler answers 200 immediately and
sends the voice note when the audio is ready.

## Measured numbers (one x86 core, q4k)

| input | audio | generation |
|---|---|---|
| one line, 33 chars | 2.6 s | 0.53 s |
| sentence, 60 chars | 5.1 s | 1.08 s |
| message, 151 chars | 11.9 s | 1.75 s |
| page, 1,723 chars | 80.7 s | 13.3 s |

Peak RSS 216-288 MB. Render free is 0.1 CPU / 512 MB, so multiply the generation column by
about ten, and add about a minute for the first message after the service has slept.

## Documents

- PDF: `pdftotext` (poppler) first, pypdf as fallback. pypdf returns Arabic in presentation
  forms and visual order, which reads as garbage; pdftotext returns logical order.
- docx: python-docx. txt/md/csv: decoded as utf-8, cp1256, latin-1.
- .doc/.rtf/.odt: refused with a message asking for PDF or docx (no LibreOffice in the image).

## Deploy

1. `BOT_TOKEN` — from BotFather, saved through the vault link, never pasted in chat.
2. Create the Render service from this folder (Blueprint reads `render.yaml`), region frankfurt.
3. Set `WEBHOOK_URL` to the service URL once Render gives it, `WEBHOOK_SECRET` is generated.
4. First message after deploy wakes it; the webhook is set on boot by `setWebhook`.

## The sleep trade-off

A free Render workspace gets 750 instance-hours a month, shared by every free service in it
(UltraHost, TahmilFilesBot and the rest). Keeping this bot awake 24/7 with an external pinger
(UptimeRobot every 5 minutes) would remove the one-minute first-message delay, but a full
month is ~744 hours, so it would eat the whole allowance and starve the other bots. Letting it
sleep is the considerate default: it only burns hours while it is being used.
