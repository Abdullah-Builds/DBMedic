from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from src.dbmedic.api.routes import router as api_router

app = FastAPI(
    title="DBMedic",
    description="AI-powered PostgreSQL self-healing platform",
    version="1.0.0"
)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "http://127.0.0.1:3000",
        "http://localhost:5173",
        "http://127.0.0.1:5173",
    ],
    allow_methods=["GET"],
    allow_headers=["*"],
)

app.include_router(api_router)


@app.get("/")
async def root():
    return {
        "project": "DBMedic",
        "status": "running"
    }


@app.get("/health")
async def health():
    return {"status": "healthy"}
