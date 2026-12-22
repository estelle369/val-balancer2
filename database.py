import os
import ssl
import pymysql
from dotenv import load_dotenv
from config import TIER_SCORES

load_dotenv(override=True)

# --- [DB 연결 설정] ---
DB_HOST = os.getenv("DB_HOST")
DB_USER = os.getenv("DB_USER")
DB_PASSWORD = os.getenv("DB_PASSWORD")
DB_NAME = os.getenv("DB_NAME", "test")
DB_PORT = int(os.getenv("DB_PORT", 4000))
DB_SSL = os.getenv("DB_SSL", "true").strip().lower() in ("1", "true", "yes", "on")


def _build_ssl_config():
    """TiDB Cloud 등 SSL 필수 DB용 PyMySQL SSL 설정을 반환합니다."""
    if not DB_SSL:
        return None
    ca_path = (os.getenv("DB_SSL_CA") or "").strip()
    if ca_path and os.path.exists(ca_path):
        return {"ca": ca_path}
    # PyMySQL SSL 활성화 (CA 미지정 시 빈 dict 또는 기본 SSLContext 사용)
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


def get_db_connection():
    """TiDB / MySQL 호환 데이터베이스 연결 객체를 반환합니다."""
    if not DB_HOST or not DB_USER or not DB_NAME:
        raise ValueError("DB_HOST, DB_USER, DB_NAME 환경변수를 확인해 주세요.")

    connect_kwargs = {
        "host": DB_HOST,
        "user": DB_USER,
        "password": DB_PASSWORD,
        "database": DB_NAME,
        "port": DB_PORT,
        "charset": "utf8mb4",
        "cursorclass": pymysql.cursors.DictCursor,
        "autocommit": False,
        "connect_timeout": 10,
    }
    ssl_config = _build_ssl_config()
    if ssl_config is not None:
        connect_kwargs["ssl"] = ssl_config
    return pymysql.connect(**connect_kwargs)


def ping_db() -> bool:
    """유휴 연결 유지 및 DB 응답 확인용 SELECT 1 핑을 실행합니다."""
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute("SELECT 1")
            cursor.fetchone()
        return True
    except Exception as e:
        print(f"⚠️ DB 핑 실패: {e}")
        return False
    finally:
        if conn is not None:
            conn.close()


def init_db():
    """앱 시작 시 members 및 guild_settings 테이블이 없으면 생성합니다."""
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute("""
                CREATE TABLE IF NOT EXISTS members (
                    guild_id BIGINT NOT NULL,
                    user_id VARCHAR(255) NOT NULL,
                    riot_id VARCHAR(255) NOT NULL,
                    tier VARCHAR(50) NOT NULL,
                    score INT NOT NULL,
                    PRIMARY KEY (guild_id, user_id)
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)

            cursor.execute("""
                CREATE TABLE IF NOT EXISTS guild_settings (
                    guild_id BIGINT PRIMARY KEY,
                    target_channel_id BIGINT NULL,
                    result_channel_id BIGINT NULL,
                    a_team_voice_id BIGINT NULL,
                    b_team_voice_id BIGINT NULL
                ) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4;
            """)
        conn.commit()
        print("✅ 데이터베이스(members, guild_settings 테이블) 초기화 완료!")
    except Exception as e:
        if conn is not None:
            conn.rollback()
        print(f"❌ 데이터베이스 초기화 실패: {e}")
    finally:
        if conn is not None:
            conn.close()


def load_members(guild_id: int):
    """특정 서버(guild_id)에 등록된 유저 정보를 불러와 딕셔너리 형태로 반환합니다."""
    members = {}
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT user_id, riot_id, tier, score FROM members WHERE guild_id = %s",
                (guild_id,),
            )
            rows = cursor.fetchall()
            for row in rows:
                members[str(row["user_id"])] = {
                    "riot_id": row["riot_id"],
                    "tier": row["tier"],
                    "score": row["score"],
                }
    except Exception as e:
        print(f"⚠️ 회원 목록 불러오기 실패: {e}")
    finally:
        if conn is not None:
            conn.close()
    return members


def add_or_update_member(guild_id: int, user_id: str, riot_id: str, tier: str):
    """특정 서버의 유저 정보를 등록 또는 수정하고 해당 티어의 점수를 반환합니다."""
    score = TIER_SCORES.get(tier, 0)
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO members (guild_id, user_id, riot_id, tier, score)
                VALUES (%s, %s, %s, %s, %s)
                ON DUPLICATE KEY UPDATE
                    riot_id = VALUES(riot_id),
                    tier = VALUES(tier),
                    score = VALUES(score)
                """,
                (guild_id, user_id, riot_id, tier, score),
            )
        conn.commit()
    except Exception as e:
        if conn is not None:
            conn.rollback()
        print(f"⚠️ 회원 등록/수정 실패: {e}")
    finally:
        if conn is not None:
            conn.close()
    return score


