# SAT Tutor Bot

A Telegram bot that runs an SAT tutoring program: groups, lessons, attendance, homework, and AI-powered question practice, all inside Telegram.

I built it to manage my SAT math student cohorts. Students, teachers and admins each get their own menus. The data lives in a Supabase database, which the [SAT Tutor Bot Dashboard](https://github.com/Shamshodbek08/SAT-tutor-bot-dashboard) also uses.

## What it does

**For students**
- Join a group with a join code. Staff review and approve each request.
- Submit homework and get reminders.
- Send a practice question (a photo or text) and get an answer with an explanation. Then try a similar question, and track progress over time.

**For teachers**
- Add lessons and homework items.
- Take attendance with one tap per student, then rate each student's participation and add notes. Absent students are asked for a reason automatically.
- See homework and attendance reports.

**For admins**
- Manage teachers, support staff, groups and join codes.
- Block, unblock or unenroll students.
- Get an AI-written summary of any student.
- Receive an automatic weekly report for every group, every Monday at 9 AM (Tashkent time).

## How the question practice works

1. A student sends a question photo. The bot reads the text with OCR (Tesseract).
2. It checks whether the question is already in the question bank, using image fingerprints (perceptual hashing) and the text.
3. If not, an AI model solves and explains it, and the question is saved to the bank for next time.
4. Answers can be flagged for review, so wrong explanations get caught and fixed.

## How it's built

| Part | Tool |
|---|---|
| Bot | Python, python-telegram-bot (with scheduled jobs) |
| Database | Supabase (PostgreSQL) |
| AI | OpenAI-compatible API for explanations, similar questions and summaries |
| Image reading | Tesseract OCR, Pillow, imagehash |
| Hosting | Docker container on Railway |

## Run it

Create a `.env` file with your Telegram bot token, Supabase URL and key, and AI API key. Then:

```bash
pip install -r requirements-bot.txt
python bot.py
```

Or with Docker:

```bash
docker build -t sat-tutor-bot .
docker run --env-file .env sat-tutor-bot
```
