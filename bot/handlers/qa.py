from __future__ import annotations

import html
import logging
import re
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Literal

from aiogram import Router
from aiogram.exceptions import (
    TelegramAPIError,
    TelegramBadRequest,
    TelegramConflictError,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)
from aiogram.filters import CommandObject
from aiogram.types import Message
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.db.models import TelegramUpdate
from bot.db.repos.feature_flag import FeatureFlagRepo
from bot.db.repos.llm_synthesis_cache import SynthesisCacheRepo
from bot.db.repos.llm_usage_ledger import LedgerRepo
from bot.db.repos.qa_trace import QaTraceRepo
from bot.db.repos.semantic_quota import SemanticQuotaRepo
from bot.db.repos.user import UserRepo
from bot.handlers import qa_conversation as conversation
from bot.services.evidence import EvidenceBundle, EvidenceItem
from bot.services.governance import detect_policy
from bot.services.llm_gateway import (
    AnswerWithCitations,
    EmbeddingBudgetExceeded,
    LLMGatewayConfig,
    _safe_qa_provider_error_subtype,
    filter_surviving_evidence,
    hold_evidence_delivery_locks,
    load_gateway_config,
    resolve_provider,
    synthesize_answer,
)
from bot.services.llm_providers import (
    LLMProvider,
    ProviderStructuralError,
    ProviderTransientError,
)
from bot.services.message_persistence import persist_message_with_policy
from bot.services.qa import (
    SemanticRetrievalError,
    persist_semantic_retrieval_trace,
    run_qa,
    run_semantic_qa,
)
from bot.services.qa_guardrails import (
    MAX_AI_ANSWER_CHARS,
    SENSITIVE_QA_REFUSAL,
    SENSITIVE_QA_TRACE_MARKER,
    acquire_daily_llm_question_slot,
    build_guarded_llm_query,
    contains_secret_like_data,
    limit_answer_text,
)
from bot.services.qa_trigger import TriggeredQuestion
from bot.services.semantic_index import DEFAULT_VECTOR_CANDIDATE_LIMIT

logger = logging.getLogger(__name__)

router = Router(name="qa")

QA_FEATURE_FLAG = "memory.qa.enabled"
LLM_SYNTHESIS_FEATURE_FLAG = "memory.qa.llm_synthesis.enabled"
SEMANTIC_QA_FEATURE_FLAG = "memory.qa.semantic.enabled"
QA_EVIDENCE_LIMIT = 3
SEMANTIC_QA_EVIDENCE_LIMIT = 5
SEMANTIC_SYNTHESIS_PROVIDER = "deepseek"
SEMANTIC_SYNTHESIS_MODEL = "deepseek-flash"

# The evidence-bearing prompt shipped after the original v1.0.0 cache format.
# Keep this pin explicit so old ungrounded cache rows can never be reused.
DEFAULT_PROMPT_TEMPLATE_VERSION = "v1.1.0"
_MV_CITATION_RE = re.compile(r"\[\[mv:(\d+)\]\]")
_SEMANTIC_REPLAY_HTML_PREFIX = "semantic-html-v1:"
_CONTENT_ABSTENTION_REASONS = frozenset(
    {
        "empty_bundle",
        "all_filtered",
        "forget_invalidated",
        "sensitive_input",
        "sensitive_output",
        "insufficient_evidence",
    }
)
_DEFINITIVE_TELEGRAM_REJECTIONS = (
    TelegramBadRequest,
    TelegramConflictError,
    TelegramEntityTooLarge,
    TelegramForbiddenError,
    TelegramMigrateToChat,
    TelegramNotFound,
    TelegramRetryAfter,
    TelegramUnauthorizedError,
)


class EvidenceInvalidatedBeforeDelivery(RuntimeError):
    """Final governed evidence changed before Telegram dispatch."""


class SemanticQuestionInvalidated(RuntimeError):
    """The persisted source question was removed before provider dispatch."""


def _short_chat_id(chat_id: int) -> str:
    chat_id_str = str(chat_id)
    return chat_id_str.removeprefix("-100") if chat_id_str.startswith("-100") else chat_id_str


def _format_date(value: datetime) -> str:
    return value.astimezone().strftime("%Y-%m-%d %H:%M")


def _safe_headline(snippet: str) -> str:
    escaped = html.escape(snippet, quote=False)
    return escaped.replace("&lt;b&gt;", "<b>").replace("&lt;/b&gt;", "</b>")


def _author_name(user: object | None) -> str:
    if user is None:
        return "—"

    first_name = getattr(user, "first_name", None)
    last_name = getattr(user, "last_name", None)
    username = getattr(user, "username", None)

    if first_name:
        name = str(first_name)
        if last_name:
            name = f"{name} {last_name}"
        return html.escape(name)
    if username:
        return html.escape(f"@{username}")
    return "—"


def _format_message_item(
    item: EvidenceItem,
    short_chat_id: str,
    users_by_id: dict[int, object],
) -> str:
    """T6-07: message-hit renderer used in the mixed-bundle branch only.

    The pure-message bundle keeps its rendering INLINED in ``_format_response``
    for byte-for-byte Phase 4 preservation (see comment at the Phase 4 fast
    path below; tests/handlers/test_qa_recall_phase4_preserved.py is the
    regression guard).
    """
    author_name = _author_name(users_by_id.get(item.user_id) if item.user_id else None)
    date_text = _format_date(item.message_date)
    snippet = _safe_headline(item.snippet)
    link = f"https://t.me/c/{short_chat_id}/{item.message_id}"
    return (
        f"<blockquote>{snippet}</blockquote>\n"
        f"<i>— {author_name}, {date_text}</i> · "
        f'<a href="{html.escape(link, quote=True)}">сообщение</a> · '
        f"<code>message_version_id:{item.message_version_id}</code>"
    )


def _format_card_item(item: EvidenceItem, short_chat_id: str) -> str:
    """T6-07 card-hit rendering with back-citation trace.

    Per PHASE6_PLAN.md §1 invariant #4 every card citation MUST surface the
    source ``message_version_id`` set so the rendered output traces back to
    the underlying messages. The anchor source's Telegram message is also
    linked so admins can jump to the primary source.
    """
    date_text = _format_date(item.message_date)  # T6-06 substitutes approved_at here
    snippet = _safe_headline(item.snippet)
    anchor_link = f"https://t.me/c/{short_chat_id}/{item.message_id}"
    # R-07-07: truncate source mvid list at 5; append "+N more" for the remainder.
    all_mvids = item.card_source_message_version_ids
    _MVID_DISPLAY_LIMIT = 5
    if len(all_mvids) > _MVID_DISPLAY_LIMIT:
        shown = ", ".join(str(m) for m in all_mvids[:_MVID_DISPLAY_LIMIT])
        mvid_list = f"{shown}, +{len(all_mvids) - _MVID_DISPLAY_LIMIT} more"
    else:
        mvid_list = ", ".join(str(m) for m in all_mvids)
    return (
        f"<blockquote>{snippet}</blockquote>\n"
        f"<i>\U0001f4cb Карточка, {date_text}</i> · "
        f'<a href="{html.escape(anchor_link, quote=True)}">первоисточник</a> · '
        f"<code>card_id:{item.card_id}</code> · "
        f"<code>sources:[{mvid_list}]</code>"
    )


def _format_response(bundle: EvidenceBundle, users_by_id: dict[int, object]) -> str:
    if bundle.abstained:
        return "Не нашёл подходящих свидетельств в истории чата."

    # T6-07: detect mixed-bundle (any card hit) vs pure-message bundle. The
    # pure-message path stays INLINED below for byte-for-byte Phase 4 preservation
    # (tests/handlers/test_qa_recall_phase4_preserved.py is the regression guard).
    has_card = any(item.source_type == "card" for item in bundle.items)
    if not has_card:
        # Phase 4 path — preserved byte-for-byte from the original implementation.
        parts = ["<b>Найденные свидетельства:</b>"]
        short_chat_id = _short_chat_id(bundle.chat_id)
        for item in bundle.items:
            author_name = _author_name(users_by_id.get(item.user_id) if item.user_id else None)
            date_text = _format_date(item.message_date)
            snippet = _safe_headline(item.snippet)
            link = f"https://t.me/c/{short_chat_id}/{item.message_id}"
            parts.append(
                f"<blockquote>{snippet}</blockquote>\n"
                f"<i>— {author_name}, {date_text}</i> · "
                f'<a href="{html.escape(link, quote=True)}">сообщение</a> · '
                f"<code>message_version_id:{item.message_version_id}</code>"
            )
        return "\n\n".join(parts)

    # T6-07 mixed/card path — uses the helper renderers above.
    parts = ["<b>Найденные свидетельства:</b>"]
    short_chat_id = _short_chat_id(bundle.chat_id)
    for item in bundle.items:
        if item.source_type == "card":
            parts.append(_format_card_item(item, short_chat_id))
        else:
            parts.append(_format_message_item(item, short_chat_id, users_by_id))
    return "\n\n".join(parts)


def _load_gateway_config() -> LLMGatewayConfig:
    """Load the shared gateway config with the QA prompt-version pin."""

    return load_gateway_config(
        prompt_template_version=DEFAULT_PROMPT_TEMPLATE_VERSION,
    )


def _resolve_provider(provider_name: str) -> LLMProvider:
    """Instantiate a configured provider through the shared resolver."""

    return resolve_provider(provider_name)


