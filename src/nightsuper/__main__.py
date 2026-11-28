import argparse
import asyncio


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("command", choices=["idle", "run"])
    parser.add_argument("scenario", nargs="?")
    args = parser.parse_args()
    if args.command == "idle":
        asyncio.run(asyncio.Event().wait())
    else:
        parser.exit(1, "Scenario runner is not implemented yet.\n")


if __name__ == "__main__":
    main()
