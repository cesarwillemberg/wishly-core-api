import os

import uvicorn

from app.local_env import load_local_env


def main() -> None:
    load_local_env()
    uvicorn.run(
        "app.main:app",
        host=os.environ.get("HOST", "0.0.0.0"),
        port=int(os.environ.get("PORT", "47231")),
        reload=False,
    )


if __name__ == "__main__":
    main()
