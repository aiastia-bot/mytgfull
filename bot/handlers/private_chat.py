import asyncio
import logging

from aiogram import Router, F
from aiogram.exceptions import TelegramAPIError
from aiogram.filters import CommandStart
from aiogram.types import (
    Message,
    MessageOriginChannel,
    MessageOriginChat,
    MessageOriginHiddenUser,
    MessageOriginUser,
    ReplyParameters,
)
from aiogram.utils.formatting import Text, TextLink, sizeof
from bot.config import config
from bot.database import (
    ensure_user,
    is_takeover,
    save_message,
    update_message_admin_id,
    get_last_admin_msg_id,
    is_user_unlocked,
    get_user_total_donated,
    is_user_banned,
)
from bot.utils.openai_client import ask_ai
from bot.utils.sensitive_filter import check_sensitive

router = Router()
logger = logging.getLogger(__name__)

BANNED_NOTICE = "🚫 你已被封禁，无法使用本 Bot。如有疑问请联系管理员。"


def _need_donation_unlock() -> bool:
    """是否启用捐赠门槛"""
    return getattr(config, "DONATION_REQUIRED", False)


async def _user_can_use(user_id: int) -> bool:
    """用户是否可以使用 Bot（管理员或已解锁）"""
    if user_id == config.ADMIN_ID:
        return True
    if not _need_donation_unlock():
        return True
    return await is_user_unlocked(user_id)


async def _donation_block_notice(user_id: int) -> str:
    """未解锁时给用户的提示文案"""
    donated = await get_user_total_donated(user_id)
    need = int(config.DONATION_MIN_AMOUNT - donated) if donated < config.DONATION_MIN_AMOUNT else 0
    progress = f"\n\n📊 当前进度: ⭐{int(donated)} / ⭐{int(config.DONATION_MIN_AMOUNT)}"
    if need > 0:
        progress += f"（还差 ⭐{need}）"
    return (
        "🔒 <b>需要先支持一下才能使用</b>\n\n"
        f"本 Bot 需累计捐赠 ⭐{int(config.DONATION_MIN_AMOUNT)} Telegram Stars 后解锁使用。\n"
        "发送 /donate 选择金额完成支持，即可永久解锁。\n\n"
        "⚠️ 注意：本 Bot 不是解码 Bot！是私聊 Bot。\n"
        f"{progress}"
    )


async def _delete_after(msg: Message, seconds: int):
    """延迟删除消息"""
    await asyncio.sleep(seconds)
    try:
        await msg.delete()
    except TelegramAPIError:
        pass


async def _send_received_notice(message: Message):
    try:
        notice = await message.answer("📨 消息已收到~")
        asyncio.create_task(_delete_after(notice, 3))
    except TelegramAPIError:
        pass


def _forwarded_from(message: Message) -> str:
    origin = message.forward_origin
    sender = origin.sender_user if isinstance(origin, MessageOriginUser) else message.forward_from
    if sender:
        username = f" (@{sender.username})" if sender.username else ""
        return f"\n📨 转发自: {sender.first_name}{username} | ID: {sender.id}"
    if isinstance(origin, MessageOriginHiddenUser):
        return f"\n📨 转发自: {origin.sender_user_name}"
    if isinstance(origin, MessageOriginChat):
        return f"\n📨 转发自: {origin.sender_chat.title}"
    if isinstance(origin, MessageOriginChannel):
        return f"\n📨 转发自频道: {origin.chat.title}"
    if message.forward_sender_name:
        return f"\n📨 转发自: {message.forward_sender_name}"
    if message.forward_from_chat:
        return f"\n📨 转发自频道: {message.forward_from_chat.title}"
    if message.forward_date:
        return "\n📨 转发消息"
    return ""


def _with_body(header: Text, body: str, limit: int) -> Text:
    header_text, _ = header.render()
    remaining = max(0, limit - sizeof(header_text))
    body = body.encode("utf-16-le")[: remaining * 2].decode("utf-16-le", errors="ignore")
    return Text(header, body)


def _reply_to(message_id: int | None) -> ReplyParameters | None:
    if message_id is None:
        return None
    return ReplyParameters(message_id=message_id, allow_sending_without_reply=True)


async def _send_media_to_admin(message: Message, header: Text, reply_to: ReplyParameters | None) -> Message:
    bot = message.bot
    admin_id = config.ADMIN_ID

    if message.sticker or message.video_note:
        if message.sticker:
            media = await bot.send_sticker(admin_id, message.sticker.file_id, reply_parameters=reply_to)
            label = f"贴纸: {message.sticker.emoji or '🎭'}"
        else:
            media = await bot.send_video_note(admin_id, message.video_note.file_id, reply_parameters=reply_to)
            label = "视频笔记"

        try:
            await bot.send_message(
                admin_id,
                **Text(header, f"\n\n💬 {label}").as_kwargs(),
                reply_parameters=_reply_to(media.message_id),
            )
        except TelegramAPIError as exc:
            logger.warning("管理员媒体说明发送失败（管理员消息 %s，%s）", media.message_id, type(exc).__name__)
        return media

    if message.photo:
        send_media, file_id, label = bot.send_photo, message.photo[-1].file_id, "图片"
    elif message.video:
        send_media, file_id, label = bot.send_video, message.video.file_id, "视频"
    elif message.animation:
        send_media, file_id, label = bot.send_animation, message.animation.file_id, "动图"
    elif message.document:
        send_media, file_id = bot.send_document, message.document.file_id
        label = f"文件: {message.document.file_name or '未知'}"
    elif message.voice:
        send_media, file_id, label = bot.send_voice, message.voice.file_id, "语音消息"
    elif message.audio:
        send_media, file_id = bot.send_audio, message.audio.file_id
        label = f"音频: {message.audio.file_name or '未知'}"
    else:
        raise ValueError(f"不支持的媒体类型: {message.content_type}")

    caption = f"\n\n💬 {label}"
    if message.caption:
        caption += f"\n{message.caption}"
    return await send_media(
        admin_id,
        file_id,
        **_with_body(header, caption, 1024).as_kwargs(text_key="caption", entities_key="caption_entities"),
        reply_parameters=reply_to,
    )


