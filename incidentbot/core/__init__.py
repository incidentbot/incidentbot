"""
Incidents, and the rules for changing them.

Nothing here knows about Slack, Matrix, HTTP or MCP. Every way in builds an
``Actor`` and a command and calls ``service.execute``, which is the only place
that decides who may do what.
"""
