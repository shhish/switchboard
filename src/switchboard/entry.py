"""The `sb` command. The stdio bridge starts without the CLI, registry or domains."""

import asyncio
import sys


def bridge(config, client):
    from .stdio import run_stdio

    return asyncio.run(
        run_stdio(f"http://127.0.0.1:{config.port}/mcp", config.token_dir / f"{client}.token")
    )


def main():
    match sys.argv[1:]:
        case ["mcp-stdio", "--client", client]:
            from .auth import valid_client
            from .config import Config
            from .errors import CapabilityError

            if valid_client(client):
                try:
                    return bridge(Config.load(), client)
                except (CapabilityError, OSError, ValueError) as error:
                    # The class name only: error text can include credentials.
                    print(f"sb mcp-stdio: {type(error).__name__}; run sb doctor", file=sys.stderr)
                    return 1
    from .cli import main as cli_main

    return cli_main()
