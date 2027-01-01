---
name: visuals
description: Charts of any kind, web pages and drawings that the user can point at and zoom, and what they see of them
---

`show(data, name, y=…)` is all that curves need. `show()` also takes a web address, an `.svg` or `.html` file, and `SVG(…)` and `HTML(…)` of `IPython.display`.

For more, `show()` takes an option of ECharts as a dict, of any type. The functions of `visuals` return such options, small and with the names of your files in them:

```python
from visuals import line, heatmap, beside, look, state

loss = line("runs.jsonl", y="loss", by="run")
# {"dataset": {"source": "runs.jsonl"}, "xAxis": {}, "yAxis": {}, "series": [{"type": "line", "encode": {"y": "loss", "by": "run"}}]}
loss["yAxis"]["type"] = "log"
show(loss, "loss")                       # the same name again changes it in place: it follows the file, and the user's zoom stays; show(None, "loss") takes it away

line("runs.jsonl", y="loss", by="run", smooth=0.9)   # the exponential mean as in TensorBoard, and pale behind it what was logged
runs = line({"small": "a.jsonl", "large": "b.jsonl"}, y="loss")   # several files or tables: a series for each name
runs["series"][0]["lineStyle"] = {"type": "dashed"}
show(beside(loss, line("runs.jsonl", y="lr", by="run")), "both")   # one zoom
show(heatmap(matrix, x=labels, y=labels, label={"show": True}))    # x names the columns, y the rows; the first row is on top

look("loss")                             # the user's picture, for you to see, and state("loss"):
# {"x": [2400, 2700], "zoomed": True, "pointer": {"x": 2600, "y": 1.02, "nearest": "small"}, "text": "- loss: 0.61 at 2400, …; highest 1.09 at 2605"}
```

In an option that you write yourself the `source` of a dataset can be a file or a DataFrame, and `by` in `encode` works, too. Zoom, tooltips, a legend and colours are there
unless you set them.

A page from the web or in `HTML(…)` sees no files; one from a file of the project has no network.
