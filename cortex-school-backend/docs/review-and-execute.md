# Review and Execute

The administrator opens an overdue notice from **Needs Review** and chooses **Use standard reminder** for an editable template. **Draft from school policy** starts a LangGraph workflow. The Policy Research Agent searches school policy passages and selects verified citations. The Reminder Draft Agent receives those passages and writes an editable message. Both options show the draft and recipient list before approval. Approval records the message and queues delivery. The worker rechecks acknowledgements and creates notifications for the guardians who are still eligible.

This version sends one in-app reminder per guardian per notice. PostgreSQL ranks passages within the authenticated school using full-text search and, when enabled, cosine similarity with Mistral embeddings stored in pgvector. The drafting agent can cite only the passages selected by the research agent. The saved proposal and both AI runs share a workflow ID. Platform operators can use it in **SQLAdmin → AI Activity** to follow the handoff. A draft and its approval are stored separately from each recipient's delivery outcome.

## Component diagram

```mermaid
flowchart LR
    A[Administrator] --> Web[React and Vite]
    G[Guardian] --> Web
    Web -->|NGINX API proxy| API[FastAPI]
    API --> Research[Policy Research Agent]
    Research -->|Verified policy passages| Draft[Reminder Draft Agent]
    Research --> Model[Configured language model]
    Draft --> Model
    Draft --> API
    API --> DB[(PostgreSQL: notices, policies, proposals, notifications)]
    Beat[Celery Beat] --> Redis[(Redis)]
    Redis --> Worker[Celery worker]
    Worker --> DB
```

## Activity diagram

```mermaid
flowchart TD
    Start([Open overdue notice]) --> Audience[Find pending guardians]
    Audience --> Pending{Any pending?}
    Pending -->|No| Empty([Show no pending acknowledgements])
    Pending -->|Yes| Search[Policy Research Agent selects verified passages]
    Search --> Source{Relevant source?}
    Source -->|No| Add[Ask staff to add a relevant policy]
    Add --> Search
    Source -->|Yes| Draft[Reminder Draft Agent writes a cited draft]
    Draft --> Review[Review recipients, cited passages, and editable draft]
    Review --> Approve{Administrator approves?}
    Approve -->|Later| Save([Keep draft])
    Approve -->|Yes| Queue[Save approved message and queue]
    Queue --> Check[Worker rechecks reviewed recipients]
    Check --> Notify[Create eligible guardians' in-app notifications]
    Notify --> End([Show sent, skipped, and failed counts])
```

## Deployment diagram

```mermaid
flowchart LR
    Browser[Jury demo browser] -->|SSH tunnel| SSH
    subgraph VM[Cloud VM]
        SSH[SSH server] --> Web[NGINX and Vite frontend :5173]
        Web --> API[FastAPI :9000]
        API --> DB[(PostgreSQL)]
        Beat[Celery Beat] --> Redis[(Redis)]
        Redis --> Worker[Celery worker]
        Worker --> DB
    end
    API -->|HTTPS| Model[Configured language model]
```

## Run on a demo VM

Keep the backend and frontend directories next to each other, as in the workspace. Use a VM with Docker and the Compose plugin. Configure the existing WorkOS integration and a server-side `OPENROUTER_API_KEY` or `OPENAI_API_KEY` in the backend Compose environment. For a private demo, keep the published Compose ports behind the VM firewall and allow access through SSH.

From the backend directory on the VM:

```shell
docker compose --env-file docker/.env -f docker/docker-compose.yml up -d db redis
docker compose --env-file docker/.env -f docker/docker-compose.yml run --rm api python -m alembic upgrade head
docker compose --env-file docker/.env -f docker/docker-compose.yml up -d --build
docker compose --env-file docker/.env -f docker/docker-compose.yml logs -f worker scheduler
```

From the demo computer, use `ssh -N -L 5173:127.0.0.1:5173 user@vm-host`, then open `http://localhost:5173`. The frontend proxies API requests to FastAPI. Celery Beat checks approved proposals every 15 seconds.

## Demo scenario

Create a notice called **New pickup instructions**, require acknowledgement, and set a deadline shortly in the future. Have one demo guardian acknowledge the notice, then wait for the deadline to pass. Open the overdue notice from **Needs Review**. Under **School policies**, add this synthetic policy as **Pickup and dismissal**.

```text
# Pickup acknowledgement
Guardians must acknowledge new pickup instructions through the school portal.
If they cannot access the portal, ask them to contact the school office.
```

Select **Draft from school policy** with two guardians still pending. Have the second guardian acknowledge while the proposal is still open. Review the source passage, edit the draft, and approve. The admin should see one skipped and one sent, and the third guardian should see the approved text in Notifications. Refresh the result after another scheduler cycle to confirm the counts remain unchanged.