def _format_synthesized_response(
    answer: AnswerWithCitations,
    bundle: EvidenceBundle,
    users_by_id: dict[int, object],
) -> str:
    """HTML reply for a synthesized answer with citation footer.

    Layout::

        <synthesized answer — HTML-escaped>

        <b>Источники:</b>
        [1] {date} — {author}: {snippet}
        [2] ...

    The footer enumerates ``bundle.items`` in bundle order so citation
    markers ``[N]`` in the synthesized text deterministically resolve to
    the same evidence row. ``answer.citation_ids`` is NOT used to drive
    the footer because the v1.0.0 prompt template does not yet emit
    structured citation markers — F5 (gateway) keeps citation_ids tied to
    surviving evidence so the cascade can invalidate them, but the
    user-facing layout reuses the Phase 4 evidence list verbatim.
    """
    # T6-07: detect mixed-bundle. Pure-message bundles keep the Phase 5 footer
    # byte-for-byte (tests/handlers/test_qa_llm_synthesis.py is the guard).
    has_card = any(item.source_type == "card" for item in bundle.items)
    answer_text = html.escape(answer.answer_text, quote=False)
    parts = [answer_text, "", "<b>Источники:</b>"]
    if not has_card:
        # Phase 5 path — preserved byte-for-byte.
        for idx, item in enumerate(bundle.items, start=1):
            author_name = _author_name(users_by_id.get(item.user_id) if item.user_id else None)
            date_text = _format_date(item.message_date)
            snippet = _safe_headline(item.snippet)
            parts.append(f"[{idx}] {date_text} — {author_name}: {snippet}")
        return "\n".join(parts)

    # T6-07 mixed/card path.
    for idx, item in enumerate(bundle.items, start=1):
        if item.source_type == "card":
            parts.append(_format_synth_card_footer(idx, item))
        else:
            author_name = _author_name(users_by_id.get(item.user_id) if item.user_id else None)
            date_text = _format_date(item.message_date)
            snippet = _safe_headline(item.snippet)
            parts.append(f"[{idx}] {date_text} — {author_name}: {snippet}")
    return "\n".join(parts)


def _escaped_text_with_budget(value: str, max_chars: int) -> str:
    """Return normalized, escaped text without splitting an HTML entity."""

    if max_chars <= 0:
        return ""
    normalized = limit_answer_text(value)
    escaped = html.escape(normalized, quote=False)
    if len(escaped) <= max_chars:
        return escaped

    candidate = normalized[: max(0, max_chars - 1)].rstrip()
    while candidate:
        escaped = html.escape(f"{candidate}…", quote=False)
        if len(escaped) <= max_chars:
            return escaped
        candidate = candidate[:-1].rstrip()
    return "…" if max_chars >= 1 else ""


def _compact_author_value(user: object | None) -> str:
    if user is None:
        return "—"
    first_name = getattr(user, "first_name", None)
    last_name = getattr(user, "last_name", None)
    username = getattr(user, "username", None)
    if first_name:
        raw = str(first_name)
        if last_name:
            raw = f"{raw} {last_name}"
        return raw
    elif username:
        return f"@{username}"
    return "—"


def _compact_author(user: object | None) -> str:
    return _escaped_text_with_budget(_compact_author_value(user), 40)


def _format_bounded_mention_response(
    answer_text: str,
    bundle: EvidenceBundle,
    users_by_id: dict[int, object],
    *,
    sources_heading: str = "Источники:",
) -> str:
    """Render the entire mention answer, including sources, within 1200 chars."""

    if contains_secret_like_data(answer_text) or any(
        contains_secret_like_data(item.snippet)
        or contains_secret_like_data(
            _compact_author_value(
                users_by_id.get(item.user_id) if item.user_id is not None else None
            )
        )
        for item in bundle.items[:SEMANTIC_QA_EVIDENCE_LIMIT]
    ):
        return SENSITIVE_QA_REFUSAL

    source_lines: list[str] = []
    short_chat_id = _short_chat_id(bundle.chat_id)
    for idx, item in enumerate(bundle.items[:SEMANTIC_QA_EVIDENCE_LIMIT], start=1):
        date_text = item.message_date.astimezone().strftime("%Y-%m-%d")
        author = _compact_author(
            users_by_id.get(item.user_id) if item.user_id is not None else None
        )
        snippet = _escaped_text_with_budget(
            item.snippet.replace("<b>", "").replace("</b>", ""),
            120,
        )
        link = f"https://t.me/c/{short_chat_id}/{item.message_id}"
        source_lines.append(
            f'[{idx}] <a href="{html.escape(link, quote=True)}">источник</a> · '
            f"{date_text} — {author}: {snippet}"
        )

    # ponytail: a fixed three-source footer avoids an HTML-aware truncator;
    # add one only if Telegram formatting grows beyond this known-safe shape.
    footer = f"<b>{html.escape(sources_heading)}</b>\n" + "\n".join(source_lines)
    separator = "\n\n" if answer_text else ""
    answer_budget = MAX_AI_ANSWER_CHARS - len(separator) - len(footer)
    if answer_budget < 1:
        # Keep citations useful even with five worst-case sources.  Snippets
        # and authors are optional, clickable provenance is not.
        source_lines = [
            f'[{idx}] <a href="https://t.me/c/{short_chat_id}/{item.message_id}">источник</a>'
            for idx, item in enumerate(
                bundle.items[:SEMANTIC_QA_EVIDENCE_LIMIT],
                start=1,
            )
        ]
        footer = f"<b>{html.escape(sources_heading)}</b>\n" + "\n".join(source_lines)
        answer_budget = MAX_AI_ANSWER_CHARS - len(separator) - len(footer)

    if answer_budget < 0:
        raise ValueError("mention source footer exceeds configured limit")
    bounded_answer = _escaped_text_with_budget(answer_text, answer_budget)
    rendered = f"{bounded_answer}{separator}{footer}"
    if len(rendered) > MAX_AI_ANSWER_CHARS:
        raise ValueError("bounded mention response exceeds configured limit")
    return rendered


def _normalize_provider_citations(answer_text: str, bundle: EvidenceBundle) -> str:
    """Map validated provider mvid markers to deterministic visible source numbers."""

    positions = {item.message_version_id: index for index, item in enumerate(bundle.items, start=1)}

    def replace(match: re.Match[str]) -> str:
        message_version_id = int(match.group(1))
        position = positions.get(message_version_id)
        if position is None:
            raise ValueError("provider citation is absent from the rendered evidence bundle")
        return f"[{position}]"

    return _MV_CITATION_RE.sub(replace, answer_text)


async def _reply_to_mention(message: Message, text: str, **kwargs: Any) -> None:
    """Apply the final secret/size fence shared by every mention reply."""

    reply_text = text
    if contains_secret_like_data(text) or contains_secret_like_data(html.unescape(text)):
        reply_text = SENSITIVE_QA_REFUSAL
    if len(reply_text) > MAX_AI_ANSWER_CHARS:
        raise ValueError("mention reply exceeds configured limit")
    await message.reply(reply_text, **kwargs)


def _format_synth_card_footer(idx: int, item: EvidenceItem) -> str:
    """T6-07 Phase 5 synthesis-mode card footer entry."""
    date_text = _format_date(item.message_date)  # T6-06 substitutes approved_at
    snippet = _safe_headline(item.snippet)
    source_count = len(item.card_source_message_version_ids)
    return (
        f"[{idx}] {date_text} — \U0001f4cb Card "
        f"<code>{item.card_id}</code> "
        f"(sources: {source_count}): {snippet}"
    )


async def _write_trace(
    session: AsyncSession,
    *,
    user_tg_id: int,
    chat_id: int,
    query: str,
    evidence_ids: list[int],
    abstained: bool,
    redact_query: bool,
    source_chat_message_id: int | None = None,
) -> None:
    await QaTraceRepo.create(
        session,
        user_tg_id=user_tg_id,
        chat_id=chat_id,
        query=query,
        evidence_ids=evidence_ids,
        abstained=abstained,
        redact_query=redact_query,
        source_chat_message_id=source_chat_message_id,
    )


async def _write_sensitive_trace(
    session: AsyncSession,
    *,
    user_tg_id: int,
    chat_id: int,
    source_chat_message_id: int,
) -> None:
    await _write_trace(
        session,
        user_tg_id=user_tg_id,
        chat_id=chat_id,
        query=SENSITIVE_QA_TRACE_MARKER,
        evidence_ids=[],
        abstained=True,
        redact_query=True,
        source_chat_message_id=source_chat_message_id,
    )


async def _bundle_users(
    session: AsyncSession,
    bundle: EvidenceBundle,
) -> tuple[dict[int, object], bool]:
    users_by_id: dict[int, object] = {}
    for item in bundle.items:
        if item.user_id is None or item.user_id in users_by_id:
            continue
        author = await UserRepo.get(session, item.user_id)
        if author is None:
            continue
        if contains_secret_like_data(_compact_author_value(author)):
            return {}, True
        users_by_id[item.user_id] = author
    return users_by_id, False


async def _ordinary_search_result(
    session: AsyncSession,
    *,
    query: str,
    chat_id: int,
    query_redacted: bool,
    exclude_chat_message_id: int,
    contextual: bool = False,
):
    return await run_qa(
        session,
        query=query,
        chat_id=chat_id,
        redact_query_in_audit=query_redacted,
        limit=DEFAULT_VECTOR_CANDIDATE_LIMIT if contextual else SEMANTIC_QA_EVIDENCE_LIMIT,
        exclude_chat_message_id=exclude_chat_message_id,
        human_only=True,
    )


async def _reply_with_ordinary_search(
    message: Message,
    *,
    bundle: EvidenceBundle,
    users_by_id: dict[int, object],
    notice: str,
) -> None:
    if bundle.abstained:
        reply_text = f"{notice}\n\nОбычный поиск тоже не нашёл подходящих свидетельств."
    else:
        reply_text = _format_bounded_mention_response(
            notice,
            bundle,
            users_by_id,
            sources_heading="Обычный поиск — найденные свидетельства:",
        )
    await _reply_to_mention(
        message,
        reply_text,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )


