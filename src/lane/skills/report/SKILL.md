---
name: report
description: Report a fault of lane itself as an issue on GitHub
---

The developers cannot see this computer: the issue has to be enough to repeat the fault, and must hold nothing private.

1. `.lane/s/lane.log` has lane's version at each start, and the traceback of each fault with its time. What the user saw then is in
   `blocks.jsonl` of its folder in `.lane/s`, which `conversations.json` there names. If "lane was updated" stands before the fault, `/quit` and a new start may be all that is needed: say so.
2. Find the cause in lane's source, `Path(lane.__file__).parent`, and repeat it with as little as you can, in a new folder. Do not change that source.
   Tell apart what you have seen from what you think.
3. `gh issue list -R fdschmidt93/lane --state all --search "WORDS"`: if it is known, propose a comment with what is new.
4. Write the draft into a file: the title is what the user notices; then what happened and what should have, the steps that repeat it, the traceback,
   the version, the cause if you know it. Leave out names of people, projects, hosts and paths, keys, and all of the conversation and data that it does not need.
5. Show the user the whole draft. Only after a yes: `gh issue create -R fdschmidt93/lane --title "…" --body-file FILE`. If `gh` is not there
   or not signed in, tell the user where the file is.
