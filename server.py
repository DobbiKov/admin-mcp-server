import asyncio
import logging
import os
from contextlib import asynccontextmanager
from pathlib import Path

import uvicorn
from fastapi import FastAPI
from fastapi.responses import RedirectResponse
from fastmcp import FastMCP

from admin_api import make_admin_app
from notifier import ToolListNotifier
from reloader import ToolReloader
from store import Store
from view_factory import register_views

HERE = Path(__file__).parent
# DATA_DIR holds everything that must survive a redeploy (database, logs): mount it as a volume.
DATA_DIR = Path(os.environ.get("DATA_DIR", HERE))
DATA_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - %(levelname)s - %(message)s",
    handlers=[logging.FileHandler(DATA_DIR / "api_calls.log", encoding="utf-8"), logging.StreamHandler()],
)
logger = logging.getLogger(__name__)

DB_FILE = DATA_DIR / "tools.db"
SEED_FILE = HERE / "tools.json"  # only used to seed an empty database


def build_app(db_file: Path = DB_FILE) -> FastAPI:
    store = Store(db_file)
    store.import_json_if_empty(SEED_FILE)

    mcp = FastMCP(
        name="MonServeurMCP",
        instructions="Description du rôle de ce serveur pour le LLM client.",
    )
    logger.info("Views served: %s", register_views(mcp))  # MCP Apps pages, see view_factory.py
    notifier = ToolListNotifier(mcp)
    mcp.add_middleware(notifier)
    reloader = ToolReloader(mcp, store.export_config, on_change=notifier.notify)
    logger.info("Initial load: %s", reloader.reload())

    mcp_app = mcp.http_app(path="/mcp", transport="streamable-http")

    @asynccontextmanager
    async def lifespan(app):
        notifier.bind_loop(asyncio.get_running_loop())  # admin edits can notify before any MCP request
        async with mcp_app.lifespan(app):
            yield

    app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)

    # The MCP app is mounted at "/" and would 404 these before Starlette's slash redirect applies.
    @app.get("/", include_in_schema=False)
    @app.get("/admin", include_in_schema=False)
    def to_admin():
        return RedirectResponse("/admin/")

    app.mount("/admin", make_admin_app(store, reloader))  # /admin/api/..., docs at /admin/docs
    app.mount("/", mcp_app)  # /mcp
    return app


if __name__ == "__main__":
    uvicorn.run(build_app(), host=os.environ.get("HOST", "0.0.0.0"), port=int(os.environ.get("PORT", "4000")))
