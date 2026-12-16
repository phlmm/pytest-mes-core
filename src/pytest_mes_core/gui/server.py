import uvicorn
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from pytest_mes_core.gui.routers import runner, telemetry

app = FastAPI(title="pytest-mes-core GUI Server", version="0.1.0")

app.add_middleware(
    CORSMiddleware,
    # Only the local Vite dev UI; the API has no auth, so it must not be reachable from other origins.
    allow_origins=["http://localhost:5173", "http://127.0.0.1:5173"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(runner.router)
app.include_router(telemetry.router)

@app.get("/api/health")
def health_check():
    return {"status": "ok"}

def main():
    """CLI entrypoint for running the GUI server."""
    uvicorn.run("pytest_mes_core.gui.server:app", host="127.0.0.1", port=8000, reload=False)

if __name__ == "__main__":
    main()
