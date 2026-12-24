from __future__ import annotations

import argparse
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import unquote, urlsplit


class QuietHandler(SimpleHTTPRequestHandler):
    def log_message(self, _format: str, *args: object) -> None:
        # Do not log request paths because they can contain claim identifiers.
        return

    def translate_path(self, path: str) -> str:
        root = Path(self.directory).resolve()
        relative = unquote(urlsplit(path).path).lstrip("/")
        candidate = (root / relative).resolve()
        if (
            root not in candidate.parents
            or not candidate.is_file()
            or candidate.suffix.casefold() not in {".pdf", ".jpg", ".jpeg", ".png"}
        ):
            return str(root / "__not_found__")
        return str(candidate)

    def list_directory(self, _path: str):
        self.send_error(404)
        return None


def main() -> None:
    parser = argparse.ArgumentParser(description="Serve only the local claims evaluation pack.")
    parser.add_argument("--root", default=".")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    root = Path(args.root).resolve()
    if not root.is_dir():
        raise SystemExit("evaluation file root does not exist")
    if not any(path.is_dir() for path in root.iterdir()):
        raise SystemExit("expected a claims root containing claim directories")
    handler = partial(QuietHandler, directory=str(root))
    server = ThreadingHTTPServer((args.host, args.port), handler)
    print(f"Serving local evaluation files on {args.host}:{args.port}")
    try:
        server.serve_forever()
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
