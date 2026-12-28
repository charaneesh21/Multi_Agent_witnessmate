"""Starts the Research service:   python -m research_service"""

import uvicorn

from research_service.app import HOST, PORT, create_app

if __name__ == "__main__":
    uvicorn.run(create_app(), host=HOST, port=PORT)
