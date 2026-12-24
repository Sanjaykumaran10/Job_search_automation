# Smart Job Intelligence Platform

## Overview

Smart Job Intelligence Platform is an ETL-based job aggregation system that automatically collects job postings from multiple Applicant Tracking Systems (ATS), stores them in PostgreSQL, removes duplicate records, and prepares the data for intelligent job recommendations.

The project is designed with a scalable architecture where each ATS (Greenhouse, Lever, Workday, etc.) can be integrated independently while producing a common job format for downstream processing.

---

## Problem Statement

Searching for software engineering jobs across multiple company career portals is repetitive and time-consuming.

This project aims to automate that process by:

* Collecting jobs from multiple ATS platforms
* Maintaining a centralized job database
* Eliminating duplicate job postings
* Tracking workflow executions
* Building a foundation for personalized job recommendations

---

## Dynamic discovery (Phase 1)

A Python discovery engine now searches for roles and locations before any company list is required. It supports Tavily (default), Exa (Lite) and Brave as selectable search providers to find candidate postings, recognizes Greenhouse, Lever and Ashby board URLs, and deduplicates candidates into a JSON report. Results are **unverified**, not confirmed open jobs. The existing n8n/PostgreSQL workflow is unchanged.

Try it without an API key:

```bash
python -m discovery.engine --dry-run
python -m discovery.engine --demo
python -m unittest discover -s tests -v
```

The default Tavily adapter uses basic searches only; Exa is optional and capped at 10 results per request. Preview another provider with `python -m discovery.engine --provider exa --dry-run`, or use `--max-queries 1` for a small first live test. The engine never automatically switches providers or enables paid features. For configuration, free-tier precautions, live search and limitations, see [Dynamic discovery setup](docs/dynamic-discovery.md).

---

## Official ATS verification (Phase 2)

The verification engine reads an existing live discovery JSON report, retrieves exact public postings through Greenhouse, Lever (global/EU) and Ashby, and records the verified title, location and description. General web pages remain unverified. A conservative rules-based filter separates recommendations, manual review and rejected candidates. This step needs no search API key and performs no application submissions or database writes.

```bash
cp verification/profile.example.json verification/profile.local.json
# Customize your local profile before verifying jobs.
python -m verification.engine discovery-results.json --profile verification/profile.local.json --dry-run
python -m verification.engine discovery-results.json --profile verification/profile.local.json --output verification-results.json
```

See [verification setup and limitations](docs/job-verification.md) for profile settings, request budgets, status definitions and how to reuse multiple saved reports.

---

## PostgreSQL storage (Phase 3)

The additive `job_intel` schema supports text posting IDs across ATS providers, retains conclusive live-check history separately from matching assessments and provides a latest-jobs view. Exact report reimports are idempotent. The importer consumes full saved verification/reassessment reports using the existing local `psql` client and no new Python dependency. It does not alter the legacy public tables or infer closure from search absence. See [local PostgreSQL setup and limitations](docs/postgresql-storage.md). The migration, import transaction, repeat-import idempotency and out-of-order assessment history have been validated by the user on local PostgreSQL.

---

## Manual automation runner (Phase 4)

`python -m automation.runner` connects discovery, ATS verification and optional local PostgreSQL import in one bounded execution. Each run saves private reports and profile snapshots, rotates the query offset after successful discovery, and keeps failed downstream reports available for recovery. Run `--dry-run` before spending search credits; see [manual runner setup](docs/automation-runner.md). Manual mode prompts for the database password. Windows Task Scheduler setup includes a restricted database role, DPAPI-protected credentials, a noninteractive wrapper and task registration script. See [Windows scheduling setup](docs/windows-scheduler.md). Test locally before registering; the repository does not install a schedule automatically.

---

## Current Features

### Data Collection

* Greenhouse Job Board API integration
* Multi-company processing
* Configurable company list stored in PostgreSQL
* Scheduled workflow execution

### Database

* PostgreSQL integration
* Job storage
* Company configuration
* User skills configuration
* Execution history
* Error logging

### Workflow

* Scheduler trigger
* Read enabled companies
* HTTP API integration
* Job normalization
* Duplicate prevention
* Execution tracking

---

## Technology Stack