async def _reply_with_governed_ordinary_search(
    message: Message,
    session: AsyncSession,
    *,
    bundle: EvidenceBundle,
    notice: str,
    required_governed_bundle: EvidenceBundle | None = None,
) -> None:
    """Revalidate ordinary evidence under the same locks as privacy writers."""

    await session.commit()
    lock_bundle = _merge_governance_bundles(bundle, required_governed_bundle)
    async with hold_evidence_delivery_locks(session, lock_bundle):
        if required_governed_bundle is not None and not await _question_is_governed(
            session,
            required_governed_bundle,
        ):
            await _reply_to_mention(
                message,
                "Этот вопрос уже удалён из памяти; ответ не показывается.",
            )
            return
        if bundle.abstained or not bundle.evidence_ids:
            await _reply_with_ordinary_search(
                message,
                bundle=bundle,
                users_by_id={},
                notice=notice,
            )
            return
        locked_bundle = await filter_surviving_evidence(
            session,
            bundle,
            max_evidence_items=SEMANTIC_QA_EVIDENCE_LIMIT,
        )
        if tuple(locked_bundle.evidence_ids) != tuple(bundle.evidence_ids):
            await _reply_to_mention(
                message,
                f"{notice}\n\nИсточники изменились; обычный поиск больше не показывает эти свидетельства.",
            )
            return
        users_by_id, sensitive_author = await _bundle_users(session, locked_bundle)
        if sensitive_author:
            await _reply_to_mention(message, SENSITIVE_QA_REFUSAL)
            return
        await _reply_with_ordinary_search(
            message,
            bundle=locked_bundle,
            users_by_id=users_by_id,
            notice=notice,
        )


async def _reply_semantic_replay(
    message: Message,
    session: AsyncSession,
    *,
    source_chat_message_id: int,
    status: str | None,
    outcome: str | None,
) -> None:
    # Never replay stored generated content: it may have become stale between
    # the idempotent attempt and a completed forget cascade.
    del session, source_chat_message_id, outcome
    if status == "reserved":
        await _reply_to_mention(message, "Этот semantic AI-запрос уже обрабатывается.")
        return
    await _reply_to_mention(
        message,
        "Этот semantic AI-запрос уже был обработан; провайдеры повторно не вызывались.",
    )


async def _deliver_and_consume_semantic_attempt(
    message: Message,
    session: AsyncSession,
    *,
    attempt_id: int,
    outcome: Literal["answered", "abstained"],
    qa_trace_id: int,
    embedding_llm_call_id: int,
    synthesis_llm_call_id: int | None,
    reply_text: str,
    clear_summary_on_failure: bool = False,
    parse_mode: str | None = None,
    disable_web_page_preview: bool | None = None,
    delivery_bundle: EvidenceBundle | None = None,
    expected_evidence_ids: tuple[int, ...] = (),
    required_governed_bundle: EvidenceBundle | None = None,
) -> None:
    """Persist delivery intent, then consume or definitively release the quota."""

    delivery_intent_durable = False

    async def release_pre_delivery_database_failure(exc: SQLAlchemyError) -> None:
        """Release only while Telegram delivery is provably impossible."""

        await session.rollback()
        logger.error(
            "semantic_qa_pre_delivery_database_failed",
            extra={"attempt_id": attempt_id, "error_class": type(exc).__name__},
        )
        if clear_summary_on_failure:
            await QaTraceRepo.clear_undelivered_llm_summary(
                session,
                qa_trace_id=qa_trace_id,
            )
        await SemanticQuotaRepo.finalize(
            session,
            attempt_id=attempt_id,
            outcome="technical_failure",
            qa_trace_id=qa_trace_id,
            embedding_llm_call_id=embedding_llm_call_id,
            synthesis_llm_call_id=synthesis_llm_call_id,
        )
        await session.commit()
        await _reply_to_mention(
            message,
            "Semantic AI-ответ технически недоступен; лимит не списан.",
        )

    async def deliver() -> None:
        nonlocal delivery_intent_durable
        await SemanticQuotaRepo.mark_delivery_started(
            session,
            attempt_id=attempt_id,
            outcome=outcome,  # handler passes answered/abstained only
            qa_trace_id=qa_trace_id,
            embedding_llm_call_id=embedding_llm_call_id,
            synthesis_llm_call_id=synthesis_llm_call_id,
        )
        # Durable intent prevents a post-send DB failure from later releasing
        # a response that Telegram may already have delivered.
        await session.commit()
        delivery_intent_durable = True
        try:
            await _reply_to_mention(
                message,
                reply_text,
                parse_mode=parse_mode,
                disable_web_page_preview=disable_web_page_preview,
            )
        except _DEFINITIVE_TELEGRAM_REJECTIONS:
            await session.rollback()
            if clear_summary_on_failure:
                await QaTraceRepo.clear_undelivered_llm_summary(
                    session,
                    qa_trace_id=qa_trace_id,
                )
            await SemanticQuotaRepo.finalize(
                session,
                attempt_id=attempt_id,
                outcome="technical_failure",
                qa_trace_id=qa_trace_id,
                embedding_llm_call_id=embedding_llm_call_id,
                synthesis_llm_call_id=synthesis_llm_call_id,
            )
            await session.commit()
            raise
        except TelegramAPIError as exc:
            # Network/5xx failures are ambiguous: Telegram may have accepted
            # the message before the client lost the response. Conservatively
            # consume the already-durable delivery intent so retries cannot
            # produce more than two semantic answers in a Moscow day.
            await session.rollback()
            logger.error(
                "semantic_qa_telegram_delivery_ambiguous",
                extra={"attempt_id": attempt_id, "error_class": type(exc).__name__},
            )
            await SemanticQuotaRepo.finalize(
                session,
                attempt_id=attempt_id,
                outcome=outcome,
                qa_trace_id=qa_trace_id,
                embedding_llm_call_id=embedding_llm_call_id,
                synthesis_llm_call_id=synthesis_llm_call_id,
            )
            await session.commit()
            raise
        await SemanticQuotaRepo.finalize(
            session,
            attempt_id=attempt_id,
            outcome=outcome,
            qa_trace_id=qa_trace_id,
            embedding_llm_call_id=embedding_llm_call_id,
            synthesis_llm_call_id=synthesis_llm_call_id,
        )
        await session.commit()

    try:
        # Provider/cache/trace audit must survive a Telegram failure. Committing
        # before the dedicated delivery lock also avoids a lock-order deadlock
        # with a forget cascade that deletes an uncommitted cache row.
        await session.commit()
        if delivery_bundle is None and required_governed_bundle is None:
            await deliver()
            return
        if delivery_bundle is None:
            assert required_governed_bundle is not None
            async with hold_evidence_delivery_locks(session, required_governed_bundle):
                if not await _question_is_governed(session, required_governed_bundle):
                    if clear_summary_on_failure:
                        await QaTraceRepo.clear_undelivered_llm_summary(
                            session,
                            qa_trace_id=qa_trace_id,
                        )
                    await SemanticQuotaRepo.finalize(
                        session,
                        attempt_id=attempt_id,
                        outcome="technical_failure",
                        qa_trace_id=qa_trace_id,
                        embedding_llm_call_id=embedding_llm_call_id,
                        synthesis_llm_call_id=synthesis_llm_call_id,
                    )
                    await session.commit()
                    await _reply_to_mention(
                        message,
                        "Этот вопрос уже удалён из памяти; semantic-лимит не списан.",
                    )
                    return
                await deliver()
                return

        lock_bundle = _merge_governance_bundles(
            delivery_bundle,
            required_governed_bundle,
        )
        async with hold_evidence_delivery_locks(session, lock_bundle):
            required_is_governed = required_governed_bundle is None or await _question_is_governed(
                session,
                required_governed_bundle,
            )
            locked_bundle = await filter_surviving_evidence(
                session,
                delivery_bundle,
                max_evidence_items=SEMANTIC_QA_EVIDENCE_LIMIT,
            )
            if (
                not required_is_governed
                or tuple(locked_bundle.evidence_ids) != expected_evidence_ids
            ):
                for item in delivery_bundle.items:
                    for message_version_id in (
                        item.message_version_id,
                        *item.card_source_message_version_ids,
                    ):
                        await SynthesisCacheRepo.invalidate_by_citation(
                            session,
                            message_version_id=message_version_id,
                        )
                if clear_summary_on_failure:
                    await QaTraceRepo.clear_undelivered_llm_summary(
                        session,
                        qa_trace_id=qa_trace_id,
                    )
                await session.commit()
                raise EvidenceInvalidatedBeforeDelivery
            await deliver()
    except LookupError as exc:
        if delivery_intent_durable:
            await session.rollback()
            logger.error(
                "semantic_qa_post_delivery_lease_already_reconciled",
                extra={"attempt_id": attempt_id, "error_class": type(exc).__name__},
            )
            return
        if clear_summary_on_failure:
            await session.rollback()
            await QaTraceRepo.clear_undelivered_llm_summary(
                session,
                qa_trace_id=qa_trace_id,
            )
            await session.commit()
        await _reply_semantic_lease_lost(
            message,
            session,
            attempt_id=attempt_id,
            phase="delivery",
            error=exc,
        )
    except SQLAlchemyError as exc:
        if delivery_intent_durable:
            raise
        await release_pre_delivery_database_failure(exc)


