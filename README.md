# DBMedic

AI-Powered Autonomous PostgreSQL Self-Healing Platform.

## Technology Stack

- Python 3.12
- PostgreSQL 17
- Docker and Docker Compose
- FastAPI
- LangGraph
- OpenAI GPT API
- SQLAlchemy and Psycopg
- ELK Stack
- Pandas and Scikit-learn
- Locust

## Project Architecture

- api: FastAPI backend
- agents: LangGraph autonomous agent
- database: PostgreSQL connectivity
- monitoring: ELK integration
- incident_detection: Incident detection
- sandbox: Isolated PostgreSQL environments
- remediation: Automated database repairs
- verification: Fix validation
- workload: Workload generation
- fault_injection: Incident simulation

## Setup

Create a virtual environment:

    python -m venv .venv

Activate it and install dependencies:

    pip install -r requirements.txt

Run the API:

    uvicorn src.dbmedic.main:app --reload

API documentation:

    http://localhost:8000/docs
