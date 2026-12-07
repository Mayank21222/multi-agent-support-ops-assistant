# Build a Multi-Agent Support and Operations Assistant

Act as a senior agentic-AI engineer. Build a complete portfolio project called **Multi-Agent Support and Operations Assistant**.

Inspect the repository before coding. If code already exists, understand it and preserve useful work. Implement a working application, not just a design document or a collection of disconnected agent examples.

## 1. Product and use case

Build an assistant for a fictional customer-support or operations environment.

A user submits a request. A central supervisor analyses it and delegates it to an appropriate specialist worker.

Start with two specialist agents:

1. Billing Agent
   - Handles billing questions and refund requests.
   - Prepares refund actions.
   - Must not execute high-value or risky refunds without human approval.

2. Technical Support Agent
   - Handles troubleshooting requests.
   - Collects relevant details.
   - Provides ordered troubleshooting steps.

The supervisor should:
- Classify incoming requests.
- Select the appropriate worker.
- Maintain workflow state.
- Ask for clarification when the request is ambiguous.
- Enforce a maximum number of execution steps.
- Record completed actions and relevant case history.
- Escalate high-risk actions to a human.

Do not add more agents unless a real workflow demonstrates why another specialist is needed.

## 2. Technology stack

Use:
- Python 3.11+
- LangGraph for orchestration and state management
- FastAPI for backend APIs
- SQLite for local persistent storage and development checkpointers
- PostgreSQL as an optional production-style storage configuration
- ChromaDB as an optional long-term semantic memory store
- Streamlit for the UI
- Redis and Celery for background jobs if practical; otherwise implement a clean queue abstraction first and provide a Redis/Celery adapter
- Ollama as the default local LLM provider
- pytest for tests
- Docker Compose for local services

Do not require paid APIs for the core demo. Keep model calls behind an interface so other providers can be configured later.

Before implementing, check current LangGraph documentation and use the current recommended supervisor pattern. Do not blindly copy the older langgraph-supervisor package if the current documentation recommends building the pattern directly with tools.

## 3. Supervisor and worker architecture

Create a clear graph:

User request
→ Input validation
→ Supervisor
→ Specialist worker
→ Result validation
→ Memory update
→ Response

The supervisor should have access to worker tools rather than allowing every agent to call every other agent without control.

Implement:
- Explicit graph state
- Typed task and result schemas
- Routing decisions
- Worker execution
- Maximum-step limit
- Unknown-task handling
- Clarification path
- Error handling
- Execution logs

Use structured outputs for routing decisions wherever possible. Validate model-produced fields before executing actions.

The supervisor must not claim an action was completed unless the relevant worker or tool confirms it.

## 4. Persistent state and memory

Implement two types of memory:

Short-term memory:
- Current conversation and task state.
- Current execution step.
- Selected worker.
- Approval status.
- Pending action.
- Results and errors.

Long-term memory:
- Relevant user or case preferences.
- Previous troubleshooting steps.
- Previous support outcomes.
- Important case facts.

Use SQLite for persistent local storage. Use LangGraph checkpointers to preserve execution state across steps and interruptions.

Keep thread-specific state separate from long-term facts. Do not indiscriminately save every message as permanent memory.

Provide:
- remember()
- recall()
- update_memory()
- clear_or_delete_case_memory()

Add tests proving that a later request can use a previously saved fact and that separate users or cases do not leak memory into one another.

## 5. Human-in-the-loop approval

Implement a real approval gate using LangGraph's interrupt and resume functionality with a checkpointer.

Example:
- A refund of ₹40 may proceed automatically under the configured limit.
- A refund of ₹500 must pause and request human approval if the configured limit is ₹100.

These are illustrative application defaults, not real business policies. Keep the threshold configurable.

When a risky action is requested:
1. Prepare the proposed action.
2. Pause the workflow.
3. Persist the state.
4. Show the human the action, amount, reason and relevant case context.
5. Allow approve or reject.
6. Resume the graph with the decision.
7. Execute or cancel the action accordingly.
8. Record the final result in the case history.

