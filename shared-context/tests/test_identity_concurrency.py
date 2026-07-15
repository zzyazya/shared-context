from __future__ import annotations

from concurrent.futures import ProcessPoolExecutor
import multiprocessing
from pathlib import Path

from shared_context.plugin.state import LocalState


def _register_competing_identity(
    home: str,
    team: str,
    user_id: str,
    team_id: str,
) -> tuple[str, str, str]:
    state = LocalState(Path(home), Path(team))
    try:
        identity = state.register_identity(user_id, team_id=team_id)
        return "ok", identity.user_id, identity.team_id
    except ValueError as exc:
        return "rejected", user_id, str(exc)


def test_first_identity_binding_is_atomic_across_processes(tmp_path: Path) -> None:
    home = tmp_path / "home"
    team = tmp_path / "team"
    requests = [
        (str(home), str(team), "gz1270", "team-a"),
        (str(home), str(team), "gz1271", "team-b"),
    ] * 6

    with ProcessPoolExecutor(
        max_workers=8,
        mp_context=multiprocessing.get_context("spawn"),
    ) as pool:
        outcomes = list(pool.map(_register_competing_identity, *zip(*requests)))

    final = LocalState(home, team).require_identity()
    successful_bindings = {
        (user_id, team_id)
        for status, user_id, team_id in outcomes
        if status == "ok"
    }
    assert successful_bindings == {(final.user_id, final.team_id)}
    assert any(status == "rejected" for status, *_ in outcomes)
    assert LocalState(home, team).require_identity().local_device_id
