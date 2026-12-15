"""Opt-in community questions. Never forward Telegram reply snapshots to a model."""

from __future__ import annotations

import re
import unicodedata
from dataclasses import replace
from datetime import timedelta

from aiogram import Bot
from aiogram.filters import Filter
from aiogram.types import Message
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.db.models import ChatMessage, MessageVersion, QaTrace, User
from bot.db.repos.feature_flag import FeatureFlagRepo
from bot.handlers.vouch import INVITE_STATUS_FLAG
from bot.services.evidence import EvidenceBundle
from bot.services.forget_predicate import forget_excludes_expression
from bot.services.qa_guardrails import contains_secret_like_data
from bot.services.qa_trigger import (
    MAX_USER_QUERY_CHARS,
    ShkoderQuestionFilter,
    TriggeredQuestion,
    _normalise_query,
)

INTRO_HEADERS = ("🎉 Новый участник", "🎉 Интро", "🔄 Обновлённое интро")
CONTEXT_FLAG = "memory.qa.contextual_question.enabled"
INTRO_HELP = (
    "После одобрения я отправляю приглашение. Новое интро появляется, когда человек "
    "вступает в чат. Чтобы найти уже опубликованное интро, перешли мне в личку "
    "текстовое сообщение автора из группы. Лучше выбрать что-то длиннее «привет» — "
    "я ищу по точному совпадению текста."
)
INVITE_HELP = (
    "Я на связи. После одобрения человек сам вступает в группу. Пусть откроет личку со мной "
    "и нажмёт на ссылку. Если не получается, пусть напишет, что показывает Telegram."
)
CLARIFY = (
    "Про какую тему собрать ответы? Ответь на исходное сообщение или напиши пару ключевых слов."
)
RETRY = re.compile(r"^(?:поищи|ищи|проверь|посмотри)\s+(?:лучше|ещ[её](?: раз)?|снова)\b", re.I)
SUMMARY = re.compile(
    r"саммари|суммариз|резюмир|что писали|собери (?:опыт|мнения)|на эту тему", re.I
)
MEETING = re.compile(r"\b(?:кружок|встреч[ауи]|митап|шеринг\w*)\b", re.I)


def invite_problem(text: str, *, addressed: bool = False) -> bool:
    return bool(
        ("?" in text or re.search(r"помоги|проверь|подскажи", text, re.I))
        and not re.search(r"не (?:за|под)вис", text, re.I)
        and re.search(r"апп?рув|одобр|поруч|инвайт|приглашен", text, re.I)
        and (addressed or re.search(r"\b(?:бот(?:ик)?|шкодер)\b", text, re.I))
        and re.search(r"завис|подвис|не (?:работа|добав|вош|приш|пуска|приход)", text, re.I)
    )


class ConversationFilter(Filter):
    """Preserve the old mention surface when contextual Q&A is disabled."""

    def __init__(self) -> None:
        self.mentions = ShkoderQuestionFilter(settings.COMMUNITY_CHAT_ID)

    async def __call__(self, message: Message, bot: Bot, session: AsyncSession):
        explicit = await self.mentions(message, bot)
        if not isinstance(explicit, dict):
            text = message.text or message.caption or ""
            sender = message.from_user
            if (
                message.chat.id != settings.COMMUNITY_CHAT_ID
                or not sender
                or sender.is_bot
                or message.sender_chat
                or not text
                or text.lstrip().startswith("/")
            ):
                return False
            parent = message.reply_to_message
            to_bot = bool(
                parent
                and parent.chat.id == message.chat.id
                and parent.from_user
                and parent.from_user.is_bot
                and parent.from_user.id == bot.id
            )
            query, truncated = _normalise_query(text)
            reply_request = (
                to_bot
                and parent
                and (
                    (RETRY.search(query) and (parent.text or "").startswith("Не нашёл достаточно"))
                    or ("?" in query and (parent.text or "").startswith(INTRO_HEADERS))
                    or re.match(
                        r"^(?:шкодер[, ]+)?(?:найди|собери|поищи|напомни|подскажи)\s+", query, re.I
                    )
                )
            )
            if not reply_request and not invite_problem(query):
                return False
        if not await FeatureFlagRepo.get(session, CONTEXT_FLAG):
            return explicit
        question = (
            explicit["qa_question"]
            if isinstance(explicit, dict)
            else TriggeredQuestion(
                query=query, via_mention=False, via_reply=to_bot, was_truncated=truncated
            )
        )
        # A handle used as the destination of an instruction is not an address.
        raw = message.text or message.caption or ""
        if (
            question.via_mention
            and "?" not in raw
            and "@" not in question.query
            and re.search(
                r"(?:личк[уе] (?:с |у )?|(?:напиши|открой|проверь) (?:в )?)@\w+\s*[.!]*$", raw, re.I
            )
        ):
            return False
        return {"qa_question": question, "contextual": True}