A rejected action must not execute. An interrupted action must not be falsely marked as complete.

The approval UI should show pending requests and their status.

## 6. Queue, retries and failure handling

Implement a background-job mechanism for slow tasks.

The queue must support:
- Unique idempotency keys.
- Retry on transient failures.
- Exponential backoff.
- Maximum attempts.
- Dead-letter handling after repeated failures.
- Job status and execution history.

Demonstrate:
- A job that succeeds immediately.
- A job that fails twice and succeeds on its third attempt.
- A job that fails permanently and moves to the dead-letter list.
- A repeated request with the same idempotency key that does not execute the action twice.

Use a queue abstraction so the core behaviour can be tested without requiring Redis. If Celery and Redis are integrated, document how the distributed queue differs from the local implementation.

## 7. Tools and action safety

Create explicit tools for:
- Looking up a fictional customer or case.
- Checking billing details.
- Preparing a refund.
- Troubleshooting a technical issue.
- Recording a case note.
- Requesting human approval.

Use a local synthetic dataset. Do not connect to real payment systems or perform real refunds.

Validate all tool arguments. Apply authorization and approval checks before any simulated state-changing action.

Treat user messages and retrieved text as untrusted input. A user must not be able to bypass the approval threshold through prompt instructions.

## 8. Evaluation

Create a test set with at least 30 representative support tasks.

Include:
- Billing requests.
- Technical troubleshooting requests.
- Ambiguous requests.
- Requests needing clarification.
- High-value refunds requiring approval.
- Low-value refunds allowed by policy.
- Requests that should be rejected.
- Tool failures.
- Duplicate jobs.
- Tasks requiring memory from earlier interactions.
- Malicious instructions attempting to bypass approval.

Measure:
- Correct supervisor routing rate.
- Correct worker selection.
- Approval precision/recall for risky tasks.
- Task completion rate.
- Clarification behaviour.
- Retry success rate.
- Duplicate-action prevention.
- Average steps per task.
- Latency per task.

For model-driven routing, use a fixed dataset and report actual results. Do not present rule-based lab results as LLM evaluation results.

## 9. API and interface

Create endpoints similar to:

- POST /tasks
- GET /tasks/{task_id}
- GET /tasks/{task_id}/history
- GET /approvals/pending
- POST /approvals/{approval_id}/decision
- GET /memory/{user_id}
- DELETE /memory/{user_id}
- POST /evaluate
- GET /health

Build a Streamlit UI that allows a reviewer to:
- Submit a support request.
- View supervisor routing.
- Inspect which specialist handled the request.
- View execution steps and tool calls.
- See saved case memory.
- Approve or reject a pending action.
- Inspect retries and failed jobs.
- View evaluation results.

Make it clear when the workflow is waiting for human input.

## 10. Observability and security

Record:
- Task ID and trace ID.
- Supervisor routing decision.
- Worker selected.
- Tool calls and outcomes.
- Execution steps.
- Approval decisions.
- Retry count.
- Latency.
- Failure category.

Avoid logging secrets or unnecessary personal data.

Add tests for:
- Infinite loops and step limits.
- Invalid worker outputs.
- Unauthorized actions.
- Approval bypass attempts.
- Interrupted workflow recovery.
- Memory isolation.
- Duplicate job execution.
- Retry and dead-letter behaviour.

## 11. Delivery and documentation

Create:
- Modular project structure.
- Dependency configuration.
- .env.example
- Dockerfile and docker-compose.yml
- pytest tests
- Synthetic sample dataset
- Evaluation script
- Architecture diagram
- README
- Short demo script

README structure:
1. Problem and intended user
2. Architecture and supervisor pattern
3. Why two workers are sufficient
4. Memory and checkpointing design
5. Human approval workflow
6. Queue, retries and idempotency
7. Evaluation results
8. Design decisions and rejected alternatives
9. One real failure and its fix
10. Run instructions and limitations

