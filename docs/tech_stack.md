# Technology Stack

| Component | Technology | Purpose |
|---|---|---|
| Programming Language | Python 3.12 | Core development |
| Database | PostgreSQL 17 | Main and sandbox databases |
| Containerization | Docker + Docker Compose | Container management |
| Dataset Processing | Pandas | Olist data cleaning and processing |
| Database Connectivity | SQLAlchemy + Psycopg | PostgreSQL interaction |
| Workload Generation | Python + Locust | Simulate database workloads |
| Fault Injection | Python + SQL | Simulate database incidents |
| Log Collection | Elastic Agent | Collect PostgreSQL logs and metrics |
| Log Processing | Logstash | Process and normalize logs |
| Log Storage | Elasticsearch | Store and search monitoring data |
| Monitoring Dashboard | Kibana | Visualize logs and incidents |
| Backend API | FastAPI | Backend and component communication |
| AI Agent Framework | LangGraph | Manage agent investigation workflow |
| LLM | OpenAI GPT API | Reasoning, diagnosis and remediation suggestions |
| Sandbox Database | PostgreSQL (Docker) | Test proposed fixes safely |
| Remediation Execution | Python + SQLAlchemy | Execute and verify database fixes |
| Evaluation | Pandas + Scikit-learn | Measure agent performance |
| Version Control | Git + GitHub | Source code and project management |

## Infrastructure

- Docker Compose manages all application containers.
- PostgreSQL Main runs the primary Olist database.
- PostgreSQL Sandbox provides an isolated testing environment.
- ELK Stack handles centralized logging and monitoring.
- FastAPI connects the monitoring system with the AI agent.
- LangGraph manages autonomous investigation and tool execution.

## Development Tools

- VS Code — Development environment.
- GitHub — Source control and issue tracking.
- Postman — API testing.
- Kibana — Log visualization and monitoring.
