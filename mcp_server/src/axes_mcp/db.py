"""SQLAlchemy session against the shared RDS."""

from axes_mcp.config import mcp_settings
from common.db import Database

session_scope = Database(mcp_settings.database_url, pool_size=5, max_overflow=5).session_scope
