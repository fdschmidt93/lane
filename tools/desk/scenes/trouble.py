"""What goes wrong with providers, one after the other: too many requests, a broken connection, a server error, an answer and a call that are cut off, a thought without an answer."""

steps = [
    {"status": 429, "text": '{"error": {"message": "slow down"}}', "headers": {"retry-after": "3"}},
    {"ipython": "print('the first request arrived')"},
    {"say": "This sentence is cut off because the connection breaks in the middle of it.", "finish": "drop"},
    {"ipython": "print('the second one, too')"},
    {"status": 503, "text": "upstream connect error"},
    {"say": "This answer is longer than the model may write, and so", "finish": "length"},
    {"say": " it goes on here.", "ipython": "write('long.py', 'a file that does not fit", "finish": "length"},
    [{"ipython": f"print('call {i} of a reply with three')"} for i in range(1, 4)],
    {"think": "Everything is said."},
]
