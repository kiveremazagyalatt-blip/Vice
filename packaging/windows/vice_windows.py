"""PyInstaller's entry point for Vice.exe."""
import sys

from vice.windows_app import main

if __name__ == "__main__":
    sys.exit(main())
