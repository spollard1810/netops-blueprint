"""Hold a converted batch against the prior snapshot and keep its private evidence by transaction id.

assess() writes only below <output directory>/quality/<transaction id>/, never the snapshot, and prints nothing:

  receipt.json     transaction, mapping receipt, counts, hold codes, warnings
  provenance.json  per validated record: source, mapping, observation and collection time, origin of each field
  quarantine.json  rejected row number, field and fixed reason; never a source value
  records.json     only for a batch that must not replace the snapshot: its independently valid records
"""

import json
import os
import shutil
import tempfile
from pathlib import Path

from netops import api_mapping


def _prior_ids(output):
    """Record IDs in the trusted snapshot, None without one. One that cannot be read is never counted as empty."""
    try:
        prior = json.loads(output.read_bytes())
        if not isinstance(prior, list):
            raise TypeError
        return [record["source"]["record_id"] for record in prior]
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError, KeyError, TypeError):
        raise ValueError("prior snapshot is unreadable") from None


def _provenance(result, definition):
    mappings = {mapping["destination"]: mapping for mapping in definition["mappings"]}
    entries = []
    for record, origins in zip(result["records"], result["origins"], strict=True):
        fields = {
            "/" + destination.replace(".", "/"): {
                "source_field": mappings[destination]["source"],
                "value_from": value_from,
                "transforms": [step["name"] for step in mappings[destination]["transforms"]],
            }
            for destination, value_from in origins.items()
        }
        entries.append(
            {
                "record_id": record["source"]["record_id"],
                "source": record["source"],
                "mapping": record["mapping"],
                "observation": record["observation"],
                "collected_at": record["collected_at"],
                "fields": fields,
            }
        )
    return entries


def _publish(files, directory):
    """Create `directory` with all files at once, owner-only. An existing one is never replaced."""
    try:
        directory.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        pending = Path(tempfile.mkdtemp(dir=directory.parent, prefix=".pending-"))  # mode 0700
        try:
            for name, document in files.items():
                descriptor = os.open(pending / name, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
                    json.dump(document, stream, sort_keys=True, separators=(",", ":"), allow_nan=False)
                    stream.flush()
                    os.fsync(stream.fileno())
            os.rename(pending, directory)  # fails on a directory that already holds evidence
        finally:
            shutil.rmtree(pending, ignore_errors=True)
    except OSError:
        raise ValueError("quality evidence could not be written") from None


def assess(result, definition, output: Path, *, stable_ids=False) -> list[str]:
    """Persist the evidence of `result` and return why it must not replace `output`, besides its errors.

    "count_drop": the source answered with fewer rows than the snapshot holds. A missing row is never taken
    as a deletion. Rejected rows count as answered; their errors hold the snapshot by themselves.
    "ids_missing", only where the profile says `stable_ids`: at least two and at least 10 % of the IDs in the snapshot
    are gone, whatever came in their place: another site, tenant or form of the key. The import has the same limit.
    """
    transaction = result["transaction_id"]
    if not api_mapping.TRANSACTION.fullmatch(transaction) or any(
        record["transaction_id"] != transaction for record in result["records"]
    ):
        raise ValueError("batch has no single valid transaction id")
    records, errors = result["records"], result["errors"]
    rejected = len({error["row"] for error in errors})
    prior = _prior_ids(output)
    missing = len(set(prior or ()) - {record["source"]["record_id"] for record in records})
    missing = max(0, missing - rejected)  # a rejected row has no ID here: it may be one of these
    holds = []
    if prior is not None:
        if len(records) + rejected < len(prior):
            holds.append("count_drop")
        if stable_ids and missing > 1 and missing * 10 >= len(prior):
            holds.append("ids_missing")
    files = {
        "receipt.json": {
            "transaction_id": transaction,
            "integration": definition["id"],
            "version": definition["version"],
            "profile": definition["profile"],
            "mappings": definition["mappings"],
            "counts": {
                "records": len(records),
                "rejected_rows": rejected,
                "prior_records": None if prior is None else len(prior),
                "missing_ids": missing,
            },
            "holds": holds,
            "warnings": result["warnings"],
        },
        "provenance.json": _provenance(result, definition),
        "quarantine.json": [
            {key: error[key] for key in ("row", "field", "reason")} for error in errors
        ],
    }
    if records and (holds or errors):
        files["records.json"] = records
    _publish(files, output.parent / "quality" / transaction)
    return holds
