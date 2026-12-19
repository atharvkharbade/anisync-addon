import logging

from app.factory import create_app
from app.lib.log import setup_logging

setup_logging()

for name in ("httpx", "httpcore"):
    logging.getLogger(name).setLevel(logging.WARNING)

app = create_app()

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        app,
        host="0.0.0.0",
        port=5000,
        limit_max_requests=5000,
        limit_max_requests_jitter=500,
    )
