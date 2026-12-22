MapleStory Multi-Queue Bot — 5-minute temporary message cleanup

INSTALL
1. Stop the running bot with Ctrl+C.
2. Back up queue.sqlite3.
3. Extract this ZIP into your existing bot folder.
4. Replace bot.py and README.txt. Keep your existing queue.sqlite3.
5. Start the bot with: py bot.py

MESSAGE CLEANUP
- Temporary public queue notifications sent by the bot are deleted after 5 minutes.
- Main queue panels are permanent and continue to work.
- This build is based on the multi-queue duration-fixed version and retains its queues,
  guest support, guest replacement, queue manager features, and per-queue settings.

TOKEN
Set your token in the same Command Prompt window before starting:
set DISCORD_BOT_TOKEN=YOUR_NEW_BOT_TOKEN
py bot.py
Never share your token or screenshots containing it.
