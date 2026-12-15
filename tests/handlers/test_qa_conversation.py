"""#409 — replay synthetic conversations, never private transcripts."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.types import Message

from tests.conftest import import_module

pytestmark = pytest.mark.usefixtures("app_env")
CHAT = -1001234567890
NOW = datetime.now(timezone.utc).replace(microsecond=0)
BOT = 719
MEMBER = 733


def msg(text, mid=700, sender=MEMBER, parent=None):
    return Message.model_validate(
        {
            "chat": {"id": CHAT, "type": "supergroup"},
            "from": {"id": sender, "first_name": "Test", "is_bot": sender == BOT},
            "message_id": mid,
            "date": NOW - timedelta(seconds=700 - mid),
            "text": text,
            "reply_to_message": parent,
        }
    )


async def route(message, session):
    mod = import_module("bot.handlers.qa_conversation")
    bot = SimpleNamespace(
        id=BOT, me=AsyncMock(return_value=SimpleNamespace(id=BOT, username="helper_bot"))
    )
    return await mod.ConversationFilter()(message, bot, session)


@pytest.mark.parametrize(
    ("text", "reply_bot", "enabled", "triggers"),
    [
        ("Спасибо за интро!", True, True, False),
        ("Всё работает. Проверь личку с @helper_bot", False, True, False),
        ("Напиши @helper_bot", False, False, True),
        ("Собери отзывы про сервис", True, True, True),
        ("Где искать анкету?", True, False, False),
        ("Где искать анкету?", True, True, True),
        ("Как подать анкету? @helper_bot", False, False, True),
        ("Помнишь, как мы обсуждали апрувы в Шкодере?", False, True, False),
        ("/help", True, True, False),
        ("После апрува бот завис?", False, False, False),
    ],
)
async def test_opt_in(monkeypatch, text, reply_bot, enabled, triggers):
    mod = import_module("bot.handlers.qa_conversation")
    monkeypatch.setattr(mod.FeatureFlagRepo, "get", AsyncMock(return_value=enabled))
    result = await route(
        msg(text, parent=msg("🎉 Интро", 699, BOT) if reply_bot else None), AsyncMock()
    )
    assert bool(result) == triggers
    if result:
        assert result.get("contextual", False) == enabled


@pytest.fixture()
async def community(db_session, monkeypatch):
    qa = import_module("bot.handlers.qa")
    models = import_module("bot.db.models")
    db_session.add(models.User(id=MEMBER, first_name="Test", is_member=True, is_bot=False))
    await db_session.flush()
    flags = {qa.QA_FEATURE_FLAG, qa.LLM_SYNTHESIS_FEATURE_FLAG, qa.conversation.CONTEXT_FLAG}

    async def get(_session, key, **kwargs):
        return key in flags

    monkeypatch.setattr(qa.FeatureFlagRepo, "get", get)
    # The outer rollback fixture owns the writer locks. A second lock connection
    # would block on those same rows until teardown (see test_recall_hybrid).
    locks = import_module("bot.services.advisory_locks")
    monkeypatch.setattr(locks, "_engine_for_session", lambda _: None)
    send = AsyncMock()
    monkeypatch.setattr(Message, "reply", send)
    return qa, send, flags


async def ask(qa, message, session):
    args = await route(message, session)
    assert args
    await qa.mention_question_handler(message, session=session, **args)


@pytest.mark.parametrize(
    ("message", "expected"),
    [
        (msg("@helper_bot где посмотреть интро после одобрения?"), "точному совпадению"),
        (
            msg(
                "Какие средства тестировал, что скажешь?",
                parent=msg("🎉 Интро\nТестирую инструменты", 690, BOT),
            ),
            "автора интро",
        ),
        (msg("@member после апрува не добавился новичок, бот подвис?"), "нажмёт на ссылку"),
        (msg("@helper_bot после одобрения не пришло приглашение?"), "нажмёт на ссылку"),
        (msg("Была ли встреча про записные книжки?", parent=msg("🎉 Интро", 690, BOT)), "месяц"),
        (msg("@helper_bot собери саммари на эту тему"), "Про какую тему"),
    ],
)
async def test_conversation(community, db_session, message, expected):
    qa, send, _ = community
    await ask(qa, message, db_session)
    send.assert_awaited_once()
    assert expected in send.await_args.args[0]
    assert "t.me/+" not in send.await_args.args[0]


def test_context_fits_guard_after_unicode_expansion():
    conversation = import_module("bot.handlers.qa_conversation")
    guards = import_module("bot.services.qa_guardrails")
    query = conversation.contextual_query(
        "Собери " + "…ﬃ" * 50 + " отзывы?", "Контекст " + "ﬃ…" * 90 + " конец"
    )
    assert len(query) <= 145
    assert "отзывы? — Контекст" in query and query.endswith("конец")
    assert len(guards.build_guarded_llm_query(query)) <= 256


async def test_followup_after_refusal(community, db_session):
    qa, send, _ = community
    original = msg("@helper_bot где искать интро?", 698)
    saved = await qa.persist_message_with_policy(db_session, original, source="live")
    await qa.QaTraceRepo.create(
        db_session,
        user_tg_id=MEMBER,
        chat_id=CHAT,
        query="где искать интро?",
        source_chat_message_id=saved.chat_message.id,
        evidence_ids=[],
        abstained=True,
        redact_query=False,
    )
    parent = msg("Не нашёл достаточно подтверждений в памяти сообщества.", 699, BOT)
    parent = parent.model_copy(update={"message_thread_id": original.message_id})
    await ask(qa, msg("Поищи ещё раз", parent=parent), db_session)
    assert "перешли мне в личку" in send.await_args.args[0]
    assert "уже вступил" in send.await_args.args[0]
    other = msg("Поищи ещё раз", 701, MEMBER + 1, parent).model_copy(
        update={"message_thread_id": original.message_id}
    )
    assert await qa.conversation.previous_intro_question(db_session, other)
    forum = other.model_copy(update={"is_topic_message": True})
    assert not await qa.conversation.previous_intro_question(db_session, forum)
    saved.chat_message.is_redacted = True
    await db_session.flush()
    assert not await qa.conversation.previous_intro_question(db_session, other)
    saved.chat_message.is_redacted = False
    await db_session.flush()
    unlinked = parent.model_copy(update={"message_thread_id": None})
    await ask(qa, msg("Поищи ещё раз", 701, parent=unlinked), db_session)
    assert send.await_args.args[0] == qa.conversation.CLARIFY


async def test_unavailable_anchor_never_reaches_provider(community, db_session, monkeypatch):
    qa, send, flags = community
    flags.add(qa.SEMANTIC_QA_FEATURE_FLAG)
    run = AsyncMock()
    monkeypatch.setattr(qa, "_semantic_mention_question", run)
    await ask(
        qa, msg("@helper_bot что писали на эту тему?", parent=msg("hidden", 699, 98)), db_session
    )
    run.assert_not_awaited()
    assert send.await_args.args[0] == qa.conversation.CLARIFY


@pytest.mark.parametrize("semantic", [True, False])
async def test_summary_uses_governed_parent_and_three_earlier_reports(
    community, db_session, monkeypatch, semantic
):
    from decimal import Decimal
    from bot.services.llm_providers import ProviderResult
    from bot.services.llm_providers.openai_embeddings import EmbeddingResult

    qa, send, flags = community
    gateway = import_module("bot.services.llm_gateway")
    index = import_module("bot.services.semantic_index")
    service = import_module("bot.services.qa")
    models = import_module("bot.db.models")

    # Deterministic distances isolate retrieval from the quality of a hosted embedder.
    def vector(text):
        if "пироги" in text:
            return (0.0, 1.0) + (0.0,) * 1534
        offset = 0.1 if "удалённой машине" in text else 0.0
        return (1.0, offset) + (0.0,) * 1534

    config = gateway.EmbeddingGatewayConfig("text-embedding-3-small", 1536, Decimal(5), Decimal(10))

    class Embed:
        async def embed(self, *, inputs, **kwargs):
            return EmbeddingResult(
                vectors=tuple(vector(text) for text in inputs),
                tokens_in=8,
                request_id="mock",
                raw_latency_ms=1,
            )

    reports = [
        "Сервис на VPS заблокировал мой аккаунт.",
        "У меня тоже блокировка при работе с VPS.",
        "У коллег на удалённой машине доступ сохранился.",
        "После проверки сервис снова заработал.",
        "Дополню свой рассказ про блокировку.",
        "Пеку пироги с яблоками.",
    ]
    parent = msg("Защитит ли VPS от блокировки сервиса?", 699, 8999)
    earlier = []
    for i, body in enumerate(reports):
        earlier.append(msg(body, 650 + i, 8000 if i == 4 else 8000 + i))
    # Later evidence can fill the unfiltered top five, but may never reach synthesis.
    earlier.extend(msg("VPS VPS VPS новый отзыв", 701 + i, 9100 + i) for i in range(6))
    for message in [*earlier, parent]:
        await qa.UserRepo.upsert(db_session, message.from_user.id, None, "Test", None, False)
        await qa.persist_message_with_policy(db_session, message, source="live")
    if semantic:
        flags.add(qa.SEMANTIC_QA_FEATURE_FLAG)
        documents = await index.list_eligible_message_documents(db_session, chat_id=CHAT)
        await index._index_batch(db_session, documents=documents, config=config, provider=Embed())

    monkeypatch.setattr(service, "load_embedding_gateway_config", lambda: config)

    async def embed(session, **kw):
        assert "VPS" in kw["inputs"][0]
        return await gateway.embed_texts(session, **{**kw, "provider": Embed()})

    monkeypatch.setattr(service, "embed_texts", embed)
    monkeypatch.setattr(
        qa,
        "_load_gateway_config",
        lambda: gateway.LLMGatewayConfig(
            "deepseek", "deepseek-flash", Decimal(5), Decimal(10), "test"
        ),
    )
    prompts = []

    class Provider:
        async def call(self, *, prompt, model):
            import json

            prompts.append(prompt)
            records = prompt.split("EVIDENCE_JSONL:\n")[1].split("\nALLOWED_CITATIONS")[0]
            entries = [json.loads(line) for line in records.splitlines()]
            ids = tuple(e["message_version_id"] for e in entries if "Дополню" not in e["snippet"])
            return ProviderResult(
                "Опыт разный. " + " ".join(f"[[mv:{i}]]" for i in ids), ids, 8, 5, "mock", 1
            )

    monkeypatch.setattr(qa, "_resolve_provider", lambda _: Provider())
    question = msg(
        "Что писали другие? @helper_bot собери саммари только про стоимость", parent=parent
    )
    await ask(qa, question.model_copy(update={"message_thread_id": parent.message_id}), db_session)
    send.assert_awaited_once()
    text = send.await_args.args[0]
    assert all(f'/{i}"' in text for i in (650, 651)), text
    assert not any(f'/{i}"' in text for i in (655, *range(701, 707)))
    assert '/699"' not in text and "[[mv:" not in text
    if semantic:
        assert len(prompts) == 1 and "VPS" in prompts[0]
        expected_query = (await route(question, db_session))["qa_question"].query
        assert expected_query[-20:] in prompts[0]
        assert '/652"' in text and "пироги" not in prompts[0]
        assert "новый отзыв" not in prompts[0]
        assert "Дополню" in prompts[0] and '/654"' not in text
        assert "Ignore unrelated records" in prompts[0]
        assert "Опыт разный" in text
        assert all(f"[Автор {i}]" in prompts[0] for i in (1, 2, 3, 4))
        assert "[Автор 5]" not in prompts[0]
    else:
        assert not prompts and '/652"' not in text
    from sqlalchemy import select

    trace = await db_session.scalar(select(models.QaTrace).where(models.QaTrace.chat_id == CHAT))
    assert trace.query_text is None and trace.llm_response_summary is None


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("sent", "через 4 с"),
        ("failed", "не получилось"),
        ("pending", "не могу подтвердить"),
        ("future", "не могу подтвердить"),
        ("wrong-chat", "не могу подтвердить"),
        ("wrong-user", "не могу подтвердить"),
        ("ambiguous", "несколько поручительств"),
        ("duplicate", "не могу подтвердить"),
        ("wrong-voucher", "не могу подтвердить"),
        ("no-access", None),
        ("not-member", None),
        ("public", None),
    ],
)
async def test_invite_status_is_private_and_read_only(
    community, db_session, monkeypatch, case, expected
):
    qa, _, flags = community
    vouch = import_module("bot.handlers.vouch")
    models = import_module("bot.db.models")
    if case != "no-access":
        flags.add(vouch.INVITE_STATUS_FLAG)
    if case == "not-member":
        user = await db_session.get(models.User, MEMBER)
        user.is_member = False
    approved = NOW - timedelta(minutes=1)
    for uid in (999, 998):
        db_session.add(models.User(id=uid, first_name="Other", is_bot=False))
    await db_session.flush()
    for uid in [999, 998] if case == "ambiguous" else [999]:
        app = models.Application(
            user_id=uid,
            flow_kind="admission",
            status="vouched",
            catalog_version="intro-v2",
            confirmed_intro_html="synthetic",
            invite_user_id=uid,
            vouched_at=approved,
            vouched_by=MEMBER,
        )
        db_session.add(app)
        await db_session.flush()
        db_session.add(
            models.VouchLog(
                voucher_id=998 if case == "wrong-voucher" else MEMBER,
                vouchee_id=uid,
                application_id=app.id,
                created_at=approved,
            )
        )
        if uid == 998:
            continue
        for _ in range(2 if case == "duplicate" else 1):
            db_session.add(
                models.InviteOutbox(
                    application_id=app.id,
                    user_id=998 if case == "wrong-user" else uid,
                    chat_id=CHAT + 1 if case == "wrong-chat" else CHAT,
                    status=case if case in ("failed", "pending") else "sent",
                    created_at=approved,
                    sent_at=None
                    if case in ("failed", "pending")
                    else approved + timedelta(seconds=90 if case == "future" else 4.43),
                    invite_link="private-value",
                )
            )
    await db_session.flush()
    message = msg("/invite_status")
    if case != "public":
        message = message.model_copy(
            update={"chat": message.chat.model_copy(update={"id": MEMBER, "type": "private"})}
        )
    answer = AsyncMock()
    monkeypatch.setattr(Message, "answer", answer)
    await vouch.invite_status(message, db_session)
    if expected:
        answer.assert_awaited_once()
        reply = answer.await_args.args[0]
        assert expected in reply
        assert all(word not in reply for word in ("private-value", "999", "Other"))
    else:
        answer.assert_not_awaited()
    assert not db_session.dirty and not db_session.new


async def test_group_invite_question_only_offers_private_check(community, db_session):
    qa, send, flags = community
    flags.add(qa.conversation.INVITE_STATUS_FLAG)
    await ask(qa, msg("Бот завис после одобрения?"), db_session)
    assert (
        send.await_args.args[0]
        == qa.conversation.INVITE_HELP
        + " Если ты поручился за него, напиши мне в личку /invite_status."
    )


@pytest.mark.parametrize("reason", ["redacted", "wrong-topic", "late-edit", "pending-removal"])
async def test_unavailable_reply_content_is_never_reused(community, db_session, reason):
    qa, send, flags = community
    flags.add(qa.SEMANTIC_QA_FEATURE_FLAG)
    models = import_module("bot.db.models")
    parent = msg("текст родителя", 699)
    record = (await qa.persist_message_with_policy(db_session, parent, source="live")).chat_message
    if reason == "redacted":
        record.is_redacted = True
    elif reason == "wrong-topic":
        record.message_thread_id = 909
    elif reason == "late-edit":
        mv = await db_session.get(models.MessageVersion, record.current_version_id)
        mv.edit_date = NOW + timedelta(minutes=1)
    else:
        events = import_module("bot.db.repos.forget_event")
        await events.ForgetEventRepo.create(
            db_session,
            target_type="message",
            target_id=str(record.id),
            actor_user_id=MEMBER,
            authorized_by="admin",
            tombstone_key=f"message:{CHAT}:{record.message_id}",
        )
    await db_session.flush()
    await ask(qa, msg("Собери мнения @helper_bot", parent=parent), db_session)
    assert send.await_args.args[0] == qa.conversation.CLARIFY


async def test_another_members_grant_does_not_enable_status(db_session, monkeypatch):
    handler = import_module("bot.handlers.vouch")
    models = import_module("bot.db.models")
    db_session.add(models.User(id=MEMBER, first_name="Test", is_member=True, is_bot=False))
    await handler.FeatureFlagRepo.set_enabled(
        db_session, handler.INVITE_STATUS_FLAG, True, scope_type="user", scope_id="884"
    )
    message = msg("/invite_status")
    private = message.model_copy(
        update={"chat": message.chat.model_copy(update={"id": MEMBER, "type": "private"})}
    )
    lookup = AsyncMock(return_value="test")
    monkeypatch.setattr(handler, "_recent_invitation", lookup)
    monkeypatch.setattr(Message, "answer", AsyncMock())
    await handler.invite_status(private, db_session)
    lookup.assert_not_awaited()
    await handler.FeatureFlagRepo.set_enabled(
        db_session, handler.INVITE_STATUS_FLAG, True, scope_type="user", scope_id=str(MEMBER)
    )
    await handler.invite_status(private, db_session)
    lookup.assert_awaited_once_with(db_session, MEMBER, private.date)
