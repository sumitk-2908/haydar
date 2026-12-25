"""Allow running Haydar as a module: python -m haydar"""

from haydar.cli import app

if __name__ == "__main__":
    from multiprocessing import freeze_support

    freeze_support()
    import sys

    if sys.stdout is not None and not sys.stdout.isatty():
        sys.stdout.reconfigure(encoding="utf-8")
    app()
