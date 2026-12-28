"""Made-up settings with which each add-on loads."""

ATLASSIAN = {
    "ATLASSIAN_API_URL": "https://example.atlassian.net",
    "ATLASSIAN_API_USERNAME": "bot@example.com",
    "ATLASSIAN_API_TOKEN": "test",
}

SAMPLES: dict[str, tuple[dict, dict[str, str]]] = {
    "confluence": ({"space": "ENG", "parent": "Reviews", "template_id": 7}, ATLASSIAN),
    "context_lookup": (
        {"url": "https://kb.example.com/search"},
        {"CONTEXT_LOOKUP_TOKEN": "test"},
    ),
    "gitlab": (
        {"project_id": 42},
        {"GITLAB_URL": "https://gitlab.example.com", "GITLAB_API_TOKEN": "test"},
    ),
    "jira": ({"project": "OPS", "issue_types": ["Bug", "Task"]}, ATLASSIAN),
    "matrix": (
        {},
        {
            "MATRIX_HOMESERVER": "https://matrix.example.com",
            "MATRIX_USER_ID": "@bot:example.com",
            "MATRIX_ACCESS_TOKEN": "test",
        },
    ),
    "pagerduty": (
        {},
        {"PAGERDUTY_API_TOKEN": "test", "PAGERDUTY_API_USERNAME": "bot@example.com"},
    ),
    "phare": ({}, {"PHARE_API_KEY": "test"}),
    "statuspage": (
        {"url": "https://status.example.com"},
        {"STATUSPAGE_API_KEY": "test", "STATUSPAGE_PAGE_ID": "page1"},
    ),
    "webhooks": (
        {"endpoints": [{"name": "archive", "url": "https://hooks.example.com/in"}]},
        {"WEBHOOK_SECRET": "0123456789abcdef0123456789abcdef"},
    ),
    "zoom": (
        {},
        {
            "ZOOM_ACCOUNT_ID": "test",
            "ZOOM_CLIENT_ID": "test",
            "ZOOM_CLIENT_SECRET": "test",
        },
    ),
}