@router.message(CommandStart())
async def cmd_start(message: Message):
    """处理 /start 命令"""
    user = message.from_user
    if user is None:
        return
    if user.id != config.ADMIN_ID and await is_user_banned(user.id):
        await message.answer(BANNED_NOTICE)
        return

    await ensure_user(user.id, user.username, user.first_name, user.last_name)

    if await _user_can_use(user.id):
        await message.answer(
            f"👋 你好 {user.first_name or '朋友'}！\n\n"
            "我是主人的私人助理 Bot。\n"
            "你可以直接给我发消息，我会尽力帮助你。\n\n"
            "📌 可用命令：\n"
            "/donate - 支持我们 ❤️",
            parse_mode=None,
        )
        return

    await message.answer(await _donation_block_notice(user.id), parse_mode="HTML")


@router.message(
    F.chat.type == "private",
    ~F.text.startswith("/"),
    F.text | F.photo | F.document | F.sticker | F.voice | F.video | F.animation | F.video_note | F.audio,
)
async def handle_user_message(message: Message):
    """处理用户发来的消息（非命令）"""
    user = message.from_user
    if user is None or user.id == config.ADMIN_ID:
        return

    if await is_user_banned(user.id):
        await message.answer(BANNED_NOTICE)
        return

    await ensure_user(user.id, user.username, user.first_name, user.last_name)
    is_locked = not await _user_can_use(user.id)
    takeover = not is_locked and await is_takeover(user.id)

    if is_locked:
        mode_label = "🔒 [未捐赠]"
    elif takeover:
        mode_label = "🔴 [人工接管中]"
    else:
        mode_label = "🤖 [AI 自动回复]"

    username = f" (@{user.username})" if user.username else ""
    header = Text(
        f"{mode_label}\n👤 用户: {user.first_name or '未知'}{username} | ID: ",
        TextLink(str(user.id), url=f"tg://user?id={user.id}"),
        _forwarded_from(message),
    )
    content = message.text or message.caption or "[非文本消息]"
    last_admin_msg_id = await get_last_admin_msg_id(user.id)
    reply_to = _reply_to(last_admin_msg_id)

    # 用户可能在准备转发期间被管理员封禁。
    if await is_user_banned(user.id):
        await message.answer(BANNED_NOTICE)
        return

    admin_msg_id = None
    try:
        if message.text:
            admin_msg = await message.bot.send_message(
                config.ADMIN_ID,
                **_with_body(header, f"\n\n💬 {content}", 4096).as_kwargs(),
                reply_parameters=reply_to,
            )
        else:
            admin_msg = await _send_media_to_admin(message, header, reply_to)
        admin_msg_id = admin_msg.message_id
    except TelegramAPIError as exc:
        logger.warning("转发用户消息失败（用户 %s，消息 %s，%s）", user.id, message.message_id, type(exc).__name__)

    if is_locked:
        if admin_msg_id is not None:
            await save_message(user.id, "in", content, admin_msg_id=admin_msg_id)
        await _send_received_notice(message)
        await message.answer(await _donation_block_notice(user.id), parse_mode="HTML")
        return

    # 转发后立即保存映射，管理员可在 AI 生成期间回复或封禁。
    input_message_id = await save_message(user.id, "in", content, admin_msg_id=admin_msg_id)
    await _send_received_notice(message)

    if takeover:
        return

    if await is_user_banned(user.id):
        return

    is_sensitive, sensitive_reply = check_sensitive(content)
    if is_sensitive:
        await message.answer(sensitive_reply, parse_mode=None)
        try:
            await message.bot.send_message(
                config.ADMIN_ID,
                f"⚠️ [敏感词拦截] {user.first_name or '未知'} 的消息触发敏感词过滤\n\n"
                f"💬 {content}\n\n"
                f"🤖 已自动回复: {sensitive_reply}",
                parse_mode=None,
            )
        except TelegramAPIError:
            pass
        return

    ai_content = content
    if message.sticker:
        emoji = message.sticker.emoji or "🎭"
        ai_content = f"[用户发送了一个表情包 {emoji}，请根据 emoji 自然地回应，简短友好]"
    elif not message.text:
        ai_content = "[用户发送了一条媒体消息，你无法查看，请告知用户你目前无法查看媒体内容，建议用文字描述]"

    try:
        await message.bot.send_chat_action(user.id, "typing")
    except TelegramAPIError:
        pass

    ai_reply = await ask_ai(user.id, ai_content, before_message_id=input_message_id)
    if await is_user_banned(user.id):
        return

    reply_message_id = await save_message(user.id, "out_ai", ai_reply)
    await message.answer(ai_reply, parse_mode=None)

    try:
        ai_admin_msg = await message.bot.send_message(
            config.ADMIN_ID,
            f"🤖 [AI 回复给 {user.first_name}]\n\n{ai_reply}",
            parse_mode=None,
            reply_parameters=_reply_to(admin_msg_id or last_admin_msg_id),
        )
    except TelegramAPIError as exc:
        logger.warning("转发 AI 回复失败（用户 %s，%s）", user.id, type(exc).__name__)
        return

    await update_message_admin_id(reply_message_id, ai_admin_msg.message_id)
