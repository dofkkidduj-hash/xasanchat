from pathlib import Path

# Use the same app when starting from the directory that holds local data.
__path__ = [str(Path(__file__).resolve().parents[2] / "app")]