async def _reply_after_technical_release(
    message: Message,
    session: AsyncSession,
    *,
    query: str,
    chat_id: int,
    query_redacted: bool,
    exclude_chat_message_id: int,
    notice: str,
    required_governed_bundle: EvidenceBundle,
    contextual: bool = False,
) -> None:
    """Best-effort ordinary search after quota was already released durably."""

    try:
        ordinary = await _ordinary_search_result(
            session,
            contextual=contextual,
            query=query,
            chat_id=chat_id,
            query_redacted=query_redacted,
            exclude_chat_message_id=exclude_chat_message_id,
        )
        if contextual:
            ordinary = replace(
                ordinary,
                bundle=await conversation.prior_sources(
                    session,
                    message,
                    ordinary.bundle,
                    required_governed_bundle,
                    limit=SEMANTIC_QA_EVIDENCE_LIMIT,
                ),
            )
    except SQLAlchemyError as exc:
        await session.rollback()
        logger.error(
            "semantic_qa_ordinary_fallback_failed",
            extra={"chat_id": chat_id, "error_class": type(exc).__name__},
        )
        await _reply_to_mention(message, f"{notice} Лимит не списан.")
        return
    await _reply_with_governed_ordinary_search(
        message,
        session,
        bundle=ordinary.bundle,
        notice=notice,
        required_governed_bundle=required_governed_bundle,
    )


def _semantic_question_bundle(
    message: Message,
    *,
    current_message_version_id: int | None,
    persisted_chat_message_id: int,
    query: str,
) -> EvidenceBundle:
    """Build the governed provenance bundle for the persisted source question."""

    if current_message_version_id is None:
        raise LookupError("semantic question is missing its current message version")
    return EvidenceBundle(
        query=query,
        chat_id=message.chat.id,
        items=(
            EvidenceItem(
                message_version_id=current_message_version_id,
                chat_message_id=persisted_chat_message_id,
                chat_id=message.chat.id,
                message_id=message.message_id,
                user_id=None,
                snippet="",
                ts_rank=1.0,
                captured_at=message.date,
                message_date=message.date,
            ),
        ),
        abstained=False,
        created_at=datetime.now(timezone.utc),
    )


def _merge_governance_bundles(
    first: EvidenceBundle,
    second: EvidenceBundle | None,
) -> EvidenceBundle:
    """Combine complete lock provenance without changing either delivery bundle."""

    if second is None:
        return first
    if first.chat_id != second.chat_id:
        raise ValueError("governance lock bundles must belong to the same chat")
    return EvidenceBundle(
        query=first.query,
        chat_id=first.chat_id,
        items=(*first.items, *second.items),
        abstained=False,
        created_at=min(first.created_at, second.created_at),
    )


async def _question_is_governed(
    session: AsyncSession,
    question_bundle: EvidenceBundle,
) -> bool:
    surviving = await filter_surviving_evidence(
        session,
        question_bundle,
        max_evidence_items=len(question_bundle.items),
    )
    return tuple(surviving.evidence_ids) == tuple(question_bundle.evidence_ids)


async def _release_invalidated_semantic_question(
    message: Message,
    session: AsyncSession,
    *,
    attempt_id: int,
    qa_trace_id: int | None,
    embedding_llm_call_id: int | None,
) -> None:
    logger.info(
        "semantic_qa_question_invalidated",
        extra={"attempt_id": attempt_id, "qa_trace_id": qa_trace_id},
    )
    try:
        await SemanticQuotaRepo.finalize(
            session,
            attempt_id=attempt_id,
            outcome="technical_failure",
            qa_trace_id=qa_trace_id,
            embedding_llm_call_id=embedding_llm_call_id,
        )
        await session.commit()
    except LookupError:
        # A concurrent admission may already have reconciled an expired lease.
        # The question is still suppressed; never resurrect or deliver it.
        await session.rollback()
        logger.info(
            "semantic_qa_invalidated_lease_already_reconciled",
            extra={"attempt_id": attempt_id, "qa_trace_id": qa_trace_id},
        )
    await _reply_to_mention(
        message,
        "Этот вопрос уже удалён из памяти; semantic-лимит не списан.",
    )


async def _reply_semantic_lease_lost(
    message: Message,
    session: AsyncSession,
    *,
    attempt_id: int,
    phase: str,
    error: LookupError,
) -> None:
    await session.rollback()
    logger.error(
        "semantic_qa_reservation_lease_lost",
        extra={
            "attempt_id": attempt_id,
            "phase": phase,
            "error_class": type(error).__name__,
        },
    )
    await _reply_to_mention(
        message,
        "Semantic AI-запрос истёк до выдачи ответа; лимит не списан.",
    )