def intro_question(text: str) -> bool:
    return bool(
        re.search(r"\bинтро\b", text, re.I)
        and re.search(r"куда|как|где|найти|покаж|гляну|пропал|апп?рув", text, re.I)
    )


def no_result(query: str) -> str:
    if MEETING.search(query):
        return (
            "Не нашёл подтверждения, что встреча состоялась. "
            "Помнишь примерный месяц или кто её вёл?"
        )
    return "Не нашёл достаточно подтверждений в памяти сообщества."


def _visible_messages(message: Message):
    thread = ChatMessage.message_thread_id.is_not_distinct_from(message.message_thread_id)
    if message.message_thread_id and not message.is_topic_message:
        # In a non-forum reply Telegram may set the thread ID to the root message ID.
        thread = thread | ChatMessage.message_thread_id.is_(None)
    return (
        select(ChatMessage, MessageVersion)
        .join(MessageVersion, MessageVersion.id == ChatMessage.current_version_id)
        .join(User, User.id == ChatMessage.user_id)
        .where(
            ChatMessage.chat_id == message.chat.id,
            thread,
            ChatMessage.date <= message.date,
            ChatMessage.message_id < message.message_id,
            ChatMessage.visibility == "member",
            ChatMessage.memory_policy == "normal",
            (
                ChatMessage.message_kind.is_(None)
                | ChatMessage.message_kind.not_in(("voice", "audio"))
            ),
            ChatMessage.is_redacted.is_(False),
            MessageVersion.chat_message_id == ChatMessage.id,
            MessageVersion.is_redacted.is_(False),
            (MessageVersion.edit_date.is_(None) | (MessageVersion.edit_date <= message.date)),
            User.is_bot.is_(False),
            forget_excludes_expression(),
        )
    )


async def previous_intro_question(session: AsyncSession, message: Message) -> bool:
    """A Bot API reply has no grandparent. Only resolve an unambiguous local FAQ intent."""
    parent = message.reply_to_message
    if (
        not parent
        or not message.from_user
        or not parent.from_user
        or not parent.text
        or not parent.text.startswith("Не нашёл достаточно")
    ):
        return False
    # Telegram omits nested replies. Resolve a stored reply edge or a non-forum
    # thread root, never the adjacent message (possibly a separate exchange).
    original_id = await session.scalar(
        select(ChatMessage.reply_to_message_id).where(
            ChatMessage.chat_id == message.chat.id,
            ChatMessage.message_id == parent.message_id,
            ChatMessage.user_id == parent.from_user.id,
            ChatMessage.memory_policy == "normal",
            ChatMessage.is_redacted.is_(False),
        )
    )
    if original_id is None and not parent.is_topic_message and not message.is_topic_message:
        original_id = parent.message_thread_id or message.message_thread_id
    if not original_id or original_id >= parent.message_id:
        return False
    rows = (
        await session.execute(
            _visible_messages(message)
            .join(QaTrace, QaTrace.source_chat_message_id == ChatMessage.id)
            .where(
                QaTrace.chat_id == message.chat.id,
                # A different member may follow up in this public thread.
                # Only the original author's trace can establish the static FAQ intent.
                QaTrace.user_tg_id == ChatMessage.user_id,
                ChatMessage.date.between(parent.date - timedelta(minutes=5), parent.date),
                ChatMessage.message_id == original_id,
                QaTrace.abstained.is_(True),
                QaTrace.query_redacted.is_(False),
            )
            .limit(2)
        )
    ).all()
    return len(rows) == 1 and intro_question(rows[0][1].normalized_text or "")


