"""The browser on another computer than lane, for signing in: opens the address that is written to url.txt, and writes to back.txt where it
is sent at the end, as it cannot open that 127.0.0.1 page itself."""

import time
import urllib.error
import urllib.request
from pathlib import Path


class Stay(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: object) -> None:
        return None


url, back = Path("url.txt"), Path("back.txt")
while True:
    if url.exists() and (address := url.read_text().strip()):
        url.unlink()
        try:
            end = urllib.request.build_opener(Stay).open(address, timeout=5).status
        except urllib.error.HTTPError as e:
            end = e.headers["Location"] or e
        except Exception as e:
            end = e
        back.write_text(str(end))
    time.sleep(0.2)
