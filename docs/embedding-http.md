# A web app in another language

For apps that are not in Python; what is said about the folder in [embedding.md](embedding.md#fastapi) holds here too.

    LANE_TOKEN=… lane serve -C assistant --names app.example.com --cap 0.5

This listens on 127.0.0.1:8010 and answers whoever sends the token. Your server decides who may talk, adds the token and says for whom it
asks. In Node:

```js
import http from "node:http";

// for all requests below /lane, before anything reads their body; user: an id, or null
export function lane(req, res, user) {
  if (!user) return res.writeHead(403).end();
  const visitor = `${user}`.replace(/[^ -~]|%/gu, encodeURIComponent);  // a header cannot hold every letter
  const headers = { ...req.headers, authorization: `Bearer ${process.env.LANE_TOKEN}`, "lane-visitor": visitor };
  const to = http.request({ port: 8010, path: req.url.replace(/^\/lane/, ""), method: req.method, headers }, (r) => {
    res.writeHead(r.statusCode, r.headers);
    r.pipe(res);
  });
  to.on("error", () => res.headersSent ? res.destroy() : res.writeHead(502).end());
  res.on("close", () => to.destroy());
  req.pipe(to);
}
```

Then `<lane-chat src="/lane">` and `lane.js` work as in [embedding.md](embedding.md#a-page). Proxies in between must not collect answers
before they send them on (nginx: `proxy_buffering off`).

## The HTTP interface

Bodies are JSON, with `Content-Type: application/json`:

| | |
|---|---|
| `POST /chats {text}` | begins a chat → `{id, turn}` |
| `GET /chats` | the visitor's chats: `[{id, title, status, updated, turn}]` |
| `GET /chats/ID` | `{status, blocks, agents, questions, …}`; if it is `failed` also `kind`, such as `cap` |
| `POST /chats/ID {text}` | says more, also while it works |
| `POST /chats/ID/stop {}` | |
| `POST /chats/ID/answer {id, answer}` | answers a question |
| `GET /chats/ID/events` | server-sent events: `{type: "chat" \| "block" \| "agent" \| "question" \| "reset", …}` |

Each event holds the whole new state of one thing, except when a text has only grown: then `add` holds what to append. After a cut, send
`Last-Event-ID` to go on where you were. The work is done when `status` is `idle`, `paused`, `stopped` or `failed`.
