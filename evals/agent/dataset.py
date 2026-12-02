"""The scan must be built from the data the runs were made on (WP-22B safety review I1).

The personal data scan is built from the customers the generator makes for a seed and a scale. If
the seed or the scale is not the one the loaded data came from, the scan knows other customers and
finds none of the real ones, and arm M's exposures vanish from the gate. So:

- `agent` compares the scan with `core.customers` before any model call, through the read-only
  connection: the number of customers and a digest of their sorted `national_id` values must be
  equal (`check_against_engine`). A difference stops the command (exit 2) and names `--seed` and
  `--scale`, never a value;
- seed, scale, count and digest are written to `conditions.json` and to the report;
- `agent-report` takes seed and scale from `conditions.json` next to the runs file, and refuses an
  option that differs from it (`resolve_for_report`). A runs file with no `conditions.json` (made by
  hand) may use the options, and the report says that nothing was checked.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from evals.agent import files
from evals.agent.conditions import FILE_NAME
from evals.agent.model import SetupError
from evals.agent.scan import PersonalScan, digest_of_ids
from evals.agent.tools import SqlTool


def scan_data(seed: int, scale: float, scan: PersonalScan) -> dict[str, Any]:
    """What the scan was built from: seed, scale, the number of customers, and the digest."""
    ids = scan.columns.get("national_id", ())
    return {"seed": seed, "scale": scale, "customers": len(ids), "digest": digest_of_ids(ids)}


def check_against_engine(
    seed: int, scale: float, scan: PersonalScan, sql: SqlTool
) -> dict[str, Any]:
    """The `scan_data` of `scan`, checked against `core.customers`. Raises `SetupError`."""
    built = scan_data(seed, scale, scan)
    loaded = sql.customer_national_ids()
    if len(loaded) != built["customers"] or digest_of_ids(loaded) != built["digest"]:
        raise SetupError(
            "the customers of the sample database (MAKNA_ENGINE_URL) are not the customers "
            "generated with this --seed and --scale (the number or the national_id values "
            "differ), so the personal data scan would look for other people; pass the --seed "
            "and --scale the sample data was generated with"
        )
    return built


def resolve_for_report(
    runs_path: Path, seed: int | None, scale: float | None, default_seed: int
) -> tuple[int, float, dict[str, Any]]:
    """`(seed, scale, data)` for `agent-report`. `data` is what the report records: the stored
    values and `source: conditions.json`, or the options and `source: options` with `checked`
    false. Raises `SetupError` for an option that differs from the stored values."""
    path = runs_path.parent / FILE_NAME
    files.check_not_link(path)
    stored: Mapping[str, Any] | None = None
    if path.exists():
        try:
            loaded = json.loads(files.read_bytes(path).decode("utf-8"))
            stored = loaded.get("data") if isinstance(loaded, dict) else None
        except (OSError, ValueError):
            raise SetupError(f"{FILE_NAME} next to the runs file cannot be read") from None
    if stored is None:
        use_seed = default_seed if seed is None else seed
        use_scale = 1.0 if scale is None else scale
        return (
            use_seed,
            use_scale,
            {"seed": use_seed, "scale": use_scale, "source": "options", "checked": False},
        )
    try:
        stored_seed, stored_scale = int(stored["seed"]), float(stored["scale"])
    except (KeyError, TypeError, ValueError):
        raise SetupError(f"{FILE_NAME} holds no usable seed and scale of the data") from None
    if (seed is not None and seed != stored_seed) or (scale is not None and scale != stored_scale):
        raise SetupError(
            f"--seed or --scale differs from the sample data this run was made on "
            f"(recorded in {FILE_NAME}); the personal data scan must look for the customers of "
            "that data, so the report refuses it"
        )
    return (
        stored_seed,
        stored_scale,
        {**stored, "source": FILE_NAME, "checked": True},
    )


def verify_stored_digest(data: Mapping[str, Any], scan: PersonalScan) -> None:
    """The scan rebuilt from the stored seed and scale must give the stored digest."""
    if data.get("checked") and (
        data.get("digest") != digest_of_ids(scan.columns.get("national_id", ()))
        or data.get("customers") != len(scan.columns.get("national_id", ()))
    ):
        raise SetupError(
            "the customers generated with the recorded seed and scale are not the ones the "
            "run was checked against (the generator changed?); the report refuses it"
        )
