from fastapi import FastAPI

app = FastAPI(
    title="DBMedic",
    description="AI-powered PostgreSQL self-healing platform",
    version="1.0.0"
)

@app.get("/")
async def root():
    return {
        "project": "DBMedic",
        "status": "running"
    }

@app.get("/health")
async def health():
    return {"status": "healthy"}
