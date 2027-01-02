# Tables, charts and the pane

What you or an agent show with a name is kept in the pane, and follows its file. The line `pane` below the message box lists it, in colour what you have not seen yet.
`↓` and `Enter` open it in the place of the conversation, and you can write meanwhile. What an agent shows without a name stands in the conversation.

| You write | |
|---|---|
| `/show` | lists tables and logs, the last changed first, also those that git ignores |
| `/show results.json` | JSON, JSONL, CSV, TSV and, if the project has pandas or polars, Parquet as tables; others as text |
| `/show gs://…` | a file as it is now, with your `gcloud` |
| `>df` | a variable, in the conversation |

| An agent writes | |
|---|---|
| `show("results.json", "results")` | the file, in the pane as `results` |
| `show(rows, "jobs")` | a DataFrame or a list of dicts; the same name replaces it |
| `show(rows)` | in the conversation instead. `Enter` on it opens it in the pane |
| `show("runs.jsonl", "loss", y="loss", by="run")` | curves that follow the file |

## Keys

| | |
|---|---|
| `↓`, then `Enter` | opens what you choose in the line `pane`. `Shift+↓` jumps there past agents and jobs. `Ctrl+↓` opens what was shown last |
| `Esc` | brings the conversation back, and so does a message that you send. `● new answer` below says that the agent has finished behind it |
| `Tab` | from what is open to the message box, and back if that is empty |
| `/` | searches: only the rows or lines that have what you type stay, in a log as in a table. `Esc` shows all again |
| `y`, `q` | copies all you see, a table as CSV; quotes it in your message, of a table the row you have chosen. Both work in the list, too |
| `Delete` or backspace, there or in the list, `/close` or the `×` | closes it until it is shown again |

| In a table | |
|---|---|
| `←` `→` | choose a column; `Shift+↑` `Shift+↓` sort by it |
| `↑` `↓` | choose a row, which stands below in full |

| In a chart | |
|---|---|
| the mouse | shows the values of a point |
| a click, then the wheel or `+` `-` | zooms; dragging or `←` `→` move, `0` shows all |
| `Y`, `y`, `q` | copies the picture; the numbers; quotes them in your message |

Of long tables you see the first 10,000 rows and 200 columns, and the agent that shows one reads the first 50 rows.

## Pictures

In kitty and Ghostty, also with herdr in them, charts, web pages, HTML, SVG, formulas and diagrams are pictures, drawn with [tgk](https://github.com/terminal-graphics/tgk), a browser
in the terminal. lane asks once whether to download it, 87 MB for this version of lane; `/tgk` asks again. Elsewhere, and without it, curves are drawn with characters.
[Films](films/README.md) show what they can do.
lane puts pictures into the text with the Unicode placeholders of kitty's graphics protocol, so that they scroll with it. WezTerm has the protocol, but not yet these.
herdr draws them, and tmux does not. In herdr lane cannot see which terminal is outside: if that one shows no pictures, their place stays empty.

- Agents know how to draw charts of any kind (`/skill visuals`), and can look at what you see, zoomed as you have it.
- Formulas that stand alone (`$$ … $$`, `\[ … \]`) and Mermaid diagrams in an answer are pictures. Simple formulas within a sentence are in letters in every
  terminal: `$\tau = 0.01$` is τ = 0.01.
- `s` shows the block you are in without pictures, `S` everything. What you copy is always what the agent wrote.
- A page from the web sees none of your files, and one from a file of the project has no network: tgk runs in a sandbox of its own. Where that cannot be put up, as
  in many containers, lane asks once whether tgk may draw without it. `/tgk` asks again.
- On a server, Ubuntu needs `apt install bubblewrap libgl1 libegl1 libgl1-mesa-dri libpulse0 fonts-dejavu-core` for tgk.
