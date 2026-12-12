import aiosqlite

DB_NAME = "sniper_system.db"

async def init_db():
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            CREATE TABLE IF NOT EXISTS users (
                user_id INTEGER PRIMARY KEY,
                username TEXT,
                is_authorized BOOLEAN DEFAULT 0,
                registered_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                owner_id INTEGER,
                phone TEXT,
                session_string TEXT UNIQUE,
                is_active BOOLEAN DEFAULT 1
            )
        """)
        await db.execute("""
            CREATE TABLE IF NOT EXISTS targets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER,
                account_id INTEGER DEFAULT NULL,
                target_username TEXT,
                mode TEXT, -- 'profile', 'channel', 'notify_only'
                channel_id INTEGER DEFAULT NULL,
                status TEXT DEFAULT 'monitoring', -- 'monitoring', 'claimed', 'notified', 'stopped'
                error_info TEXT DEFAULT NULL
            )
        """)
        await db.commit()

async def get_user(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM users WHERE user_id = ?", (user_id,)) as cursor:
            return await cursor.fetchone()

async def add_or_update_user(user_id: int, username: str, is_authorized: bool = False):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            INSERT INTO users (user_id, username, is_authorized) VALUES (?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET username = excluded.username
        """, (user_id, username, int(is_authorized)))
        await db.commit()

async def authorize_user(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("UPDATE users SET is_authorized = 1 WHERE user_id = ?", (user_id,))
        await db.commit()

async def get_all_users_count():
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT COUNT(*) FROM users") as cursor:
            res = await cursor.fetchone()
            return res[0] if res else 0

async def get_authorized_users_count():
    async with aiosqlite.connect(DB_NAME) as db:
        async with db.execute("SELECT COUNT(*) FROM users WHERE is_authorized = 1") as cursor:
            res = await cursor.fetchone()
            return res[0] if res else 0

async def save_account(owner_id: int, phone: str, session_str: str):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute(
            "INSERT INTO accounts (owner_id, phone, session_string) VALUES (?, ?, ?)",
            (owner_id, phone, session_str)
        )
        await db.commit()

async def get_all_active_accounts():
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM accounts WHERE is_active = 1") as cursor:
            return await cursor.fetchall()

async def get_user_accounts(owner_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("SELECT * FROM accounts WHERE owner_id = ?", (owner_id,)) as cursor:
            return await cursor.fetchall()

async def delete_account(account_id: int, owner_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("DELETE FROM accounts WHERE id = ? AND owner_id = ?", (account_id, owner_id))
        await db.execute("DELETE FROM targets WHERE account_id = ?", (account_id,))
        await db.commit()

async def add_target(user_id: int, account_id: int, username: str, mode: str, channel_id: int = None):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            INSERT INTO targets (user_id, account_id, target_username, mode, channel_id, status)
            VALUES (?, ?, ?, ?, ?, 'monitoring')
        """, (user_id, account_id, username.lower(), mode, channel_id))
        await db.commit()

async def get_active_targets():
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT t.*, a.session_string, a.phone 
            FROM targets t
            LEFT JOIN accounts a ON t.account_id = a.id
            WHERE t.status = 'monitoring'
        """) as cursor:
            return await cursor.fetchall()

async def get_user_targets(user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        db.row_factory = aiosqlite.Row
        async with db.execute("""
            SELECT t.*, a.phone 
            FROM targets t
            LEFT JOIN accounts a ON t.account_id = a.id
            WHERE t.user_id = ?
            ORDER BY t.id DESC
        """, (user_id,)) as cursor:
            return await cursor.fetchall()

async def delete_target(target_id: int, user_id: int):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("DELETE FROM targets WHERE id = ? AND user_id = ?", (target_id, user_id))
        await db.commit()

async def update_target_status(target_id: int, status: str, error_info: str = None):
    async with aiosqlite.connect(DB_NAME) as db:
        await db.execute("""
            UPDATE targets 
            SET status = ?, error_info = ?
            WHERE id = ?
        """, (status, error_info, target_id))
        await db.commit()
