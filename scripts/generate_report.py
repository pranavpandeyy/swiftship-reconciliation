"""Bootstrap seed data, prove idempotent ingestion (2x load), and print exact metrics."""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from src.db import reset_db
from src.diagnosis import generate_ready_to_send_emails, get_top_3_diagnoses
from src.ingest import load_seed_dataset
from src.reconcile import run_reconciliation
from src.seed_data import generate_seed_files


def main() -> None:
    print("=== 1. Generating messy seed data ===")
    seed_counts = generate_seed_files()
    print(json.dumps(seed_counts, indent=2))

    print("\n=== 2. Initializing fresh SQLite DB ===")
    db_path = reset_db()
    print(f"DB initialized at: {db_path}")

    print("\n=== 3. Load #1 (initial messy batch) ===")
    load_1 = load_seed_dataset(db_path=db_path)
    print(json.dumps(load_1, indent=2))

    print("\n=== 4. Load #2 (re-running SAME batch to prove idempotency!) ===")
    load_2 = load_seed_dataset(db_path=db_path)
    print(json.dumps(load_2, indent=2))
    assert all(r["inserted"] == 0 for r in load_2), "Idempotency check FAILED!"

    print("\n=== 5. Reconciliation Summary ===")
    summary = run_reconciliation(db_path=db_path)
    print(json.dumps(summary, indent=2))

    print("\n=== 6. Top 3 Diagnoses (Grounded) ===")
    diagnoses = get_top_3_diagnoses(db_path=db_path, use_llm=False)
    for idx, d in enumerate(diagnoses, 1):
        print(f"\n--- Diagnosis #{idx} ({d['order_id']} | {d['exception_type']} | ${d['dollar_impact_usd']:,.2f}) ---")
        print(d["text"])
        print("Grounding:", json.dumps(d["grounding"]))

    print("\n=== 7. Ready-to-Send Emails (Grounded) ===")
    emails = generate_ready_to_send_emails(db_path=db_path)
    for key, mail in emails.items():
        print(f"\n--- Email: {key} ---")
        print(f"To: {mail['to']}")
        print(f"Subject: {mail['subject']}")
        print(mail["body"])
        print("Grounding:", json.dumps(mail["grounding"]))


if __name__ == "__main__":
    main()
