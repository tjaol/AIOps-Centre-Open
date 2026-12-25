"""Write the API's OpenAPI document to docs/openapi.json (the contract the frontend types are generated from).

    python -m app.tools.export_openapi            # write
    python -m app.tools.export_openapi --check    # exit 1 if docs/openapi.json is out of date
"""

import json
import sys
from pathlib import Path

DEFAULT_PATH = Path(__file__).resolve().parents[3] / "docs" / "openapi.json"


def render() -> str:
    from app.main import app

    return json.dumps(app.openapi(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"


def main(argv: list[str]) -> int:
    path = DEFAULT_PATH
    text = render()
    if "--check" in argv:
        if not path.exists() or path.read_text() != text:
            print(f"{path} is out of date: run `make openapi`", file=sys.stderr)
            return 1
        return 0
    path.write_text(text)
    print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
