"""Run a separate offline pass over public synthetic monitoring fixtures."""
import argparse
import json
import os
from pathlib import Path
import sys
import tempfile


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for key in ("candidates", "references", "labels"):
        parser.add_argument(key, type=Path)
    paths = parser.parse_args()
    root = Path(__file__).resolve().parents[1]
    sys.path[:0] = [str(root / directory) for directory in ("backend", "packages/harness/src", "packages/sdk-py/src")]
    with tempfile.TemporaryDirectory(prefix="monitoring-score-") as work:
        for key in list(os.environ):
            if key.startswith(("AGENTLAB_", "OPENAI_", "ANTHROPIC_")):
                del os.environ[key]
        os.environ.update(AGENTLAB_DISABLE_DOTENV="1", AGENTLAB_DATA_DIR=work, AGENTLAB_SCHEDULER="0")
        from app.monitoring.projection_evaluation import score_batch

        result = score_batch(**{k: json.loads(path.read_text(encoding="utf-8")) for k, path in vars(paths).items()})
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0 if result["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
