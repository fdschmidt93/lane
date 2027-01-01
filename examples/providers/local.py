"""A model server of your own. After pi's registerProvider; belongs in ~/.config/lane/providers/."""

register_provider(
    "local",
    {
        "baseUrl": "http://127.0.0.1:8080/v1",
        "api": "openai-completions",
        "apiKey": "none",
        "models": [{"id": "my-model", "contextWindow": 32000, "maxTokens": 4000}],
    },
)
