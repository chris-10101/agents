"""A small Telegram bot client. It only ever talks to its owner."""

import httpx

from core.keychain import get_secret

MAX_MESSAGE = 4096


class TelegramError(RuntimeError):
    pass


class Telegram:
    def __init__(self, token: str, owner_id: int, client: httpx.Client | None = None):
        self._base = f"https://api.telegram.org/bot{token}"
        self.owner_id = owner_id
        self._client = client or httpx.Client(timeout=70)

    @classmethod
    def from_keychain(cls) -> "Telegram":
        return cls(get_secret("telegram_bot_token"), int(get_secret("telegram_user_id")))

    def call(self, method: str, **params):
        # Raised "from None" with our own text: httpx errors can include the URL, and so the token.
        try:
            data = self._client.post(f"{self._base}/{method}", json=params).json()
        except httpx.HTTPError as error:
            raise TelegramError(f"Telegram {method} failed: {type(error).__name__}") from None
        except ValueError:
            raise TelegramError(f"Telegram {method} returned something other than JSON") from None
        if not data.get("ok"):
            raise TelegramError(f"Telegram {method} failed: {data.get('description', 'unknown error')}")
        return data["result"]

    def send(self, text: str, reply_markup: dict | None = None) -> int:
        params = {"chat_id": self.owner_id, "text": text[:MAX_MESSAGE],
                  "link_preview_options": {"is_disabled": True}}
        if reply_markup:
            params["reply_markup"] = reply_markup
        return self.call("sendMessage", **params)["message_id"]

    def edit(self, message_id: int, text: str) -> None:
        """Replace a message's text and remove its buttons."""
        self.call("editMessageText", chat_id=self.owner_id, message_id=message_id,
                  text=text[:MAX_MESSAGE], link_preview_options={"is_disabled": True})

    def updates(self, offset: int, wait: int = 50) -> list[dict]:
        return self.call("getUpdates", offset=offset, timeout=wait,
                         allowed_updates=["message", "callback_query"])
