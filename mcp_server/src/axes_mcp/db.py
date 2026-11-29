"""SQLAlchemy session against the shared RDS."""

from axes_mcp.config import mcp_settings
from common.db import Database

_db = Database(
    mcp_settings.database_url,
    pool_size=mcp_settings.SQLALCHEMY_POOL_SIZE,
    max_overflow=mcp_settings.SQLALCHEMY_MAX_OVERFLOW,
    echo=mcp_settings.DB_ECHO_LOG,
)

session_scope = _db.session_scope
