# DBMedic

Build a Docker-based PostgreSQL self-healing platform where database incidents are detected through ELK, investigated autonomously by an LLM agent, reproduced and fixed in an isolated PostgreSQL sandbox, and then safely deployed to the main database after successful verification.

Implementation Pipeline 
1. Docker + PostgreSQL: Get the Olist database running in the main container.
2. ELK integration: Collect PostgreSQL logs and metrics and view them in Kibana.
3. Fault injection: Generate controlled errors and performance incidents.
4. Incident pipeline: Trigger FastAPI when relevant alerts occur.
5. AI agent: Connect LangGraph to Elasticsearch and PostgreSQL diagnostic tools.
6. Sandbox: Create a second PostgreSQL container and reproduce incident states.
7. Remediation: Execute and verify fixes in the sandbox.
8. Deployment controller: Apply verified fixes to the main database.
9. Evaluation: Measure diagnosis accuracy, recovery success and safety
