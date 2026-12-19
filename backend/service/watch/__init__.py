"""Standalone health watcher for the API and blocked OAI syncs.

Polls `/ready` and reports state changes. The API may remain ready while an
OAI sync is blocked on a malformed source record; that separate condition is
also surfaced by `/ready` and sent to the optional webhook. Run as
`python -m service.watch`. `probe` reads the endpoint, `notify` posts alerts
to the optional webhook, and `loop` observes transitions and drives the poll.
"""
