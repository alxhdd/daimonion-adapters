"""So that `python -m daimonion_adapter` works: it is how the hook command runs the adapter."""

from daimonion_adapter.cli import main

if __name__ == "__main__":
    raise SystemExit(main())