| Technology     | Purpose                 |
| -------------- | ----------------------- |
| n8n            | Workflow orchestration  |
| PostgreSQL     | Database                |
| REST APIs      | Job data collection     |
| Greenhouse API | Current ATS integration |
| Git & GitHub   | Version control         |

---

## Architecture

```
Scheduler
    │
    ▼
Execution History (RUNNING)
    │
    ▼
Read Companies
    │
    ▼
HTTP Request
    │
    ▼
Normalize Job Data
    │
    ▼
Duplicate Check
    │
    ▼
Store Jobs
    │
    ▼
Execution History (SUCCESS)
```

---

## Database Design

### companies

Stores company configuration and API information.

Fields include:

* Company Name
* API URL
* Enabled Status
* Priority
* Last Run
* Last Status

### Jobs

Stores all collected job postings.

### user_skills

Stores configurable user skills for future recommendation logic.

### execution_history

Tracks every workflow execution.

### error_logs

Stores workflow and API failures for troubleshooting.

---

## Current Workflow

1. Scheduler starts the workflow.
2. Insert a RUNNING record into execution history.
3. Read enabled companies from PostgreSQL.
4. Fetch jobs using the company's ATS API.
5. Process and normalize the response.
6. Store new jobs while preventing duplicates.
7. Update execution history with SUCCESS.

---

## Current Project Status

### Completed

* PostgreSQL schema design
* Greenhouse integration
* Multi-company support
* Duplicate handling
* Execution history
* GitHub version control

### In Progress

* Dynamic search candidate discovery and public ATS verification implemented and live-tested locally
* Conservative title, location, experience and skill filtering
* Additive multi-ATS PostgreSQL schema and importer implemented and validated locally
* End-to-end runner and Windows Task Scheduler scripts implemented; first automatic scheduled run pending validation
* Optional private Telegram digest implemented; see [Telegram setup](docs/telegram-notifications.md). Live pairing pending.

### Planned

* Lever/Ashby integration with the legacy persistence workflow
* Workday integration
* SAP SuccessFactors integration
* Job recommendation engine
* Match score calculation
* Daily job summary
* Dashboard
* Skill gap analysis

---

## Direct company monitoring (pilot)

See [Company registry and direct monitoring](docs/company-monitoring.md). The pilot has 25 registry entries: 20 configured public ATS boards and five pending career-site connectors. Run it separately before changing the daily cloud schedule; no Tavily credits are used.

---

## Project Goals

Build a scalable platform capable of aggregating job postings from multiple ATS providers into a unified database and providing personalized recommendations based on user skills.

---

## Future Roadmap

* Greenhouse Connector
* Lever Connector
* Ashby Connector
* Workday Connector
* SAP SuccessFactors Connector
* Oracle Taleo Connector
* Match Score Engine
* Skill Recommendation Engine
* Optional email report
* Analytics Dashboard

---

## Repository Structure

```
database/
    companies.sql.txt
    jobs.sql.txt
    user_skills.txt
    execution_history.sql
    error_logs.sql
    job_intel_v1.sql
    job_intel_runner_role.sql

workflows/
    Job V1.2.json

discovery/
    engine.py
    providers.py
    company_monitor.py
    company_registry.json
    demo.py
    profile.example.json
verification/
    engine.py
    ats.py
    matching.py
    profile.example.json
persistence/
    importer.py
    import.sql
automation/
    runner.py
notifications/
    telegram.py
scripts/windows/
    initialize-credentials.ps1
    initialize-telegram.ps1
    run-job-search.ps1
    register-task.ps1
tests/
    test_discovery.py
    test_providers.py
    test_verification.py
    test_persistence.py
    test_automation.py
    test_telegram.py
    test_company_monitor.py
docs/
    dynamic-discovery.md
    job-verification.md
    postgresql-storage.md
    automation-runner.md
    windows-scheduler.md
    telegram-notifications.md
    neon-migration.md
    company-monitoring.md

README.md
```

---

## Learning Outcomes

This project demonstrates practical experience with:

* ETL workflow design
* API integration
* Database design
* PostgreSQL
* Workflow automation
* Error handling
* Duplicate detection
* Backend architecture
* System design fundamentals

---

## License

This project is intended for learning, experimentation, and portfolio purposes.
