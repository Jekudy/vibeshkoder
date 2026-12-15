from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, Message
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from bot.config import settings
from bot.db.models import Application, InviteOutbox, VouchLog
from bot.db.repos.feature_flag import FeatureFlagRepo
from bot.filters.chat_type import PrivateChatFilter
from bot.db.repos.application import ApplicationRepo
from bot.db.repos.invite_outbox import InviteOutboxRepo
from bot.db.repos.user import UserRepo
from bot.db.repos.vouch import VouchRepo
from bot.html_escape import html_escape
from bot.keyboards.inline import ReadyCallback, VouchCallback
from bot.texts import (
    ALREADY_PROCESSED,
    CANT_VOUCH_SELF,
    ONLY_MEMBERS_VOUCH,
    VOUCHED_NOTIFICATION,
)

logger = logging.getLogger(__name__)

router = Router(name="vouch")


@router.callback_query(VouchCallback.filter())
async def handle_vouch(
    callback: CallbackQuery,
    callback_data: VouchCallback,
    session: AsyncSession,
) -> None:
    if callback.from_user is None:
        return

    voucher_id = callback.from_user.id
    app_id = callback_data.application_id

    # Load application
    app = await ApplicationRepo.get(session, app_id)
    if app is None or (hasattr(app, "flow_kind") and app.flow_kind != "admission"):
        await callback.answer(ALREADY_PROCESSED, show_alert=True)
        return

    # Verify clicker is member
    voucher = await UserRepo.get(session, voucher_id)
    if voucher is None or not voucher.is_member:
        await callback.answer(ONLY_MEMBERS_VOUCH, show_alert=True)
        return

    # Cannot vouch for self
    if voucher_id == app.user_id:
        await callback.answer(CANT_VOUCH_SELF, show_alert=True)
        return

    # Optimistic lock: UPDATE WHERE status='pending' RETURNING id
    result = await session.execute(
        update(Application)
        .where(
            Application.id == app_id,
            Application.flow_kind == "admission",
            Application.status == "pending",
        )
        .values(
            status="vouched",
            vouched_by=voucher_id,
            vouched_at=datetime.now(timezone.utc),
            invite_user_id=app.user_id,
        )
        .returning(Application.id)
    )
    updated_id = result.scalar_one_or_none()
    await session.flush()

    if updated_id is None:
        await callback.answer(ALREADY_PROCESSED, show_alert=True)
        return

    # Insert vouch log
    await VouchRepo.create(
        session,
        voucher_id=voucher_id,
        vouchee_id=app.user_id,
        application_id=app_id,
    )
    await InviteOutboxRepo.create_pending(
        session,
        application_id=app_id,
        user_id=app.user_id,
        chat_id=settings.COMMUNITY_CHAT_ID,
    )

    # Delete questionnaire message from chat
    if callback.message is not None:
        try:
            await callback.bot.delete_message(
                chat_id=settings.COMMUNITY_CHAT_ID,
                message_id=callback.message.message_id,
            )
        except Exception:
            logger.warning(
                "Failed to delete questionnaire message %s",
                callback.message.message_id,
            )

    # Notify applicant; the invite itself is delivered by the outbox worker after commit.
    voucher_name = f"@{voucher.username}" if voucher.username else voucher.first_name
    try:
        await callback.bot.send_message(
            chat_id=app.user_id,
            text=VOUCHED_NOTIFICATION.format(name=html_escape(voucher_name)),
        )
    except Exception:
        logger.warning("Failed to notify user %s about vouch", app.user_id)

    await callback.answer("Готово! Спасибо за ручательство.")