async def _semantic_mention_question(
    *,
    message: Message,
    session: AsyncSession,
    sender_id: int,
    persisted_chat_message_id: int,
    question_bundle: EvidenceBundle,
    query: str,
    query_redacted: bool,
    contextual: bool = False,
) -> None:
    """Execute the complete admitted semantic Q&A state machine."""

    quota = await SemanticQuotaRepo.reserve(
        session,
        idempotency_key=f"chat-message:{persisted_chat_message_id}",
        user_tg_id=sender_id,
        chat_id=message.chat.id,
        source_chat_message_id=persisted_chat_message_id,
    )
    # Reservation must be visible before any paid provider call and releases
    # the transaction advisory lock for concurrent requests from this member.
    await session.commit()

    if getattr(quota, "replayed", False):
        await _reply_semantic_replay(
            message,
            session,
            source_chat_message_id=persisted_chat_message_id,
            status=getattr(quota, "status", None),
            outcome=getattr(quota, "outcome", None),
        )
        return

    if not quota.allowed:
        async with hold_evidence_delivery_locks(session, question_bundle):
            if not await _question_is_governed(session, question_bundle):
                await _reply_to_mention(
                    message,
                    "Этот вопрос уже удалён из памяти; обычный поиск не выполнялся.",
                )
                return
            ordinary = await _ordinary_search_result(
                session,
                contextual=contextual,
                query=query,
                chat_id=message.chat.id,
                query_redacted=query_redacted,
                exclude_chat_message_id=persisted_chat_message_id,
            )
            if contextual:
                ordinary = replace(
                    ordinary,
                    bundle=await conversation.prior_sources(
                        session,
                        message,
                        ordinary.bundle,
                        question_bundle,
                        limit=SEMANTIC_QA_EVIDENCE_LIMIT,
                    ),
                )
            users_by_id, sensitive_author = await _bundle_users(session, ordinary.bundle)
            if sensitive_author:
                await _reply_to_mention(message, SENSITIVE_QA_REFUSAL)
                return
            await _write_trace(
                session,
                user_tg_id=sender_id,
                chat_id=message.chat.id,
                query=query,
                evidence_ids=ordinary.bundle.evidence_ids,
                abstained=ordinary.bundle.abstained,
                redact_query=query_redacted,
                source_chat_message_id=persisted_chat_message_id,
            )
            await session.commit()
        await _reply_with_governed_ordinary_search(
            message,
            session,
            bundle=ordinary.bundle,
            notice=(
                f"Лимит — {quota.limit} semantic AI-вопроса в день. "
                "Embedding и AI-синтез не вызывались."
            ),
            required_governed_bundle=question_bundle,
        )
        return

    durable_trace_id: int | None = None
    try:
        # The quota commit above releases persistence's caller-transaction
        # chat-message lock. This dedicated fence now covers every query-bearing
        # row created before and during embedding; all writes are committed
        # before the fence is released so a waiting cascade can erase them.
        async with hold_evidence_delivery_locks(session, question_bundle):
            if not await _question_is_governed(session, question_bundle):
                raise SemanticQuestionInvalidated
            try:
                trace = await QaTraceRepo.create(
                    session,
                    user_tg_id=sender_id,
                    chat_id=message.chat.id,
                    query=query,
                    evidence_ids=[],
                    abstained=False,
                    redact_query=query_redacted,
                    source_chat_message_id=persisted_chat_message_id,
                )
                await SemanticQuotaRepo.attach_trace(
                    session,
                    attempt_id=quota.attempt_id,
                    qa_trace_id=trace.id,
                )
                await session.commit()
                durable_trace_id = trace.id
            except LookupError as exc:
                await _reply_semantic_lease_lost(
                    message,
                    session,
                    attempt_id=quota.attempt_id,
                    phase="trace_setup",
                    error=exc,
                )
                return
            except SQLAlchemyError as exc:
                await session.rollback()
                logger.error(
                    "semantic_qa_trace_setup_failed",
                    extra={
                        "attempt_id": quota.attempt_id,
                        "chat_id": message.chat.id,
                        "error_class": type(exc).__name__,
                    },
                )
                await SemanticQuotaRepo.finalize(
                    session,
                    attempt_id=quota.attempt_id,
                    outcome="technical_failure",
                )
                await session.commit()
                await _reply_to_mention(
                    message,
                    "Semantic AI-поиск технически недоступен; лимит не списан.",
                )
                return
            semantic = await run_semantic_qa(
                session,
                query=query,
                chat_id=message.chat.id,
                redact_query_in_audit=query_redacted,
                attempt_id=quota.attempt_id,
                qa_trace_id=trace.id,
                retrieval_limit=DEFAULT_VECTOR_CANDIDATE_LIMIT
                if contextual
                else SEMANTIC_QA_EVIDENCE_LIMIT,
                exclude_chat_message_id=persisted_chat_message_id,
            )
            if contextual:
                semantic = replace(
                    semantic,
                    bundle=await conversation.prior_sources(
                        session,
                        message,
                        semantic.bundle,
                        question_bundle,
                        limit=SEMANTIC_QA_EVIDENCE_LIMIT,
                    ),
                )
            # Close the read transaction before acquiring the complete
            # question+evidence fence. Retrieval-derived rows are deliberately
            # persisted only in that next, non-nested phase.
            await session.commit()
    except SemanticQuestionInvalidated:
        await _release_invalidated_semantic_question(
            message,
            session,
            attempt_id=quota.attempt_id,
            qa_trace_id=None,
            embedding_llm_call_id=None,
        )
        return
    except LookupError as exc:
        await _reply_semantic_lease_lost(
            message,
            session,
            attempt_id=quota.attempt_id,
            phase="embedding",
            error=exc,
        )
        return
    except (
        EmbeddingBudgetExceeded,
        ProviderStructuralError,
        ProviderTransientError,
        SemanticRetrievalError,
        ValueError,
    ) as exc:
        logger.error(
            "semantic_qa_embedding_failed",
            extra={
                "attempt_id": quota.attempt_id,
                "chat_id": message.chat.id,
                "error_class": type(exc).__name__,
                "error_subtype": _safe_qa_provider_error_subtype(exc),
            },
        )
        embedding_call_id = getattr(
            exc,
            "llm_usage_ledger_id",
            getattr(exc, "embedding_llm_call_id", None),
        )
        await SemanticQuotaRepo.finalize(
            session,
            attempt_id=quota.attempt_id,
            outcome="technical_failure",
            qa_trace_id=trace.id,
            embedding_llm_call_id=embedding_call_id,
        )
        # Release first: ordinary fallback failure must not consume quota.
        await session.commit()
        await _reply_after_technical_release(
            message,
            session,
            contextual=contextual,
            query=query,
            chat_id=message.chat.id,
            query_redacted=query_redacted,
            exclude_chat_message_id=persisted_chat_message_id,
            notice="Semantic AI-поиск технически недоступен. Показываю обычный поиск без AI.",
            required_governed_bundle=question_bundle,
        )
        return
    except SQLAlchemyError as exc:
        await session.rollback()
        logger.error(
            "semantic_qa_database_failed",
            extra={
                "attempt_id": quota.attempt_id,
                "chat_id": message.chat.id,
                "error_class": type(exc).__name__,
            },
        )
        await SemanticQuotaRepo.finalize(
            session,
            attempt_id=quota.attempt_id,
            outcome="technical_failure",
            qa_trace_id=durable_trace_id,
        )
        await session.commit()
        await _reply_after_technical_release(
            message,
            session,
            contextual=contextual,
            query=query,
            chat_id=message.chat.id,
            query_redacted=query_redacted,
            exclude_chat_message_id=persisted_chat_message_id,
            notice="Semantic AI-поиск технически недоступен.",
            required_governed_bundle=question_bundle,
        )
        return

    retrieval_lock_bundle = _merge_governance_bundles(
        question_bundle,
        semantic.bundle,
    )
    retrieval_invalidated = False
    try:
        async with hold_evidence_delivery_locks(session, retrieval_lock_bundle):
            await SemanticQuotaRepo.touch(session, attempt_id=quota.attempt_id)
            if not await _question_is_governed(session, question_bundle):
                raise SemanticQuestionInvalidated
            governed_retrieval = await filter_surviving_evidence(
                session,
                semantic.bundle,
                max_evidence_items=SEMANTIC_QA_EVIDENCE_LIMIT,
            )
            retrieval_invalidated = tuple(governed_retrieval.evidence_ids) != tuple(
                semantic.bundle.evidence_ids
            )
            if retrieval_invalidated:
                await QaTraceRepo.update_retrieval_fields(
                    session,
                    qa_trace_id=trace.id,
                    evidence_ids=[],
                    abstained=True,
                )
            else:
                await persist_semantic_retrieval_trace(
                    session,
                    result=semantic,
                    query=query,
                    attempt_id=quota.attempt_id,
                    qa_trace_id=trace.id,
                )
            # No retrieval-derived row may appear after a waiting source
            # cascade has completed; commit every such row before union unlock.
            await session.commit()
    except SemanticQuestionInvalidated:
        await _release_invalidated_semantic_question(
            message,
            session,
            attempt_id=quota.attempt_id,
            qa_trace_id=trace.id,
            embedding_llm_call_id=semantic.embedding_llm_call_id,
        )
        return
    except LookupError as exc:
        await _reply_semantic_lease_lost(
            message,
            session,
            attempt_id=quota.attempt_id,
            phase="retrieval_trace",
            error=exc,
        )
        return
    except SQLAlchemyError as exc:
        await session.rollback()
        logger.error(
            "semantic_qa_retrieval_trace_failed",
            extra={
                "attempt_id": quota.attempt_id,
                "chat_id": message.chat.id,
                "error_class": type(exc).__name__,
            },
        )
        await SemanticQuotaRepo.finalize(
            session,
            attempt_id=quota.attempt_id,
            outcome="technical_failure",
            qa_trace_id=trace.id,
            embedding_llm_call_id=semantic.embedding_llm_call_id,
        )
        await session.commit()
        await _reply_after_technical_release(
            message,
            session,
            contextual=contextual,
            query=query,
            chat_id=message.chat.id,
            query_redacted=query_redacted,
            exclude_chat_message_id=persisted_chat_message_id,
            notice="Semantic trace технически недоступен.",
            required_governed_bundle=question_bundle,
        )
        return

    if retrieval_invalidated or semantic.bundle.abstained or not semantic.bundle.evidence_ids:
        await _deliver_and_consume_semantic_attempt(
            message,
            session,
            attempt_id=quota.attempt_id,
            outcome="abstained",
            qa_trace_id=trace.id,
            embedding_llm_call_id=semantic.embedding_llm_call_id,
            synthesis_llm_call_id=None,
            reply_text=conversation.no_result(query if contextual else ""),
            required_governed_bundle=question_bundle,
        )
        return

    if any(contains_secret_like_data(item.snippet) for item in semantic.bundle.items):
        await QaTraceRepo.update_retrieval_fields(
            session,
            qa_trace_id=trace.id,
            evidence_ids=[],
            abstained=True,
        )
        await _deliver_and_consume_semantic_attempt(
            message,
            session,
            attempt_id=quota.attempt_id,
            outcome="abstained",
            qa_trace_id=trace.id,
            embedding_llm_call_id=semantic.embedding_llm_call_id,
            synthesis_llm_call_id=None,
            reply_text=SENSITIVE_QA_REFUSAL,
            required_governed_bundle=question_bundle,
        )
        return

    try:
        cfg = _load_gateway_config()
        if cfg.provider != SEMANTIC_SYNTHESIS_PROVIDER or cfg.model != SEMANTIC_SYNTHESIS_MODEL:
            raise ValueError("semantic Q&A synthesis requires DeepSeek Flash configuration")
        provider = _resolve_provider(cfg.provider)
        # Keep every evidence writer blocked from the final governance check
        # through provider dispatch and cache/ledger materialization.  The
        # dedicated lock connection survives the placeholder commit inside the
        # gateway, so a concurrent deletion cannot expose removed text
        # to the provider.
        provider_lock_bundle = _merge_governance_bundles(
            question_bundle,
            semantic.bundle,
        )
        async with hold_evidence_delivery_locks(session, provider_lock_bundle):
            await SemanticQuotaRepo.touch(session, attempt_id=quota.attempt_id)
            await session.commit()
            if not await _question_is_governed(session, question_bundle):
                raise SemanticQuestionInvalidated
            synth_result = await synthesize_answer(
                session,
                bundle=conversation.label_authors(semantic.bundle)
                if contextual
                else semantic.bundle,
                query=build_guarded_llm_query(query),
                config=cfg,
                qa_trace_id=trace.id,
                ledger_repo=LedgerRepo(),
                cache_repo=SynthesisCacheRepo(),
                provider=provider,
                max_evidence_items=SEMANTIC_QA_EVIDENCE_LIMIT,
                durable_placeholder=True,
                revalidate_after_provider=True,
                cache_enabled=False,
            )
            # The provider result and final ledger mutation must be visible
            # before the union fence is released. A waiting cascade can then
            # remove/redact the complete committed state without lock inversion.
            await SemanticQuotaRepo.touch(session, attempt_id=quota.attempt_id)
            await session.commit()
    except SemanticQuestionInvalidated:
        await _release_invalidated_semantic_question(
            message,
            session,
            attempt_id=quota.attempt_id,
            qa_trace_id=trace.id,
            embedding_llm_call_id=semantic.embedding_llm_call_id,
        )
        return
    except LookupError as exc:
        await _reply_semantic_lease_lost(
            message,
            session,
            attempt_id=quota.attempt_id,
            phase="synthesis",
            error=exc,
        )
        return
    except (ValueError, SQLAlchemyError) as exc:
        if isinstance(exc, SQLAlchemyError):
            await session.rollback()
        logger.error(
            "semantic_qa_synthesis_config_failed",
            extra={
                "attempt_id": quota.attempt_id,
                "qa_trace_id": trace.id,
                "error_class": type(exc).__name__,
            },
        )
        await SemanticQuotaRepo.finalize(
            session,
            attempt_id=quota.attempt_id,
            outcome="technical_failure",
            qa_trace_id=trace.id,
            embedding_llm_call_id=semantic.embedding_llm_call_id,
        )
        await session.commit()
        await _reply_after_technical_release(
            message,
            session,
            contextual=contextual,
            query=query,
            chat_id=message.chat.id,
            query_redacted=query_redacted,
            exclude_chat_message_id=persisted_chat_message_id,
            notice="AI-синтез технически недоступен. Показываю обычный поиск без AI.",
            required_governed_bundle=question_bundle,
        )
        return

    if isinstance(synth_result, AnswerWithCitations):
        try:
            # Reacquire the complete sorted union for the render/trace phase.
            # The provider ledger is already committed. Any summary written
            # here is committed before unlock, so a waiting cascade observes
            # and removes the complete state instead of racing a later update.
            async with hold_evidence_delivery_locks(session, provider_lock_bundle):
                await SemanticQuotaRepo.touch(session, attempt_id=quota.attempt_id)
                if not await _question_is_governed(session, question_bundle):
                    raise SemanticQuestionInvalidated
                render_bundle = await filter_surviving_evidence(
                    session,
                    semantic.bundle,
                    max_evidence_items=SEMANTIC_QA_EVIDENCE_LIMIT,
                )

                expected_ids = synth_result.surviving_evidence_ids
                if tuple(render_bundle.evidence_ids) != expected_ids or not set(
                    synth_result.citation_ids
                ).issubset(expected_ids):
                    await QaTraceRepo.update_retrieval_fields(
                        session,
                        qa_trace_id=trace.id,
                        evidence_ids=render_bundle.evidence_ids,
                        abstained=True,
                    )
                    await QaTraceRepo.update_llm_fields(
                        session,
                        qa_trace_id=trace.id,
                        llm_call_id=synth_result.llm_call_id,
                        llm_response_summary=None,
                        llm_response_redacted=True,
                        cost_usd=synth_result.cost_usd,
                    )
                    await _deliver_and_consume_semantic_attempt(
                        message,
                        session,
                        attempt_id=quota.attempt_id,
                        outcome="abstained",
                        qa_trace_id=trace.id,
                        embedding_llm_call_id=semantic.embedding_llm_call_id,
                        synthesis_llm_call_id=synth_result.llm_call_id,
                        reply_text=conversation.no_result(query if contextual else ""),
                    )
                    return

                users_by_id, sensitive_author = await _bundle_users(session, render_bundle)
                if sensitive_author or any(
                    contains_secret_like_data(item.snippet) for item in render_bundle.items
                ):
                    await QaTraceRepo.update_retrieval_fields(
                        session,
                        qa_trace_id=trace.id,
                        evidence_ids=[],
                        abstained=True,
                    )
                    await QaTraceRepo.update_llm_fields(
                        session,
                        qa_trace_id=trace.id,
                        llm_call_id=synth_result.llm_call_id,
                        llm_response_summary=None,
                        llm_response_redacted=True,
                        cost_usd=synth_result.cost_usd,
                    )
                    await _deliver_and_consume_semantic_attempt(
                        message,
                        session,
                        attempt_id=quota.attempt_id,
                        outcome="abstained",
                        qa_trace_id=trace.id,
                        embedding_llm_call_id=semantic.embedding_llm_call_id,
                        synthesis_llm_call_id=synth_result.llm_call_id,
                        reply_text=SENSITIVE_QA_REFUSAL,
                    )
                    return

                # Keep the complete delivery fence, but show only cited evidence.
                cited = replace(
                    render_bundle,
                    items=tuple(
                        item
                        for item in render_bundle.items
                        if item.message_version_id in synth_result.citation_ids
                    ),
                )
                normalized_answer = _normalize_provider_citations(
                    synth_result.answer_text,
                    cited,
                )
                reply_text = _format_bounded_mention_response(
                    normalized_answer,
                    cited,
                    users_by_id,
                )
                await QaTraceRepo.update_llm_fields(
                    session,
                    qa_trace_id=trace.id,
                    llm_call_id=synth_result.llm_call_id,
                    llm_response_summary=None
                    if query_redacted
                    else f"{_SEMANTIC_REPLAY_HTML_PREFIX}{reply_text}",
                    llm_response_redacted=query_redacted,
                    cost_usd=synth_result.cost_usd,
                )
                await session.commit()
        except SemanticQuestionInvalidated:
            await _release_invalidated_semantic_question(
                message,
                session,
                attempt_id=quota.attempt_id,
                qa_trace_id=trace.id,
                embedding_llm_call_id=semantic.embedding_llm_call_id,
            )
            return
        except LookupError as exc:
            await _reply_semantic_lease_lost(
                message,
                session,
                attempt_id=quota.attempt_id,
                phase="render",
                error=exc,
            )
            return
        except SQLAlchemyError as exc:
            await session.rollback()
            logger.error(
                "semantic_qa_render_revalidation_failed",
                extra={
                    "attempt_id": quota.attempt_id,
                    "error_class": type(exc).__name__,
                },
            )
            await SemanticQuotaRepo.finalize(
                session,
                attempt_id=quota.attempt_id,
                outcome="technical_failure",
                qa_trace_id=trace.id,
                embedding_llm_call_id=semantic.embedding_llm_call_id,
                synthesis_llm_call_id=synth_result.llm_call_id,
            )
            await session.commit()
            await _reply_after_technical_release(
                message,
                session,
                contextual=contextual,
                query=query,
                chat_id=message.chat.id,
                query_redacted=query_redacted,
                exclude_chat_message_id=persisted_chat_message_id,
                notice="AI-синтез технически недоступен.",
                required_governed_bundle=question_bundle,
            )
            return
        except ValueError as exc:
            logger.error(
                "semantic_qa_citation_render_failed",
                extra={
                    "attempt_id": quota.attempt_id,
                    "error_class": type(exc).__name__,
                },
            )
            await SemanticQuotaRepo.finalize(
                session,
                attempt_id=quota.attempt_id,
                outcome="technical_failure",
                qa_trace_id=trace.id,
                embedding_llm_call_id=semantic.embedding_llm_call_id,
                synthesis_llm_call_id=synth_result.llm_call_id,
            )
            await session.commit()
            await _reply_after_technical_release(
                message,
                session,
                contextual=contextual,
                query=query,
                chat_id=message.chat.id,
                query_redacted=query_redacted,
                exclude_chat_message_id=persisted_chat_message_id,
                notice="AI-синтез технически недоступен.",
                required_governed_bundle=question_bundle,
            )
            return
        try:
            await _deliver_and_consume_semantic_attempt(
                message,
                session,
                attempt_id=quota.attempt_id,
                outcome="answered",
                qa_trace_id=trace.id,
                embedding_llm_call_id=semantic.embedding_llm_call_id,
                synthesis_llm_call_id=synth_result.llm_call_id,
                reply_text=reply_text,
                clear_summary_on_failure=True,
                parse_mode="HTML",
                disable_web_page_preview=True,
                delivery_bundle=render_bundle,
                expected_evidence_ids=tuple(render_bundle.evidence_ids),
                required_governed_bundle=question_bundle,
            )
        except EvidenceInvalidatedBeforeDelivery:
            await QaTraceRepo.update_retrieval_fields(
                session,
                qa_trace_id=trace.id,
                evidence_ids=[],
                abstained=True,
            )
            await QaTraceRepo.update_llm_fields(
                session,
                qa_trace_id=trace.id,
                llm_call_id=synth_result.llm_call_id,
                llm_response_summary=None,
                llm_response_redacted=True,
                cost_usd=synth_result.cost_usd,
            )
            await _deliver_and_consume_semantic_attempt(
                message,
                session,
                attempt_id=quota.attempt_id,
                outcome="abstained",
                qa_trace_id=trace.id,
                embedding_llm_call_id=semantic.embedding_llm_call_id,
                synthesis_llm_call_id=synth_result.llm_call_id,
                reply_text=conversation.no_result(query if contextual else ""),
                required_governed_bundle=question_bundle,
            )
        return

    quota_outcome: Literal["abstained", "technical_failure"] = (
        "abstained" if synth_result.reason in _CONTENT_ABSTENTION_REASONS else "technical_failure"
    )
    await QaTraceRepo.update_llm_fields(
        session,
        qa_trace_id=trace.id,
        llm_call_id=synth_result.llm_call_id,
        llm_response_summary=None,
        llm_response_redacted=synth_result.reason.startswith("sensitive_"),
        cost_usd=synth_result.cost_usd,
    )
    if quota_outcome == "technical_failure":
        await SemanticQuotaRepo.finalize(
            session,
            attempt_id=quota.attempt_id,
            outcome=quota_outcome,
            qa_trace_id=trace.id,
            embedding_llm_call_id=semantic.embedding_llm_call_id,
            synthesis_llm_call_id=synth_result.llm_call_id,
        )
        await session.commit()
        await _reply_after_technical_release(
            message,
            session,
            contextual=contextual,
            query=query,
            chat_id=message.chat.id,
            query_redacted=query_redacted,
            exclude_chat_message_id=persisted_chat_message_id,
            notice="AI-синтез технически недоступен. Показываю обычный поиск без AI.",
            required_governed_bundle=question_bundle,
        )
    else:
        await _deliver_and_consume_semantic_attempt(
            message,
            session,
            attempt_id=quota.attempt_id,
            outcome="abstained",
            qa_trace_id=trace.id,
            embedding_llm_call_id=semantic.embedding_llm_call_id,
            synthesis_llm_call_id=synth_result.llm_call_id,
            reply_text=(
                SENSITIVE_QA_REFUSAL
                if synth_result.reason.startswith("sensitive_")
                else conversation.no_result(query if contextual else "")
            ),
            required_governed_bundle=question_bundle,
        )


