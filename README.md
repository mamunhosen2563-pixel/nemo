# Nemo Bot

Telegram folder forwarder & product matcher (`@Nemo_msg_bot`).

> **Important:** Set this GitHub repository to **Private** because `nemo_user.session` contains your Telegram user session.

## Render Environment Variables

Add these 8 variables in Render -> **Environment**:

- `NEMO_BOT_TOKEN`
- `TELEGRAM_API_ID`
- `TELEGRAM_API_HASH`
- `NEMO_TARGET_CHAT_ID`
- `TARGET_FOLDERS` (`Garbuska 1,Garbuska 2`)
- `MAX_MESSAGE_LENGTH` (`500`)
- `STOCK_OUT_CHAT_ID` (`-5063158876`)
- `GOOGLE_SHEET_CSV_URL`
