"""Entry point for `python -m ingestion`; reads backend/.env for host runs."""

from pathlib import Path

from dotenv import load_dotenv  # pinned in requirements.txt

load_dotenv(Path(__file__).resolve().parents[1] / ".env")

from ingestion.cli.main import main  # noqa: E402 - must follow load_dotenv

raise SystemExit(main())