@router.callback_query(ReadyCallback.filter())
async def handle_ready(
    callback: CallbackQuery,
    callback_data: ReadyCallback,
    session: AsyncSession,
) -> None:
    """Handle "Я готов" button for privacy_block retry."""
    if callback.from_user is None:
        return

    app_id = callback_data.application_id

    app = await ApplicationRepo.get(session, app_id)
    if app is None or app.status != "privacy_block":
        await callback.answer(ALREADY_PROCESSED, show_alert=True)
        return

    if callback.from_user.id != app.user_id:
        await callback.answer("Эта кнопка не для тебя.", show_alert=True)
        return

    updated = await ApplicationRepo.update_status_if(
        session,
        app_id,
        expected_from="privacy_block",
        new_status="vouched",
        invite_user_id=app.user_id,
    )
    if not updated:
        await callback.answer(ALREADY_PROCESSED, show_alert=True)
        return
    await InviteOutboxRepo.create_pending(
        session,
        application_id=app_id,
        user_id=app.user_id,
        chat_id=settings.COMMUNITY_CHAT_ID,
    )

    if callback.message is not None:
        await callback.message.edit_text("Запрос принят. Инвайт скоро придёт в личные сообщения.")
    await callback.answer()


INVITE_STATUS_FLAG = "admission.invite_status.voucher.enabled"
INVITE_UNKNOWN = (
    "Пока не могу подтвердить отправку. Попроси человека проверить личку со мной "
    "через пару минут. Если ссылки нет, напишите администратору."
)


async def _recent_invitation(session: AsyncSession, voucher_id: int, at: datetime) -> str:
    # Count all approvals before narrowing by delivery. A missing delivery must
    # never cause a different applicant to be selected.
    approvals = (
        await session.execute(
            select(
                Application.id,
                Application.user_id,
                Application.vouched_at,
                Application.invite_user_id,
            )
            .where(
                Application.flow_kind == "admission",
                Application.vouched_by == voucher_id,
                Application.vouched_at.between(at - timedelta(hours=1), at),
            )
            .limit(2)
        )
    ).all()
    if len(approvals) > 1:
        return "За последний час несколько поручительств. Уточни у администратора в личке, о каком речь."
    if not approvals:
        return INVITE_UNKNOWN
    app_id, user_id, approved, recipient = approvals[0]
    if recipient != user_id or user_id == voucher_id:
        return INVITE_UNKNOWN
    deliveries = (
        await session.execute(
            select(InviteOutbox.status, InviteOutbox.sent_at)
            .join(VouchLog, VouchLog.application_id == InviteOutbox.application_id)
            .where(
                VouchLog.voucher_id == voucher_id,
                VouchLog.vouchee_id == user_id,
                VouchLog.application_id == app_id,
                VouchLog.created_at <= at,
                InviteOutbox.chat_id == settings.COMMUNITY_CHAT_ID,
                InviteOutbox.user_id == user_id,
                InviteOutbox.created_at <= at,
            )
            .limit(2)
        )
    ).all()
    if len(deliveries) != 1:
        return INVITE_UNKNOWN
    status, sent_at = deliveries[0]
    if status == "failed" and sent_at is None:
        # No failed_at exists. Only report the current state, never a historical failure time.
        return "Сейчас в журнале ошибка отправки. Подтвердить отправку приглашения не получилось. Напиши администратору."
    if status != "sent" or not sent_at or not approved <= sent_at <= at:
        return INVITE_UNKNOWN
    seconds = round((sent_at - approved).total_seconds())
    when = f"через {seconds} с после одобрения" if seconds else "сразу после одобрения"
    return (
        f"По твоему последнему поручительству я отправил приглашение в личку {when}. "
        "Попроси человека открыть чат со мной и нажать на ссылку, чтобы вступить."
    )


@router.message(Command("invite_status"), PrivateChatFilter())
async def invite_status(message: Message, session: AsyncSession) -> None:
    sender = message.from_user
    if (
        not sender
        or sender.is_bot
        or message.chat.type != "private"
        or message.chat.id != sender.id
    ):
        return
    if not await FeatureFlagRepo.get(
        session, INVITE_STATUS_FLAG, scope_type="user", scope_id=str(sender.id)
    ):
        return
    voucher = await UserRepo.get(session, sender.id)
    if voucher and voucher.is_member:
        await message.answer(await _recent_invitation(session, sender.id, message.date))
