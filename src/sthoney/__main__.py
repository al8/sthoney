"""Entry point: python -m sthoney."""

import sys

from sthoney.config import ConfigError, load_config


def main() -> int:
    try:
        load_config()
    except ConfigError as e:
        print(f"sthoney: {e}", file=sys.stderr)
        return 2
    print("sthoney: config OK (poller not implemented yet)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
