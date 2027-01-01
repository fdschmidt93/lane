# Tables, charts and the pane

What you or an agent show stands in the pane beside the conversation, and follows its file.

| You write | |
|---|---|
| `/show` | lists tables and logs, the last changed first, also those that git ignores |
| `/show results.json` | JSON, JSONL, CSV, TSV and, if the project has pandas or polars, Parquet as tables; others as text |
| `/show gs://…` | a file as it is now, with your `gcloud` |
| `>df` | a variable, in the conversation |

| An agent writes | |
|---|---|
| `show("results.json", "results")` | the file, as the tile `results` |
| `show(rows, "jobs")` | a DataFrame or a list of dicts; the same name replaces it |
| `show(rows)` | in the conversation instead. `Enter` on it opens it in the pane |
| `show("runs.jsonl", "loss", y="loss", by="run")` | curves that follow the file |

## Keys

`Ctrl+↓` goes into the pane and back, `Tab` to the next tile. A click on the `×` of a tile or `Delete` closes it until it is shown again.

| In a table | |
|---|---|
| letters | search |
| `←` `→` | choose a column; `Shift+↑` `Shift+↓` sort by it |
| `Enter` | makes it large, and shows all of a row. What you send makes it small again |
| `Ctrl+X` | copies what you see as CSV |

| In a chart | |
|---|---|
| the mouse | shows the values of a point |
| a click, then the wheel or `+` `-` | zooms; dragging or `←` `→` move, `0` shows all |
| `Enter` | makes it large |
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
