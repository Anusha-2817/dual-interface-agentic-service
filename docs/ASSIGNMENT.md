Context
Modern backend systems increasingly require autonomous agents that are accessible both through traditional application interfaces and standardized protocol servers. Candidates must build an autonomous appointment scheduling service that exposes functionality to book, cancel, reschedule, and manage meeting members seamlessly via standard API endpoints and a Model Context Protocol (MCP) server implementation.
Core Requirements
Dual Interface Architecture: Implement the core autonomous appointment scheduling service with capabilities to book, cancel, reschedule, and manage meeting members, exposing these capabilities through both standard Web API endpoints and an agent-compatible protocol server interface.
Agent Loop & Tool Calling: Build an agentic execution runtime that interprets natural language user requests, dynamically selects appropriate MCP tools, executes actions, and synthesizes results.
Database Access Guardrails: Establish secure database integration with strict connection management, query validation, and read-only execution modes for unsafe operations.
Context & Memory Management: Support multi-turn agent conversation context with persistent state tracking and structured step-by-step reasoning logs and audit trails.
Technical Constraints
Strict SQL injection prevention using parameterized tool arguments and query parsing validation.
Must include Docker Compose setup for the database, MCP server instance, and agent runtime service.
Submission Deliverables
GitHub repository with production-ready code for the MCP server and agent runtime, complete with execution instructions.
docker-compose.yml orchestrating the database, MCP server, and agent interface, along with repository setup documentation.
Suite of end-to-end evaluation scripts demonstrating successful agent tool invocations, database query execution, and error handling paths.
Public deployed URL of the API and MCP server endpoints for live testing.
