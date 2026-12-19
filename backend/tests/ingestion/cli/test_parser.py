"""Tests for the `ingestion.cli.parser` module."""

import pytest

from ingestion.cli import parser as cli_parser


def test_cli_target_is_still_the_harvest_target():
    parser = cli_parser.build_parser()
    args = parser.parse_args(["--harvest", "--target", "7"])
    assert args.target == 7
    # `--target` keeps the `target` dest it always had; `--limit` is separate.
    assert args.limit is None


def test_parser_accepts_allow_mass_delete():
    args = cli_parser.build_parser().parse_args(["--index", "--upsert", "--allow-mass-delete"])
    assert args.allow_mass_delete is True
    assert args.upsert is True
    # Refused by default: the guard is opt-in, never implicit.
    assert cli_parser.build_parser().parse_args(["--upsert"]).allow_mass_delete is False


def test_parser_defaults_json_to_the_derived_refined_corpus():
    # `--json` defaults to None so the index can derive `TEMP_DIR/refined.json`;
    # hard-coding a path here would pin it to `documents.json` again.
    assert cli_parser.build_parser().parse_args(["--index"]).json is None


def test_parser_names_progress_interval_units_explicitly():
    args = cli_parser.build_parser().parse_args(
        ["--harvest", "--progress-interval-seconds", "2"]
    )
    assert args.progress_interval_seconds == 2

    with pytest.raises(SystemExit) as exc_info:
        cli_parser.build_parser().parse_args(["--harvest", "--progress-every", "250"])
    assert exc_info.value.code == 2
