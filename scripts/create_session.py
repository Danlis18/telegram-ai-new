import asyncio

from telethon import TelegramClient
from telethon.sessions import StringSession


async def main():
    api_id = int(input("TELEGRAM_API_ID: ").strip())
    api_hash = input("TELEGRAM_API_HASH: ").strip()
    async with TelegramClient(StringSession(), api_id, api_hash) as client:
        print("\nSession string (keep secret; add only to Railway Variables):")
        print("  TELEGRAM_SESSION            - for collecting news from Telegram channels")
        print("  TELEGRAM_PUBLISHER_SESSION  - for publishing with Premium emoji (an account with Telegram Premium)")
        print("Run the script once for each: one string must never be used in both.\n")
        print(client.session.save())


if __name__ == "__main__":
    asyncio.run(main())
