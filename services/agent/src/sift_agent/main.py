"""ASGI entry point: `uvicorn sift_agent.main:app` (used by `make agent-dev` with --reload).

Production runs `python -m sift_agent serve`, which sets the uvicorn options it relies on.
"""

from .app import create_app_from_env

app = create_app_from_env()
