"""Package entry point: `python -m friday`."""
import sys

if len(sys.argv) > 1 and sys.argv[1] == "config":
    from friday import config_migrate
    sys.exit(config_migrate.main(sys.argv[2:]))

if len(sys.argv) > 1 and sys.argv[1] == "chat-archive":
    from friday.chat import archive
    sys.exit(archive.main(sys.argv[2:]))

from friday.bot import main  # noqa: E402  (imported late so `config` runs without the full config load)

if __name__ == "__main__":
    main()
