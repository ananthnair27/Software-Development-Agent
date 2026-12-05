"""Entry point: python -m shortener.server"""

from __future__ import annotations

import logging
from http.server import ThreadingHTTPServer
from typing import Optional

from .api import Api, make_handler
from .config import Settings
from .service import LinkService
from .storage import LinkRepository


def create_server(settings: Optional[Settings] = None) -> ThreadingHTTPServer:
    settings = settings or Settings.from_env()
    repo = LinkRepository(settings.db_path)
    api = Api(LinkService(repo, settings), settings)
    server = ThreadingHTTPServer((settings.host, settings.port), make_handler(api))
    server.daemon_threads = True
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    settings = Settings.from_env()
    server = create_server(settings)
    logging.info("listening on %s", settings.base_url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
