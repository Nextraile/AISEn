"""Tests for the `ingestion.cli.parser` module."""

from ingestion.cli import parser as cli_parser


def test_cli_target_is_still_the_harvest_target():
    parser = cli_parser.build_parser()
    args = parser.parse_args(["--harvest", "--target", "7"])
    assert args.target == 7
    # `--target` keeps the `target` dest it always had; `--limit` is separate.
    assert args.limit is None
