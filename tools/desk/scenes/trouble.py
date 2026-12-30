"""What goes wrong with providers, one after the other: too many requests, a broken connection, a server error, an answer that is cut off."""
steps = [
    {"status": 429, "text": '{"error": {"message": "slow down"}}', "headers": {"retry-after": "3"}},
    {"ipython": "print('the first request arrived')"},
    {"say": "This sentence is cut off because the connection breaks in the middle of it.", "finish": "drop"},
    {"ipython": "print('the second one, too')"},
    {"status": 503, "text": "upstream connect error"},
    {"say": "This answer is longer than the model may write, and so", "finish": "length"},
    " it goes on here.",
]
