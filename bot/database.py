import aiosqlite
import os
from datetime import datetime

DB_PATH = os.path.join(os.path.dirname(__file__), "..", "data", "bot.db")


async def get_db() -> aiosqlite.Connection:
    os.makedirs(os.path.dirname(DB_PATH), exist_ok=True)
    db = await aiosqlite.connect(DB_PATH)
    db.row_factory = aiosqlite.Row
    return db


async def init_db():
    """初始化数据库表"""
    db = await get_db()
    try:
        await db.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                first_name TEXT,
                last_name TEXT,
                first_seen TEXT DEFAULT CURRENT_TIMESTAMP,
                last_active TEXT DEFAULT CURRENT_TIMESTAMP,
                is_takeover INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                direction TEXT NOT NULL,  -- 'in' from user, 'out_ai' AI reply, 'out_admin' admin reply
                content TEXT,
                admin_msg_id INTEGER,  -- 转发给管理员的消息 ID（用于回复关联）
                created_at STRING DEFAULT CURRENT_TIMESTAMP
            );

            CREATE INDEX IF NOT EXISTS idx_messages_user_id ON messages (user_id);
            CREATE INDEX IF NOT EXISTS idx_messages_admin_msg_id
                ON messages (admin_msg_id) WHERE admin_msg_id IS NOT NULL;

            CREATE TABLE IF NOT EXISTS donations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                amount REAL NOT NULL,
                currency TEXT NOT NULL,
                telegram_charge_id TEXT,
                provider_charge_id TEXT,
                created_at STRING DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT
            );
        """
        )
        # 迁移：为 users 表补充 unlock 相关字段（已存在则跳过）
        await _ensure_column(db, "users", "is_unlocked", "INTEGER DEFAULT 0")
        await _ensure_column(db, "users", "unlocked_at", "TEXT")
        await _ensure_column(db, "users", "manual_unlock", "INTEGER DEFAULT 0")
        await _ensure_column(db, "users", "is_banned", "INTEGER DEFAULT 0")
        await _ensure_column(db, "users", "banned_at", "TEXT")
        await db.commit()
    finally:
        await db.close()


async def _ensure_column(db: aiosqlite.Connection, table: str, column: str, definition: str):
    """如果某列不存在则添加（轻量迁移）"""
    cursor = await db.execute(f"PRAGMA table_info({table})")
    cols = await cursor.fetchall()
    if not any(c[1] == column for c in cols):
        await db.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


async def ensure_user(user_id: int, username: str = None, first_name: str = None, last_name: str = None):
    """确保用户存在于数据库"""
    db = await get_db()
    try:
        now = datetime.now().isoformat()
        await db.execute(
            """INSERT INTO users (user_id, username, first_name, last_name, first_seen, last_active)
               VALUES (?, ?, ?, ?, ?, ?)
               ON CONFLICT(user_id) DO UPDATE SET
                   username = COALESCE(excluded.username, users.username),
                   first_name = COALESCE(excluded.first_name, users.first_name),
                   last_name = COALESCE(excluded.last_name, users.last_name),
                   first_seen = COALESCE(users.first_seen, excluded.first_seen),
                   last_active = excluded.last_active""",
            (user_id, username, first_name, last_name, now, now),
        )
        await db.commit()
    finally:
        await db.close()


async def is_takeover(user_id: int) -> bool:
    """检查用户对话是否被管理员接管"""
    db = await get_db()
    try:
        cursor = await db.execute("SELECT is_takeover FROM users WHERE user_id = ?", (user_id,))
        row = await cursor.fetchone()
        return row is not None and row[0] == 1
    finally:
        await db.close()


async def set_takeover(user_id: int, takeover: bool):
    """设置/取消接管"""
    db = await get_db()
    try:
        await db.execute("UPDATE users SET is_takeover = ? WHERE user_id = ?", (1 if takeover else 0, user_id))
        await db.commit()
    finally:
        await db.close()


async def save_message(user_id: int, direction: str, content: str, admin_msg_id: int | None = None) -> int:
    """保存消息记录并返回其数据库 ID。"""
    db = await get_db()
    try:
        cursor = await db.execute(
            "INSERT INTO messages (user_id, direction, content, admin_msg_id) VALUES (?, ?, ?, ?)",
            (user_id, direction, content, admin_msg_id),
        )
        await db.commit()
        return cursor.lastrowid
    finally:
        await db.close()


async def get_user_history(user_id: int, limit: int = 20) -> list:
    """获取用户对话历史"""
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT direction, content, created_at FROM messages WHERE user_id = ? ORDER BY id DESC LIMIT ?",
            (user_id, limit),
        )
        rows = await cursor.fetchall()
        return list(reversed(rows))
    finally:
        await db.close()


async def get_chat_history_for_ai(user_id: int, max_rounds: int, *, before_message_id: int) -> list:
    """获取用于 AI 的对话历史（OpenAI 格式）"""
    limit = max_rounds * 2  # 每轮一问一答
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT direction, content FROM messages WHERE user_id = ? AND id < ? ORDER BY id DESC LIMIT ?",
            (user_id, before_message_id, limit),
        )
        rows = await cursor.fetchall()

        messages = []
        for row in reversed(rows):
            direction = row[0]
            content = row[1]
            if direction == "in":
                messages.append({"role": "user", "content": content})
            elif direction in ("out_ai", "out_admin"):
                messages.append({"role": "assistant", "content": content})

        return messages
    finally:
        await db.close()


async def get_all_users() -> list:
    """获取所有用户列表"""
    db = await get_db()
    try:
        cursor = await db.execute(
            """SELECT user_id, username, first_name, last_name, first_seen, last_active, is_takeover, is_banned
               FROM users ORDER BY last_active DESC"""
        )
        return await cursor.fetchall()
    finally:
        await db.close()


async def get_stats() -> dict:
    """获取统计数据"""
    db = await get_db()
    try:
        cursor = await db.execute("SELECT COUNT(*) FROM users")
        user_count = (await cursor.fetchone())[0]

        cursor = await db.execute("SELECT COUNT(*) FROM messages")
        msg_count = (await cursor.fetchone())[0]

        cursor = await db.execute("SELECT COALESCE(SUM(amount), 0) FROM donations")
        total_donated = (await cursor.fetchone())[0]

        cursor = await db.execute("SELECT COUNT(*) FROM donations")
        donation_count = (await cursor.fetchone())[0]

        return {
            "user_count": user_count,
            "msg_count": msg_count,
            "total_donated": total_donated,
            "donation_count": donation_count,
        }
    finally:
        await db.close()


async def save_donation(user_id: int, amount: float, currency: str, telegram_charge_id: str, provider_charge_id: str):
    """保存捐赠记录"""
    db = await get_db()
    try:
        await db.execute(
            "INSERT INTO donations (user_id, amount, currency, telegram_charge_id, provider_charge_id) VALUES (?, ?, ?, ?, ?)",
            (user_id, amount, currency, telegram_charge_id, provider_charge_id),
        )
        await db.commit()
    finally:
        await db.close()


async def get_user_total_donated(user_id: int) -> float:
    """获取用户累计捐赠金额（Stars）"""
    db = await get_db()
    try:
        cursor = await db.execute("SELECT COALESCE(SUM(amount), 0) FROM donations WHERE user_id = ?", (user_id,))
        row = await cursor.fetchone()
        return float(row[0]) if row else 0.0
    finally:
        await db.close()


async def is_user_unlocked(user_id: int) -> bool:
    """用户是否已解锁（已捐赠达标，或被管理员手动解锁）"""
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT is_unlocked, manual_unlock FROM users WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        if not row:
            return False
        return row[0] == 1 or row[1] == 1
    finally:
        await db.close()


async def is_user_banned(user_id: int) -> bool:
    """用户是否被封禁"""
    db = await get_db()
    try:
        cursor = await db.execute("SELECT is_banned FROM users WHERE user_id = ?", (user_id,))
        row = await cursor.fetchone()
        return row is not None and row[0] == 1
    finally:
        await db.close()


async def set_user_banned(user_id: int, banned: bool) -> bool:
    """封禁或解封用户，返回是否已写入状态。"""
    db = await get_db()
    try:
        if banned:
            cursor = await db.execute(
                """INSERT INTO users (user_id, is_banned, banned_at, first_seen, last_active)
                   VALUES (?, 1, ?, NULL, NULL)
                   ON CONFLICT(user_id) DO UPDATE SET is_banned = 1, banned_at = excluded.banned_at""",
                (user_id, datetime.now().isoformat()),
            )
        else:
            cursor = await db.execute(
                "UPDATE users SET is_banned = 0, banned_at = NULL WHERE user_id = ?", (user_id,),
            )
        await db.commit()
        return cursor.rowcount > 0
    finally:
        await db.close()


async def refresh_unlock_status(user_id: int) -> bool:
    """根据累计捐赠重新计算解锁状态；返回是否（新）解锁"""
    from bot.config import config
    total = await get_user_total_donated(user_id)
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT is_unlocked FROM users WHERE user_id = ?", (user_id,)
        )
        row = await cursor.fetchone()
        was_unlocked = row is not None and row[0] == 1

        if total >= config.DONATION_MIN_AMOUNT:
            if not was_unlocked:
                await db.execute(
                    "UPDATE users SET is_unlocked = 1, unlocked_at = ? WHERE user_id = ?",
                    (datetime.now().isoformat(), user_id),
                )
                await db.commit()
                return True
            return False
        return False
    finally:
        await db.close()


async def set_manual_unlock(user_id: int, unlocked: bool):
    """管理员手动解锁/锁定（不依赖捐赠金额）"""
    db = await get_db()
    try:
        await db.execute(
            "UPDATE users SET manual_unlock = ? WHERE user_id = ?",
            (1 if unlocked else 0, user_id),
        )
        await db.commit()
    finally:
        await db.close()


async def get_last_admin_msg_id(user_id: int) -> int | None:
    """获取某用户最近一条转发给管理员的消息的 admin_msg_id（用于线程链接）"""
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT admin_msg_id FROM messages WHERE user_id = ? AND admin_msg_id IS NOT NULL ORDER BY id DESC LIMIT 1",
            (user_id,),
        )
        row = await cursor.fetchone()
        return row[0] if row else None
    finally:
        await db.close()


async def get_admin_msg_user_id(admin_msg_id: int) -> int:
    """通过管理员消息 ID 查找对应用户 ID（支持所有消息类型）"""
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT user_id FROM messages WHERE admin_msg_id = ? ORDER BY id DESC LIMIT 1",
            (admin_msg_id,),
        )
        row = await cursor.fetchone()
        return row[0] if row else None
    finally:
        await db.close()


async def get_last_active_user(admin_id: int) -> int | None:
    """获取管理员最近交流的用户 ID（最后一个发来消息的用户）"""
    db = await get_db()
    try:
        cursor = await db.execute(
            "SELECT user_id FROM messages WHERE user_id != ? ORDER BY id DESC LIMIT 1",
            (admin_id,),
        )
        row = await cursor.fetchone()
        return row[0] if row else None
    finally:
        await db.close()


async def update_message_admin_id(message_id: int, admin_msg_id: int):
    """将管理员消息关联到对应的对话记录。"""
    db = await get_db()
    try:
        await db.execute(
            "UPDATE messages SET admin_msg_id = ? WHERE id = ?",
            (admin_msg_id, message_id),
        )
        await db.commit()
    finally:
        await db.close()


async def get_system_prompt() -> str:
    """获取当前 AI 系统提示词"""
    from bot.config import config

    db = await get_db()
    try:
        cursor = await db.execute("SELECT value FROM settings WHERE key = 'system_prompt'")
        row = await cursor.fetchone()
        if row:
            return row[0]
        return config.AI_SYSTEM_PROMPT
    finally:
        await db.close()


async def set_system_prompt(prompt: str):
    """设置 AI 系统提示词"""
    db = await get_db()
    try:
        await db.execute(
            "INSERT INTO settings (key, value) VALUES ('system_prompt', ?) ON CONFLICT(key) DO UPDATE SET value = ?",
            (prompt, prompt),
        )
        await db.commit()
    finally:
        await db.close()
