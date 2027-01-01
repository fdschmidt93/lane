# Models

About 1300 models of 35 providers are known. `/login` takes a key, `/model` chooses. A subscription, such as that of ChatGPT or Claude, cannot be used.

| | |
|---|---|
| `lane models gpt` | models with this in their name; without a word, those you have a key for |
| `/model NAME`, `Ctrl+P` | another model; the next one |
| `/thinking high`, `Alt+T` | how much it thinks |
| `/model NAME!`, `/thinking high!` | the same, and as the default |

Keys come from `/login`, `models.json` or the usual environment variables. Agents do not get them, but without a [sandbox](safety.md) one that looks for them can find them.

## Your own servers

A vLLM, Ollama or LM Studio server on this computer is found by itself. Elsewhere its address is enough, in `~/.config/lane/models.json`, which has pi's format
and counts as soon as it is saved:

```json
{"providers": {"vm": {"baseUrl": "http://HOST:8000/v1", "apiKey": "none"}}}
```

lane speaks OpenAI chat completions and responses, Anthropic messages and Google generative AI; others through a small plugin, see
[internals](internals.md#providers-laneproviders).

## A spending cap

`--cap 5` or `/cap 5` holds back model calls that could take this run over $5, with all `lane run` in the project that use it. Your agents wait and go on as soon
as you raise it; a script or an editor gets an error.
