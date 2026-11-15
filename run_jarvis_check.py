"""Local prerequisite report. Never starts the Jarvis task service."""
import sys

sys.dont_write_bytecode = True
from agent_service.environment_check import main


if __name__ == '__main__':
    raise SystemExit(main())