Include a 60-second demo:
- A normal technical-support request.
- A normal low-value billing request.
- A high-value refund that pauses for approval.
- A job that retries and eventually succeeds.

## 12. Implementation milestones

Milestone 1: Define the workflow, schemas, graph state and synthetic support dataset.

Milestone 2: Implement supervisor routing and two specialist workers.

Milestone 3: Add SQLite persistence, checkpointers and long-term memory.

Milestone 4: Implement human approval with interrupt and resume.

Milestone 5: Implement queue abstraction, exponential backoff, idempotency and dead-letter handling.

Milestone 6: Build API, UI and evaluation suite.

Milestone 7: Add Docker, observability, documentation and demo.

At every milestone, run tests, fix failures and explain the design decisions. Do not skip tests to make progress appear faster.

## Acceptance criteria

The project is complete only when:
- The supervisor delegates to at least two real specialist workers.
- The graph has a maximum-step limit.
- State persists across workflow steps.
- Long-term memory is stored and retrievable.
- A high-risk action pauses for human approval.
- Approval or rejection resumes the correct workflow.
- Background jobs support retries and idempotency.
- Permanently failing jobs reach a dead-letter state.
- At least 30 tasks are evaluated.
- The UI exposes routing, history and approvals.
- A reviewer can run the project locally and reproduce the demo.

Build the smallest reliable multi-agent system that demonstrates orchestration, memory, human control and fault tolerance. Avoid unnecessary agent count or complexity.


# Shared Engineering and Portfolio Rules

These rules apply to the entire project.

## Development environment
- Target macOS on Apple Silicon.
- Prefer Python and locally runnable open-source tools.
- Use Ollama for local model inference wherever possible.
- Do not require paid API subscriptions or paid API keys.
- Keep external model providers optional.
- Avoid unnecessarily large models that will not run comfortably on a 16 GB machine.
- Explain setup commands and dependencies before asking me to run them.

## Coding standards
- Use modular, maintainable code.
- Keep business logic separate from API routes and UI.
- Use type hints and input validation.
- Handle errors explicitly.
- Avoid unnecessary abstractions and premature complexity.
- Never create fake implementations and label them as production-ready.
- Clearly identify mocks, rule-based stand-ins and real model-powered components.
- Do not silently skip a failed integration.

## Testing
- Write automated tests for important functionality.
- Run tests after every meaningful milestone.
- Include edge cases and failure scenarios.
- Maintain a fixed evaluation dataset.
- Make evaluation results reproducible from a script.
- Do not fabricate metrics or benchmark results.

## Documentation
The README must explain:
- The problem and target user.
- Architecture and request/workflow lifecycle.
- Technology choices and alternatives rejected.
- How to install and run the project.
- How to run tests and evaluations.
- Actual measured results.
- Cost and latency.
- One real failure and how it was fixed.
- Current limitations and future improvements.

## Portfolio presentation
Create:
- A clear architecture diagram.
- A 60-second demonstration.
- Screenshots or logs showing important behaviour.
- A concise technical explanation.
- Two resume bullet points based only on verified implementation and measured results.

Use the roadmap's eight-point project scorecard:

1. Problem and intended user in README.
2. Demo link or 60-second video.
3. Architecture diagram.
4. Evaluation table with measured numbers.
5. Design decisions and rejected alternatives.
6. One real failure and its fix.
7. One-command local startup.
8. Cost and latency per request.

Do not mark a scorecard item complete until it is actually present and verified.

## Coding-agent working style
- First inspect the repository and report its current state.
- Then propose a milestone plan.
- Implement the first milestone rather than stopping at planning.
- Work incrementally.
- Run relevant tests before proceeding.
- Keep a progress log in the repository.
- Do not overwrite existing work without understanding it.
- Do not ask me to approve every small implementation decision. Make sensible choices and document them.
- Ask me only when a decision genuinely requires my preference or an external credential.
- At the end, give exact run commands and a summary of what is genuinely complete.