async def reply_source(session: AsyncSession, message: Message):
    parent = message.reply_to_message
    if (
        not parent
        or parent.chat.id != message.chat.id
        or not parent.from_user
        or parent.from_user.is_bot
    ):
        return None
    row = (
        await session.execute(
            _visible_messages(message).where(
                ChatMessage.message_id == parent.message_id,
                ChatMessage.user_id == parent.from_user.id,
            )
        )
    ).one_or_none()
    if not row:
        return None
    source, version = row
    text = version.normalized_text or version.caption or ""
    if not text or text.lstrip().startswith("/") or contains_secret_like_data(text):
        return None
    return source, version, " ".join(text.split())


def contextual_query(query: str, topic: str) -> str:
    # Keep both the subject at the start and the actual question at the end.
    # The gateway applies NFKC, which expands a single ellipsis into three dots.
    query = unicodedata.normalize("NFKC", query)
    topic = unicodedata.normalize("NFKC", topic)
    task = query if len(query) <= 66 else query[:19] + "..." + query[-44:]
    available = MAX_USER_QUERY_CHARS - len(task) - 3
    if len(topic) > available:
        first = available // 2
        topic = topic[:first] + "..." + topic[-(available - first - 3) :]
    return f"{task} — {topic}"


async def local_answer(
    session: AsyncSession, message: Message, question: TriggeredQuestion
) -> str | None:
    """Product help and clarification never need to disclose an application to a group."""
    query = question.query
    if invite_problem(query, addressed=question.via_mention or question.via_reply):
        if message.from_user and await FeatureFlagRepo.get(
            session, INVITE_STATUS_FLAG, scope_type="user", scope_id=str(message.from_user.id)
        ):
            return INVITE_HELP + " Если ты поручился за него, напиши мне в личку /invite_status."
        return INVITE_HELP
    if intro_question(query):
        return INTRO_HELP
    if question.via_reply and RETRY.search(query):
        if await previous_intro_question(session, message):
            return (
                "Если ты про интро, перешли мне в личку текстовое сообщение автора из группы. "
                "Я проверю, есть ли сохранённое интро. Если он ещё не писал, "
                "он уже вступил или пока только получил приглашение?"
            )
        return CLARIFY
    parent = message.reply_to_message
    if question.via_reply and parent and (parent.text or "").startswith(INTRO_HEADERS):
        if re.search(r"тестил|тестировал|пробовал|используешь", query, re.I):
            return (
                "Я не могу подтвердить, какие инструменты автор тестировал и как их оценил. "
                "Я бы спросил у автора интро, какой из них лучше удерживает контекст "
                "при переключении между проектами."
            )
    if (
        not parent
        and SUMMARY.search(query)
        and re.search(r"эту тему|про это|по этому", query, re.I)
    ):
        return CLARIFY
    return None


def search_terms(topic: str) -> str:
    """A distinctive acronym survives Russian FTS better than a full conversation."""
    acronyms = re.findall(r"\b[A-ZА-Я]{2,10}\b", topic)
    return acronyms[-1] if acronyms else topic


async def prior_sources(
    session: AsyncSession,
    message: Message,
    bundle: EvidenceBundle,
    questions: EvidenceBundle,
    *,
    limit: int,
) -> EvidenceBundle:
    """Apply the same cutoff to every candidate, including all underlying card sources."""
    ids = {
        i
        for item in bundle.items
        for i in (item.message_version_id, *item.card_source_message_version_ids)
    }
    if not ids:
        return bundle
    visible = set(
        await session.scalars(
            _visible_messages(message)
            .with_only_columns(MessageVersion.id)
            .where(MessageVersion.id.in_(ids))
        )
    )
    visible.difference_update(questions.evidence_ids)
    items = tuple(
        item
        for item in bundle.items
        if item.chat_id == message.chat.id
        and item.message_date <= message.date
        and item.message_version_id in visible
        and visible.issuperset(item.card_source_message_version_ids)
    )[:limit]
    return replace(bundle, items=items, abstained=not items)


def label_authors(bundle: EvidenceBundle) -> EvidenceBundle:
    """Give repeated accounts the same local label without exporting their Telegram IDs."""
    authors: dict[int, int] = {}
    items = []
    for item in bundle.items:
        if item.user_id is not None and item.source_type == "message":
            author = authors.setdefault(item.user_id, len(authors) + 1)
            item = replace(item, snippet=f"[Автор {author}] {item.snippet}")
        items.append(item)
    return replace(bundle, items=tuple(items))