async def recall_handler(
    message: Message,
    command: CommandObject,
    session: AsyncSession,
    raw_update: TelegramUpdate | None = None,  # surfaced by RawUpdatePersistenceMiddleware
    **data: Any,
) -> None:
    # Persist the /recall message itself FIRST, regardless of feature-flag state.
    # This closes the silent-drop hole when memory.qa.enabled=False.
    # Only persists for community-chat messages with a known sender.
    if message.chat.id == settings.COMMUNITY_CHAT_ID and message.from_user is not None:
        await UserRepo.upsert(
            session,
            telegram_id=message.from_user.id,
            username=getattr(message.from_user, "username", None),
            first_name=message.from_user.first_name,
            last_name=getattr(message.from_user, "last_name", None),
            is_bot=getattr(message.from_user, "is_bot", None),
        )
        await persist_message_with_policy(
            session,
            message,
            raw_update_id=raw_update.id if raw_update is not None else None,
            source="live",
        )

    if not await FeatureFlagRepo.get(session, QA_FEATURE_FLAG):
        return

    if message.from_user is None:
        return

    query = (command.args or "").strip()
    policy, _payload = detect_policy(text=query, caption=None)
    redact_query = policy != "normal"

    sender_id = message.from_user.id

    async def audit_empty(abstained: bool = True) -> None:
        await _write_trace(
            session,
            user_tg_id=sender_id,
            chat_id=message.chat.id,
            query=query,
            evidence_ids=[],
            abstained=abstained,
            redact_query=redact_query,
        )

    if message.chat.id != settings.COMMUNITY_CHAT_ID:
        try:
            await message.reply("Команда /recall работает только в community чате.")
        except TelegramForbiddenError:
            # Bot lacks can_send_messages in this chat (e.g. kicked, restricted).
            # Audit-only path: still record the abstain trace, do not raise.
            logger.info(
                "recall refused: bot lacks send permission",
                extra={
                    "chat_id": message.chat.id,
                    "user_id": getattr(message.from_user, "id", None),
                },
            )
        await audit_empty()
        return

    user = await UserRepo.get(session, message.from_user.id)
    if user is None or not (user.is_member or user.is_admin):
        await message.reply("Доступ только участникам сообщества.")
        await audit_empty()
        return

    if not query:
        await message.reply(
            "Использование: <code>/recall &lt;вопрос&gt;</code>",
            parse_mode="HTML",
        )
        await audit_empty()
        return

    result = await run_qa(
        session,
        query=query,
        chat_id=message.chat.id,
        redact_query_in_audit=redact_query,
    )

    users_by_id: dict[int, object] = {}
    for item in result.bundle.items:
        if item.user_id is None or item.user_id in users_by_id:
            continue
        author = await UserRepo.get(session, item.user_id)
        if author is not None:
            users_by_id[item.user_id] = author

    # Phase 5 LLM synthesis branch — only when flag ON AND bundle non-empty.
    # When the flag is OFF (or bundle empty), execution falls through to the
    # byte-for-byte Phase 4 path below (contracts.md §6.2).
    if (
        await FeatureFlagRepo.get(session, LLM_SYNTHESIS_FEATURE_FLAG)
        and not result.bundle.abstained
        and len(result.bundle.evidence_ids) > 0
    ):
        quota = await acquire_daily_llm_question_slot(
            session,
            user_tg_id=message.from_user.id,
        )
        if not quota.allowed:
            deterministic_answer = _format_response(
                result.bundle,
                users_by_id,
            )
            await message.reply(
                f"Лимит — {quota.limit} AI-вопроса в день. "
                f"Показываю обычный поиск без AI.\n\n{deterministic_answer}",
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            await _write_trace(
                session,
                user_tg_id=message.from_user.id,
                chat_id=message.chat.id,
                query=query,
                evidence_ids=result.bundle.evidence_ids,
                abstained=False,
                redact_query=result.query_redacted,
            )
            return

        # BINDING 4-step ORDER per contracts.md §6.1. Tested in
        # tests/handlers/test_qa_llm_synthesis.py.
        #
        # Step 1: Create QaTrace FIRST so the gateway can populate
        # llm_usage_ledger.qa_trace_id from the start of the call. This
        # makes the §8 cascade layers join correctly via either FK
        # direction.
        trace = await QaTraceRepo.create(
            session,
            user_tg_id=message.from_user.id,
            chat_id=message.chat.id,
            query=query,
            evidence_ids=result.bundle.evidence_ids,
            abstained=False,
            redact_query=result.query_redacted,
        )

        # Step 2: dispatch synthesize_answer with required qa_trace_id +
        # DI deps. Any exception (provider misconfig, transport bug,
        # gateway invariant breach) is caught here so the handler NEVER
        # crashes the bot — the fallback path renders the Phase 4 reply.
        # The qa_traces row remains intact with LLM columns NULL so the
        # audit log shows "tried synthesis, dispatch failed". No
        # update_llm_fields call is issued (no ledger row to point at).
        try:
            cfg = _load_gateway_config()
            provider = _resolve_provider(cfg.provider)
            synth_result = await synthesize_answer(
                session,
                bundle=result.bundle,
                query=query,
                config=cfg,
                qa_trace_id=trace.id,
                ledger_repo=LedgerRepo(),
                cache_repo=SynthesisCacheRepo(),
                provider=provider,
            )
        except Exception as exc:
            logger.error(
                "recall_llm_synthesis_failed",
                extra={
                    "qa_trace_id": trace.id,
                    "chat_id": message.chat.id,
                    "error_class": type(exc).__name__,
                    "error_subtype": _safe_qa_provider_error_subtype(exc),
                },
            )
            # The trace (and any gateway ledger mutation completed before the
            # exception) must survive an outbound Telegram failure.
            await session.commit()
            await message.reply(
                _format_response(result.bundle, users_by_id),
                parse_mode="HTML",
                disable_web_page_preview=True,
            )
            return

        # Step 3: UPDATE QaTrace with LLM fields. Touches ONLY the 4
        # Phase 5 columns (query_text / evidence_ids / abstained /
        # query_redacted stay untouched per contracts.md §6.1 + §12.3).
        await QaTraceRepo.update_llm_fields(
            session,
            qa_trace_id=trace.id,
            llm_call_id=synth_result.llm_call_id,
            llm_response_summary=getattr(synth_result, "answer_text", None),
            llm_response_redacted=False,
            cost_usd=synth_result.cost_usd,
        )

        # Step 4: render the AnswerWithCitations template OR fall back to
        # the Phase 4 evidence list on Abstention.
        if isinstance(synth_result, AnswerWithCitations):
            reply_text = _format_synthesized_response(synth_result, result.bundle, users_by_id)
        else:
            reply_text = _format_response(result.bundle, users_by_id)
        # Keep paid usage/quota and the trace durable before the external send.
        # DbSessionMiddleware rolls back when Telegram raises.
        await session.commit()
        await message.reply(
            reply_text,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    # Flag OFF (or bundle empty) → Phase 4 byte-for-byte path (UNCHANGED).
    # Do NOT refactor or reformat this block — tested by
    # tests/handlers/test_qa_recall_phase4_preserved.py.
    await message.reply(
        _format_response(result.bundle, users_by_id),
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
    await _write_trace(
        session,
        user_tg_id=message.from_user.id,
        chat_id=message.chat.id,
        query=query,
        evidence_ids=result.bundle.evidence_ids,
        abstained=result.bundle.abstained,
        redact_query=result.query_redacted,
    )


@router.message(conversation.ConversationFilter())
async def mention_question_handler(
    message: Message,
    qa_question: TriggeredQuestion,
    session: AsyncSession,
    raw_update: TelegramUpdate | None = None,
    contextual: bool = False,
) -> None:
    """Persist eligible questions before product help, clarification or retrieval."""
    sender = message.from_user
    if sender is None or sender.is_bot or message.chat.id != settings.COMMUNITY_CHAT_ID:
        return

    # qa.router is above chat_messages.router.  A triggering question is
    # consumed here, so persist it before any flag/access/LLM early return.
    await UserRepo.upsert(
        session,
        telegram_id=sender.id,
        username=getattr(sender, "username", None),
        first_name=sender.first_name,
        last_name=getattr(sender, "last_name", None),
        is_bot=getattr(sender, "is_bot", None),
    )
    persisted = await persist_message_with_policy(
        session,
        message,
        raw_update_id=raw_update.id if raw_update is not None else None,
        source="live",
    )

    if not await FeatureFlagRepo.get(session, QA_FEATURE_FLAG):
        return

    user = await UserRepo.get(session, sender.id)
    if user is None or not (user.is_member or user.is_admin):
        await _reply_to_mention(message, "Доступ только участникам сообщества.")
        return

    existing_trace = await QaTraceRepo.get_by_source_chat_message_id(
        session,
        persisted.chat_message.id,
    )
    query = qa_question.query
    query_redacted = False
    raw_content = message.text if isinstance(message.text, str) else message.caption
    if contains_secret_like_data(query) or (
        isinstance(raw_content, str) and contains_secret_like_data(raw_content)
    ):
        await _reply_to_mention(message, SENSITIVE_QA_REFUSAL)
        if existing_trace is None:
            await _write_sensitive_trace(
                session,
                user_tg_id=sender.id,
                chat_id=message.chat.id,
                source_chat_message_id=persisted.chat_message.id,
            )
        return
    if existing_trace is not None:
        await _reply_to_mention(
            message,
            "Этот вопрос уже обработан; сохранённый ответ повторно не показывается.",
        )
        return

    if not query:
        await _reply_to_mention(
            message,
            "Напиши вопрос после упоминания Шкодера.",
        )
        await _write_trace(
            session,
            user_tg_id=sender.id,
            chat_id=message.chat.id,
            query="",
            evidence_ids=[],
            abstained=True,
            redact_query=query_redacted,
            source_chat_message_id=persisted.chat_message.id,
        )
        return

    anchor = None
    if contextual:
        if persisted.chat_message.memory_policy != "normal" or persisted.chat_message.is_redacted:
            return
        answer = await conversation.local_answer(session, message, qa_question)
        if not answer and message.reply_to_message and not qa_question.via_reply:
            anchor = await conversation.reply_source(session, message)
            if not anchor:
                answer = conversation.CLARIFY
        if answer:
            await _write_trace(
                session,
                user_tg_id=sender.id,
                chat_id=message.chat.id,
                query=query,
                evidence_ids=[],
                abstained=answer == conversation.CLARIFY,
                redact_query=False,
                source_chat_message_id=persisted.chat_message.id,
            )
            await _reply_to_mention(message, answer)
            return

    if not await FeatureFlagRepo.get(session, LLM_SYNTHESIS_FEATURE_FLAG):
        await _reply_to_mention(message, "AI-поиск по памяти сейчас недоступен.")
        await _write_trace(
            session,
            user_tg_id=sender.id,
            chat_id=message.chat.id,
            query=query,
            evidence_ids=[],
            abstained=True,
            redact_query=query_redacted,
            source_chat_message_id=persisted.chat_message.id,
        )
        return

    semantic_enabled = await FeatureFlagRepo.get(session, SEMANTIC_QA_FEATURE_FLAG)
    if not semantic_enabled:
        semantic_enabled = await FeatureFlagRepo.get(
            session,
            SEMANTIC_QA_FEATURE_FLAG,
            scope_type="user",
            scope_id=str(sender.id),
        )
    if anchor:
        source, version, topic = anchor
        # Never write another member's text into the asker's trace or a synthesis cache.
        query = conversation.contextual_query(query, topic)
        query_redacted = True
    if semantic_enabled or anchor or (contextual and not qa_question.via_mention):
        question_bundle = _semantic_question_bundle(
            message,
            current_message_version_id=persisted.chat_message.current_version_id,
            persisted_chat_message_id=persisted.chat_message.id,
            query=query,
        )
        if anchor:
            assert message.reply_to_message is not None
            parent_bundle = _semantic_question_bundle(
                message.reply_to_message,
                current_message_version_id=version.id,
                persisted_chat_message_id=source.id,
                query=query,
            )
            question_bundle = _merge_governance_bundles(question_bundle, parent_bundle)
        if not semantic_enabled:
            # No provider can be called for reply context outside the guarded semantic path.
            await session.commit()
            async with hold_evidence_delivery_locks(session, question_bundle):
                if not await _question_is_governed(session, question_bundle):
                    await _reply_to_mention(message, conversation.CLARIFY)
                    return
                ordinary = await _ordinary_search_result(
                    session,
                    contextual=contextual,
                    query=conversation.search_terms(topic) if anchor else query,
                    chat_id=message.chat.id,
                    query_redacted=True,
                    exclude_chat_message_id=persisted.chat_message.id,
                )
                bundle = await conversation.prior_sources(
                    session,
                    message,
                    ordinary.bundle,
                    question_bundle,
                    limit=SEMANTIC_QA_EVIDENCE_LIMIT,
                )
                await _write_trace(
                    session,
                    user_tg_id=sender.id,
                    chat_id=message.chat.id,
                    query=query,
                    evidence_ids=bundle.evidence_ids,
                    abstained=bundle.abstained,
                    redact_query=True,
                    source_chat_message_id=persisted.chat_message.id,
                )
                await session.commit()
            if bundle.abstained and not anchor:
                await _reply_to_mention(message, conversation.no_result(query))
                return
            await _reply_with_governed_ordinary_search(
                message,
                session,
                bundle=bundle,
                notice="Поиск по смыслу выключен. Ищу по словам.",
                required_governed_bundle=question_bundle,
            )
            return
        await _semantic_mention_question(
            message=message,
            session=session,
            sender_id=sender.id,
            persisted_chat_message_id=persisted.chat_message.id,
            question_bundle=question_bundle,
            query=query,
            query_redacted=query_redacted,
            contextual=contextual,
        )
        return

    result = await run_qa(
        session,
        query=query,
        chat_id=message.chat.id,
        redact_query_in_audit=query_redacted,
        limit=DEFAULT_VECTOR_CANDIDATE_LIMIT if contextual else QA_EVIDENCE_LIMIT,
        exclude_chat_message_id=persisted.chat_message.id,
        human_only=True,
    )
    if contextual:
        question_bundle = _semantic_question_bundle(
            message,
            current_message_version_id=persisted.chat_message.current_version_id,
            persisted_chat_message_id=persisted.chat_message.id,
            query=query,
        )
        result = replace(
            result,
            bundle=await conversation.prior_sources(
                session, message, result.bundle, question_bundle, limit=QA_EVIDENCE_LIMIT
            ),
        )
    if any(contains_secret_like_data(item.snippet) for item in result.bundle.items):
        await _reply_to_mention(message, SENSITIVE_QA_REFUSAL)
        await _write_sensitive_trace(
            session,
            user_tg_id=sender.id,
            chat_id=message.chat.id,
            source_chat_message_id=persisted.chat_message.id,
        )
        return
    if result.bundle.abstained or not result.bundle.evidence_ids:
        await _reply_to_mention(
            message,
            conversation.no_result(query if contextual else ""),
        )
        await _write_trace(
            session,
            user_tg_id=sender.id,
            chat_id=message.chat.id,
            query=query,
            evidence_ids=[],
            abstained=True,
            redact_query=query_redacted,
            source_chat_message_id=persisted.chat_message.id,
        )
        return

    users_by_id: dict[int, object] = {}
    sensitive_author = False
    for item in result.bundle.items:
        if item.user_id is None or item.user_id in users_by_id:
            continue
        author = await UserRepo.get(session, item.user_id)
        if author is not None:
            if contains_secret_like_data(_compact_author_value(author)):
                sensitive_author = True
                break
            users_by_id[item.user_id] = author

    if sensitive_author:
        await _reply_to_mention(message, SENSITIVE_QA_REFUSAL)
        await _write_sensitive_trace(
            session,
            user_tg_id=sender.id,
            chat_id=message.chat.id,
            source_chat_message_id=persisted.chat_message.id,
        )
        return

    quota = await acquire_daily_llm_question_slot(
        session,
        user_tg_id=sender.id,
    )
    if not quota.allowed:
        deterministic_answer = _format_bounded_mention_response(
            f"Лимит — {quota.limit} AI-вопроса в день. Показываю обычный поиск без AI.",
            result.bundle,
            users_by_id,
            sources_heading="Найденные свидетельства:",
        )
        await _reply_to_mention(
            message,
            deterministic_answer,
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        await _write_trace(
            session,
            user_tg_id=sender.id,
            chat_id=message.chat.id,
            query=query,
            evidence_ids=result.bundle.evidence_ids,
            abstained=False,
            redact_query=query_redacted,
            source_chat_message_id=persisted.chat_message.id,
        )
        return

    # Trace-before-gateway preserves the Phase 5 cascade/ledger FK contract.
    trace = await QaTraceRepo.create(
        session,
        user_tg_id=sender.id,
        chat_id=message.chat.id,
        query=query,
        evidence_ids=result.bundle.evidence_ids,
        abstained=False,
        redact_query=query_redacted,
        source_chat_message_id=persisted.chat_message.id,
    )
    try:
        cfg = _load_gateway_config()
        provider = _resolve_provider(cfg.provider)
        synth_result = await synthesize_answer(
            session,
            bundle=result.bundle,
            query=build_guarded_llm_query(query),
            config=cfg,
            qa_trace_id=trace.id,
            ledger_repo=LedgerRepo(),
            cache_repo=SynthesisCacheRepo(),
            provider=provider,
        )
    except Exception as exc:
        # Provider payloads may contain user content or credentials.  Log only
        # the exception class and stable audit identifiers, then preserve the
        # trace before attempting the deterministic Telegram fallback.
        logger.error(
            "mention_llm_synthesis_failed error_class=%s",
            type(exc).__name__,
            extra={"qa_trace_id": trace.id, "chat_id": message.chat.id},
        )
        await session.commit()
        await _reply_to_mention(
            message,
            _format_bounded_mention_response(
                "",
                result.bundle,
                users_by_id,
                sources_heading="Найденные свидетельства:",
            ),
            parse_mode="HTML",
            disable_web_page_preview=True,
        )
        return

    sensitive_gateway_refusal = not isinstance(
        synth_result, AnswerWithCitations
    ) and synth_result.reason in {"sensitive_input", "sensitive_output"}
    if sensitive_gateway_refusal:
        reply_text = SENSITIVE_QA_REFUSAL
        response_summary = None
        response_redacted = True
    elif isinstance(synth_result, AnswerWithCitations):
        try:
            bounded_answer = limit_answer_text(synth_result.answer_text)
        except ValueError:
            reply_text = SENSITIVE_QA_REFUSAL
            response_summary = None
            response_redacted = True
        else:
            if bounded_answer:
                reply_text = _format_bounded_mention_response(
                    bounded_answer,
                    result.bundle,
                    users_by_id,
                )
                response_summary = bounded_answer
                response_redacted = bounded_answer != synth_result.answer_text
            else:
                reply_text = _format_bounded_mention_response(
                    "",
                    result.bundle,
                    users_by_id,
                    sources_heading="Найденные свидетельства:",
                )
                response_summary = None
                response_redacted = bool(synth_result.answer_text)
    else:
        reply_text = _format_bounded_mention_response(
            "",
            result.bundle,
            users_by_id,
            sources_heading="Найденные свидетельства:",
        )
        response_summary = None
        response_redacted = False

    await QaTraceRepo.update_llm_fields(
        session,
        qa_trace_id=trace.id,
        llm_call_id=synth_result.llm_call_id,
        llm_response_summary=response_summary,
        llm_response_redacted=response_redacted,
        cost_usd=synth_result.cost_usd,
    )
    # Provider usage, cache, trace, and the per-user quota ledger must survive
    # an outbound Telegram failure.  The middleware may roll back after a send
    # exception, so make the paid/audited transaction durable first.
    await session.commit()
    await _reply_to_mention(
        message,
        reply_text,
        parse_mode="HTML",
        disable_web_page_preview=True,
    )
