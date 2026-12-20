# Meet Bot API - cURL requests to paste into Postman

How to use (Postman VS Code extension, desktop or web):
1. In the `meet-bot` collection, add these collection **Variables**:
   `baseUrl` = `http://127.0.0.1:8000`, `token` = your DRF token
   (`venv/bin/python meet_bot/manage.py drf_create_token guru`),
   `meeting_url` = the Google Meet link, `bot_id` / `meeting_id` = copied from the join response.
2. Click **New HTTP Request**, paste one command below into the URL bar. Postman turns it into a
   request with method, headers and body filled in. Save it into `meet-bot`.

## 1. Join a meeting

### Transcript-only bot
```bash
curl -X POST '{{baseUrl}}/api/bots/join/' \
  -H 'Authorization: Token {{token}}' \
  -H 'Content-Type: application/json' \
  -d '{"meeting_url": "{{meeting_url}}", "name": "Meet Bot", "max_seconds": 3600}'
```

### Speaking bot (Cygnus voice agent)
```bash
curl -X POST '{{baseUrl}}/api/bots/join/' \
  -H 'Authorization: Token {{token}}' \
  -H 'Content-Type: application/json' \
  -d '{"meeting_url": "{{meeting_url}}", "name": "Meet Bot", "max_seconds": 3600, "can_speak": true}'
```

### All options
```bash
curl -X POST '{{baseUrl}}/api/bots/join/' \
  -H 'Authorization: Token {{token}}' \
  -H 'Content-Type: application/json' \
  -d '{"meeting_url": "{{meeting_url}}", "name": "Meet Bot", "max_seconds": 3600, "can_speak": false, "title": "Weekly sync", "post_process": true, "language_hints": ["hi", "en"], "translate_to": ["en"], "callback_url": ""}'
```

Body fields:
| Field | Type | Default | Notes |
|---|---|---|---|
| `meeting_url` | string | required | Google Meet link |
| `name` | string | `Meet Bot` | Name shown in Meet (max 255) |
| `max_seconds` | int | `3600` | 10 - 86400; the bot leaves after this |
| `can_speak` | bool | `false` | `true` = Cygnus voice agent speaks (503 if voice is not configured, 409 if the meeting already has a speaking bot) |
| `title` | string | `""` | Max 200 |
| `post_process` | bool/null | `null` | Post-meeting OpenAI transcript; null = `TRANSCRIPT_ENABLED` |
| `language_hints` | list | `[]` | e.g. `["hi","en"]` |
| `translate_to` | list | `[]` | Needs `TRANSCRIPT_TEXT_MODEL` |
| `callback_url` | url | `""` | Needs `WEBHOOK_SIGNING_SECRET`, else 400 |

The response (201) has `object_id` (the bot id) and `meeting` (the meeting id).

## 2. Bots
```bash
curl '{{baseUrl}}/api/bots/' -H 'Authorization: Token {{token}}'
```
```bash
curl '{{baseUrl}}/api/bots/{{bot_id}}/' -H 'Authorization: Token {{token}}'
```
```bash
curl '{{baseUrl}}/api/bots/{{bot_id}}/transcript/' -H 'Authorization: Token {{token}}'
```

## 3. Meetings
```bash
curl '{{baseUrl}}/api/meetings/' -H 'Authorization: Token {{token}}'
```
```bash
curl '{{baseUrl}}/api/meetings/{{meeting_id}}/' -H 'Authorization: Token {{token}}'
```
```bash
curl '{{baseUrl}}/api/meetings/{{meeting_id}}/transcript/' -H 'Authorization: Token {{token}}'
```
```bash
curl '{{baseUrl}}/api/occurrences/?meeting_url={{meeting_url}}' -H 'Authorization: Token {{token}}'
```
```bash
curl '{{baseUrl}}/api/meetings/{{meeting_id}}/recordings/' -H 'Authorization: Token {{token}}'
```

## 4. Post-meeting transcript (needs the worker + OpenAI credits)
```bash
curl '{{baseUrl}}/api/meetings/{{meeting_id}}/best-transcript/' -H 'Authorization: Token {{token}}'
```
```bash
curl '{{baseUrl}}/api/meetings/{{meeting_id}}/processing/' -H 'Authorization: Token {{token}}'
```
```bash
curl '{{baseUrl}}/api/meetings/{{meeting_id}}/export/?format=txt' -H 'Authorization: Token {{token}}'
```
```bash
curl -X POST '{{baseUrl}}/api/meetings/{{meeting_id}}/reprocess/' \
  -H 'Authorization: Token {{token}}' -H 'Content-Type: application/json' \
  -d '{"reuse_unit_results": false}'
```