def delete_member(guild_id: int, user_id: str) -> bool:
    """특정 서버의 유저 정보를 DB에서 삭제합니다. 성공 시 True 반환"""
    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "DELETE FROM members WHERE guild_id = %s AND user_id = %s",
                (guild_id, user_id),
            )
            affected_rows = cursor.rowcount
        conn.commit()
        return affected_rows > 0
    except Exception as e:
        if conn is not None:
            conn.rollback()
        print(f"⚠️ 회원 삭제 실패: {e}")
        return False
    finally:
        if conn is not None:
            conn.close()


# --- [서버 채널 설정 관련 DB 함수] ---

def save_guild_setting(guild_id: int, column_name: str, value: int) -> bool:
    """특정 서버의 채널 설정을 저장하고 성공 여부를 반환합니다."""
    allowed_columns = [
        "target_channel_id",
        "result_channel_id",
        "a_team_voice_id",
        "b_team_voice_id",
    ]
    if column_name not in allowed_columns:
        print(f"⚠️ 허용되지 않는 설정 컬럼: {column_name}")
        return False

    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                f"""
                INSERT INTO guild_settings (guild_id, {column_name})
                VALUES (%s, %s)
                ON DUPLICATE KEY UPDATE {column_name} = VALUES({column_name});
                """,
                (guild_id, value),
            )
        conn.commit()
        return True
    except Exception as e:
        if conn is not None:
            conn.rollback()
        print(f"⚠️ 서버 설정 저장 실패 ({column_name}): {e}")
        return False
    finally:
        if conn is not None:
            conn.close()


def load_all_guild_settings():
    """모든 서버의 채널 설정 정보를 불러와 4개의 딕셔너리로 반환합니다."""
    target_channels = {}
    result_channels = {}
    a_team_voice_channels = {}
    b_team_voice_channels = {}

    conn = None
    try:
        conn = get_db_connection()
        with conn.cursor() as cursor:
            cursor.execute(
                "SELECT guild_id, target_channel_id, result_channel_id, a_team_voice_id, b_team_voice_id FROM guild_settings"
            )
            rows = cursor.fetchall()
            for row in rows:
                g_id = int(row["guild_id"])
                if row["target_channel_id"]:
                    target_channels[g_id] = int(row["target_channel_id"])
                if row["result_channel_id"]:
                    result_channels[g_id] = int(row["result_channel_id"])
                if row["a_team_voice_id"]:
                    a_team_voice_channels[g_id] = int(row["a_team_voice_id"])
                if row["b_team_voice_id"]:
                    b_team_voice_channels[g_id] = int(row["b_team_voice_id"])
    except Exception as e:
        print(f"⚠️ 서버 설정 불러오기 실패: {e}")
    finally:
        if conn is not None:
            conn.close()

    return (
        target_channels,
        result_channels,
        a_team_voice_channels,
        b_team_voice_channels,
    )