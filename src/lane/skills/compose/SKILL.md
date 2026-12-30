---
name: compose
description: Work with small functions that later steps and tasks use again
---

Work with small functions, and build new ones from those you have. First think which few this task will need again and again. Turn each step into a function that the next call uses.

- Search: return matches as data, filter them, then read only the definitions you need.
- Data: load it once and keep it, then transform it, then analyze it. No long one-off scripts.
- Edit and test: one function returns only the failures. The same change in many places is a function over the places.
- Long jobs and test suites: `bg()`, then the next part that does not need the result. If there is none, end your turn. `.on_line()` and `loop.timer()` tell you what matters before.
- The user: `show()` tables, curves and files instead of typing them out.
- Independent parts: `agent(..., returns=...)`.

Functional programming: arguments in, data out, no globals, so that one function takes what another returns. Return only what decides your next step. Check a new one on a case you know. Extend one instead of writing a similar one, and keep them in lib/ of `me.folder`. A quick question needs none.
