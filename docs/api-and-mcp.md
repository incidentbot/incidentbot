# API and AI clients

Both are off until an owner turns them on under *Settings* in App Home. Set `SECRET_KEY` first, and put the bot behind HTTPS.

Whoever holds a token is treated as **a client acting for a person**, never as that person. It sees what the person can see at that moment.

| A client may | |
| --- | --- |
| Read incidents, reports and proposals | right away |
| Add notes, events and suspected findings to a timeline | right away |
| Add a finding as confirmed or ruled out, or change how certain one is | once a person approves |
| Report a problem | right away, to the team that reviews reports |
| Open an incident, change it, assign roles, post an update, page someone, create a ticket or postmortem | once a person approves |
| Approve anything, change settings or access, create tokens | never |

A proposal appears in the incident's channel, or in the review channel, with *Approve*, *Edit* and *Discard*. If the incident has changed since it was written, whoever approves sees what is new first. The timeline records who asked, through which client, and who approved.

## Signing in

**With Slack.** Needs a public address. In the Slack app, add the user scope `openid` and the redirect URL `https://incidents.example.com/oauth/slack/callback`. Then set:

```sh
PUBLIC_URL=https://incidents.example.com
SLACK_CLIENT_ID=…
SLACK_CLIENT_SECRET=…
```

Clients that support OAuth for MCP then only need the address `https://incidents.example.com/mcp`. Each person approves the client and signs in with Slack. A sign-in lasts up to 90 days, or 30 days unused. The client has to return to an `https://` address or to the same computer.

**With a token.** Without a public address, create a token in App Home under *AI clients and tokens*, and give it to the client as `Authorization: Bearer ibt_…`. Owners can also create tokens for automation. Tokens can be limited to some scopes and revoked at any time.

| Scope | |
| --- | --- |
| `incidents:read` | Read incidents and their timelines |
| `incidents:write` | Add notes and findings, and ask for changes |
| `reports:write` | Report a problem |

## MCP

At `/mcp`, over streamable HTTP.

| Tool | |
| --- | --- |
| `find_incidents`, `get_incident` | Search, and read everything about one |
| `find_reports` | Problems people reported |
| `find_services` | Who to contact, who can release and roll back, and known workarounds |
| `find_on_call` | Who is on call now, with the PagerDuty add-on |
| `get_addon_form` | What an add-on needs before it can page a team or create a ticket |
| `get_metrics` | How many incidents, and how long they took |
| `get_me` | Who the client acts for, and what it may do |
| `record` | Add a note, finding or event |
| `propose_incident`, `propose_change` | Ask to open or change an incident |
| `draft_update` | Draft an update. Refused if the incident changed since it was read |
| `find_proposals`, `check_proposal` | What waits for a person, and what they decided |
| `report_problem` | Tell the team about a problem |

Anything people wrote comes back in fields whose names start with `untrusted_`, and the server tells clients not to follow instructions in it.

## API

At `/api/v3`. Set `ENABLE_API_DOCS=true` to browse it at `/api/v3/docs`.

```sh
curl https://incidents.example.com/api/v3/incidents?state=open \
  -H "Authorization: Bearer $TOKEN"
```

- A write returns `200` or `201` when it is done, or `202` with the proposal when it waits for approval. Send `reason` to tell whoever approves why.
- Send an `Idempotency-Key` header with every write. Repeating the request then returns the first answer and does nothing twice.
- The list of incidents returns `next_cursor` when there are more. Pass it back as `cursor`.
- Errors look like `{"error": {"code", "message"}}`.
- Browsers may call it only from the addresses in `CORS_ORIGINS`.
- Behind a proxy, set `TRUSTED_PROXIES` to its address, so that failed sign-ins are counted per caller and not for everyone together.

`/health` says whether the process runs, and `/ready` whether it reaches its database. Neither needs a token.
