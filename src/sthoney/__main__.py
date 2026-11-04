"""Entry point: python -m sthoney [--once]."""

import argparse
import contextlib
import logging
import signal
import sys
import threading

from sthoney.config import ConfigError, load_config
from sthoney.honeycomb import HoneycombSender
from sthoney.oauth import OAuthError, OAuthTokenProvider
from sthoney.poller import Poller
from sthoney.smartthings import SmartThingsClient, TokenProvider
from sthoney.transform import TransformConfig

log = logging.getLogger("sthoney")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sthoney", description=__doc__)
    parser.add_argument("--once", action="store_true", help="run one cycle and exit (for cron)")
    parser.add_argument("-v", "--verbose", action="store_true", help="debug logging")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=logging.DEBUG if args.verbose else logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stdout,
    )
    # httpx logs every request at INFO; that's too noisy at one call per device.
    logging.getLogger("httpx").setLevel(logging.DEBUG if args.verbose else logging.WARNING)

    try:
        config = load_config()
    except ConfigError as e:
        log.error("%s", e)
        return 2
    try:
        transform_config = TransformConfig.load(config.transform_config)
    except (OSError, ValueError) as e:
        log.error("can't load transform config: %s", e)
        return 2

    tokens: TokenProvider | str
    if config.uses_oauth:
        provider = OAuthTokenProvider(
            config.smartthings_token_file,
            config.smartthings_client_id or "",
            config.smartthings_client_secret or "",
        )
        try:
            provider.token()  # fail now, not at the first poll, if the file is unusable
        except FileNotFoundError:
            log.error("%s not found; run oauth-login", config.smartthings_token_file)
            return 2
        except OAuthError as e:
            log.error("can't get an OAuth access token: %s; run oauth-login again", e)
            return 2
        tokens = provider
    else:
        tokens = config.smartthings_token or ""

    with (
        tokens if isinstance(tokens, OAuthTokenProvider) else contextlib.nullcontext(),
        SmartThingsClient(tokens) as st,
        HoneycombSender(config.honeycomb_api_key, config.honeycomb_dataset) as hc,
    ):
        poller = Poller(
            st,
            hc,
            interval=config.poll_interval_seconds,
            device_refresh=config.device_refresh_seconds,
            transform_config=transform_config,
        )
        if args.once:
            return 0 if poller.run_cycle().ok else 1

        stop = threading.Event()

        def request_stop(signum: int, _frame: object) -> None:
            log.info("received %s; stopping after this cycle", signal.Signals(signum).name)
            stop.set()

        signal.signal(signal.SIGTERM, request_stop)
        signal.signal(signal.SIGINT, request_stop)
        log.info(
            "starting: dataset=%s interval=%ss device_refresh=%ss transform_config=%s auth=%s",
            config.honeycomb_dataset,
            config.poll_interval_seconds,
            config.device_refresh_seconds,
            config.transform_config,
            f"oauth ({config.smartthings_token_file})" if config.uses_oauth else "token",
        )
        poller.run_forever(stop)
        log.info("stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
