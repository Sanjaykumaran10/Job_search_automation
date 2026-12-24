"""Synthetic search results for exercising the discovery pipeline offline."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .engine import SearchQuery


def demo_search(query: SearchQuery) -> list[dict]:
    records = {
        "greenhouse": [
            {"url": "https://job-boards.greenhouse.io/example-demo/jobs/900001",
             "title": "Demo Software Engineer", "description": "Synthetic Greenhouse posting."},
            {"url": "https://boards.greenhouse.io/example-demo/jobs/900001?utm_source=demo",
             "title": "Demo Software Engineer", "description": "Same synthetic job from another URL."},
            {"url": "https://job-boards.greenhouse.io/example-demo",
             "title": "Demo company board", "description": "Not an individual job."},
        ],
        "lever": [
            {"url": "https://jobs.lever.co/example-demo/aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee",
             "title": "Demo Backend Engineer", "description": "Synthetic Lever posting."},
        ],
        "ashby": [
            {"url": "https://jobs.ashbyhq.com/example-demo/11111111-2222-4333-8444-555555555555",
             "title": "Demo Java Developer", "description": "Synthetic Ashby posting."},
        ],
        "web": [
            {"url": "https://careers.example.org/jobs/demo-sde",
             "title": "Demo SDE", "description": "Synthetic custom career page."},
        ],
    }
    return records[query.scope]
