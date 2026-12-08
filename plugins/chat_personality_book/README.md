# Chat Personality Book

Create a private, paginated chat-style interpretation for the command sender from
their own messages in one requested period. The output is a single offline HTML
file with traceable source quotes. It is an entertainment-oriented chat
interpretation, not a psychological assessment or diagnosis.

## Commands

- `聊天人格手册` / `人格手册` - previous complete calendar month
- `聊天人格手册 YYYY-MM`
- `聊天人格手册 YYYY-MM-DD YYYY-MM-DD`
- `聊天人格手册 YYYY`

The range is inclusive and bounded to 366 days. The command only reads the
current group conversation and keeps messages whose stable sender ID matches the
command sender. Display-name collisions do not merge two people.

## Safety and limits

- The plugin is disabled by default.
- At most 20,000 context messages are read. Oversized input fails; it is not
  silently sampled or truncated.
- At most 500 target-speaker messages and 100,000 characters are sent for
  interpretation. Forged or other-speaker evidence IDs are rejected by the
  renderer.
- The renderer uses only bundled resources, blocks network access with CSP, and
  escapes all chat text before embedding it as JSON.
- Generated HTML is held in a task-isolated temporary directory only long enough
  to validate its size, page structure, and digest. Failure cleans the directory.
- Successful generation stores the single HTML file as a tenant outbound asset and
  replies in the originating group with one standard link card. The link uses the
  existing sandboxed inline report route; link sharing, expiry enforcement and
  artifact deletion must still be reviewed before a real-data trial.

## Standalone rendering

`engine/chat_personality_book/book.py` retains the original standard-library CLI:

```bash
python -I plugins/chat_personality_book/engine/chat_personality_book/book.py prepare \
  --chat plugins/chat_personality_book/examples/chat.json \
  --output /tmp/chat.prepared.json

python -I plugins/chat_personality_book/engine/chat_personality_book/book.py build \
  --chat plugins/chat_personality_book/examples/chat.json \
  --analysis plugins/chat_personality_book/examples/analysis.json \
  --output /tmp/personality-book.html
```

The bundled examples are fictional and contain no real chat data.

## Layout

```text
chat_personality_book/
  config.toml
  plugin.py
  assets/                 # offline HTML, CJK fonts, character artwork, catalog
  engine/chat_personality_book/
  examples/               # fictional 62-message fixture and analysis
```

The reference visual assets remain subject to distribution authorization. Keep
the plugin out of a public package/catalog until that review is complete.
