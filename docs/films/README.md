# Films

What lane looks like, with the lines that do it. All films show lane itself with a made-up model that follows a script, on made-up data.
The Python in them is real: the agent runs it in its session, and you can type it yourself after a `>`.
`tools/desk/film.py` plays and records them.

- Charts: [ask about what you see](#ask-about-what-you-see) · [a sweep](#a-sweep-as-a-heatmap) · [noisy runs](#noisy-runs-while-they-train) ·
  [one zoom](#two-charts-with-one-zoom) · [a page](#a-page-to-point-at) · [formulas](#formulas-and-diagrams) · [tables](#a-table-to-sort-and-search)
- lane: [the pane](#runs-beside-the-conversation) · [agents](#four-agents-side-by-side) · [a team](#a-team-of-agents) ·
  [the interface](#the-interface-changes-while-you-look) · [all projects](#all-projects-in-one-window)

Charts as pictures need kitty or Ghostty (herdr in them is fine), and tgk, which lane downloads once if you say yes. [Tables, charts and the pane](../pane.md) has all keys.

## Ask about what you see

Point at a curve, zoom to its spike, and have the chart smoothed: it changes in place and keeps the zoom. The agent then reads which steps you see.

![Three loss curves; one has a spike. It is zoomed to, smoothed on a log axis, and the agent says what happened there](charts.gif)

```python
from visuals import line, state
loss = line("runs.jsonl", y="loss", by="run", smooth=0.8)
loss["yAxis"]["type"] = "log"
show(loss, "loss")
state("loss")["x"]    # the steps that the user has zoomed to
```

## A sweep as a heatmap

Two columns are the axes, a third is the colour. Drag an end of the scale, and only the best cells stay.

![A heatmap of nDCG over learning rate and batch size; its scale is dragged until only the best cells are left](heatmap.gif)

```python
from visuals import heatmap
show(heatmap("sweep.csv", x="lr", y="batch", value="ndcg", label={"show": True}), "nDCG@10")
```

## Noisy runs, while they train

`smooth` draws the exponential mean, as TensorBoard does, and pale behind it what was logged. The curves follow the file.

![Three noisy reward curves grow while they train, each with its smoothed line](smooth.gif)

```python
from visuals import line
bg(bash, "python3 train.py", name="train")
show(line("runs.jsonl", y="reward", by="run", smooth=0.95), "reward")
```

## Two charts with one zoom

Zoom or point at one, and the other shows the same steps. `Enter` makes them large.

![Loss and learning rate side by side, made large and zoomed together to where the schedule starts again](beside.gif)

```python
from visuals import beside, line
show(beside(line("log.jsonl", y="loss"), line("log.jsonl", y="lr")), "loss and lr")
```

## A page to point at

When no chart fits, the agent writes HTML. Its scripts run, and the mouse works in it.

![A sentence; the word under the mouse colours the words that it attends to](page.gif)

```python
from IPython.display import HTML
show(HTML(page), "attention")    # page: the text of the page, with the data in it
show("report.html", "report")    # a file works, too
```

## Formulas and diagrams

LaTeX and Mermaid in an answer are pictures. `s` shows the block as it was written, and again as pictures.

![An answer with a diagram and a formula, which turns into its source and back](formulas.gif)

````markdown
```mermaid
flowchart LR
  q[N questions] --> E[encoder] --> s[N × N scores]
  p[N passages] --> F[encoder] --> s --> L[loss]
```

$$
\mathcal{L} = -\frac{1}{N} \sum_{i=1}^{N} \log \frac{e^{q_i \cdot p_i / \tau}}{\sum_{j=1}^{N} e^{q_i \cdot p_j / \tau}}
$$
````

## A table to sort and search

`Ctrl+↓` goes into it, `←` `→` choose a column, `Shift+↓` sorts by it, and letters search. This works in every terminal.

![A table of 27 results is sorted by nDCG and narrowed to one task](table.gif)

```python
show("results.json", "results")
```

## Runs beside the conversation

Curves and a table follow their files, while the agent waits for the end of the runs.

![Curves of three runs grow while they train, with a table below them](pane.gif)

```python
bg(bash, "python3 train.py", name="train")
show("runs.jsonl", "loss", y="loss", by="run")
show("results.json", "results")
```

## Four agents side by side

Open one, go back, and answer another that asks. [Agents](../agents.md) says more.

![Four agents review four modules; one is opened, another wants to add a package, and a guard asks first](agents.gif)

```python
for name in ["parser", "loader", "cache", "client"]:
    agent(f"Review src/{name}.py and fix what you find", name=name)
```

## A team of agents

A scout reads first, one agent takes each file, and a lead for each area tries what they find. The cell is in the [README](../../README.md#agents-are-values).

![Eleven agents in a tree: a scout, three leads and their teams; what stands at the end is a table of four bugs](team.gif)

## The interface changes while you look

`/skill ui` and what you want to see. The agent writes a plugin, and it is there. [Extending](../extending.md) says more.

![A panel with the GPUs of the node appears, and turns into bars](live.gif)

## All projects in one window

`lanes` lists what runs on this computer and who waits for you. [Using lane](../using.md#all-projects-in-one-window) has the keys.

![A list of three projects; one is opened, its question answered](lanes.gif)
