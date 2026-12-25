"""Run the MCP server over stdio, for a local MCP client (e.g. Claude Desktop):

    cd backend && uv run python -m tomato.mcp_server

Client config:  {"command": "uv", "args": ["run", "--directory", "<repo>/backend", "python", "-m", "tomato.mcp_server"]}
stdout carries the protocol, so nothing else may print there.
"""

from tomato.mcp_server.server import build_server
from tomato.shared.config import get_settings
from tomato.shared.db import create_engine, create_sessionmaker


def main() -> None:
    sessionmaker = create_sessionmaker(create_engine(get_settings().database_url))
    build_server(lambda: sessionmaker).run("stdio")


if __name__ == "__main__":
    main()
