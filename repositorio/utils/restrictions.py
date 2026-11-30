"""Access control filters separating private DM administration from group configuration."""

from aiogram.enums import ChatType
from aiogram.filters import BaseFilter
from aiogram.types import CallbackQuery, Message

from ..consts import OWNER_IDS

_GROUP_TYPES = (ChatType.GROUP, ChatType.SUPERGROUP)


def _extract_user_and_chat(event: Message | CallbackQuery):
	user = getattr(event, "from_user", None)
	chat = getattr(event, "chat", None)
	if chat is None:
		msg = getattr(event, "message", None)
		chat = getattr(msg, "chat", None)
	return user, chat


class OwnerOnly(BaseFilter):
	"""Filter that only allows private DM messages or callbacks from configured owner IDs."""

	async def __call__(self, event: Message | CallbackQuery) -> bool:
		user, chat = _extract_user_and_chat(event)
		if user is None or user.id not in OWNER_IDS:
			return False
		return chat is not None and chat.type == ChatType.PRIVATE


class GroupOwner(BaseFilter):
	"""Filter that only allows group/supergroup interactions from configured owner IDs."""

	async def __call__(self, event: Message | CallbackQuery) -> bool:
		user, chat = _extract_user_and_chat(event)
		if user is None or user.id not in OWNER_IDS:
			return False
		return chat is not None and chat.type in _GROUP_TYPES
