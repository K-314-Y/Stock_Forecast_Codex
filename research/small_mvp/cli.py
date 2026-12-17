"""Offline CLI. All writes are confined to this package's ignored local_results."""

from __future__ import annotations

import argparse
import sys
from dataclasses import asdict

from . import CONTRACT_VERSION
from .artifacts import (append_forward, confined, immutable_json, implementation_hash,
                        named_folder, sha256_file)
from .core import Config, develop, evaluate_holdout, forward_record, verify_freeze
from .data import ContractError, load_dataset, read_json
from .synthetic import generate


def run_experiment(dataset_name: str, run_name: str, config: Config) -> dict:
    dataset_folder = named_folder("datasets", dataset_name)
    data = load_dataset(dataset_folder)
    code_hash = implementation_hash()
    output = named_folder("runs", run_name, create=True)
    if (output / "freeze.json").exists():
        freeze = read_json(confined(output / "freeze.json"))
        verify_freeze(freeze, data, code_hash)
        if freeze["config"] != asdict(config):
            raise ContractError("immutable output conflict: frozen config differs")
        if not all((output / name).exists() for name in ("report.json", "manifest.json")):
            raise ContractError("incomplete immutable run; retain evidence and use a new run name")
        manifest = read_json(confined(output / "manifest.json"))
        if (manifest.get("input_sha256") != data.input_hashes or manifest.get("dataset_name") != dataset_name
                or manifest.get("freeze_id") != freeze["freeze_id"]
                or manifest.get("outputs_sha256") != {n: sha256_file(confined(output / n))
                                                      for n in ("freeze.json", "report.json")}):
            raise ContractError("immutable run input/output integrity conflict")
        report = read_json(confined(output / "report.json"))
        # An identical completed run is read-only: no fit or holdout re-evaluation.
        return run_summary(run_name, output, freeze, report)
    freeze, development = develop(data, config, code_hash)
    # Freeze is durably written before any holdout simulation is invoked.
    immutable_json(output / "freeze.json", freeze)
    report = evaluate_holdout(data, freeze, development)
    immutable_json(output / "report.json", report)
    manifest = {
        "contract_version": CONTRACT_VERSION, "execution_mode": "OFFLINE_RESEARCH_ONLY",
        "dataset_name": dataset_name, "input_sha256": data.input_hashes,
        "implementation_sha256": code_hash, "config": freeze["config"], "freeze_id": freeze["freeze_id"],
        "python_version": sys.version.split()[0],
        "outputs_sha256": {n: sha256_file(output / n) for n in ("freeze.json", "report.json")},
        "provider_provenance": {k: data.source[k] for k in
                                ("provider", "price_basis", "adjustment_basis", "retrieved_at",
                                 "provider_data_through", "available_at", "pit_verified", "synthetic",
                                 "rights_evidence", "universe_as_of", "universe_evidence",
                                 "calendar_evidence", "split_coverage_evidence")},
        "holdout_used_for_selection_or_refit": False, "network_calls": 0,
    }
    immutable_json(output / "manifest.json", manifest)
    return run_summary(run_name, output, freeze, report)


def run_summary(run_name, output, freeze, report) -> dict:
    return {"run": run_name, "output": str(output), "freeze_id": freeze["freeze_id"],
            "evaluation_status": report["evaluation_status"], "holdout_raw_coverage": report["holdout_raw_coverage"],
            "selected_model": freeze["model"]["kind"], "validation_chose_no_trade": freeze["abstain_all"],
            "holdout_conservative": {k: v for k, v in report["holdout"]["conservative"].items() if k != "days"}}


def parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(description=__doc__)
    commands = root.add_subparsers(dest="command", required=True)
    demo = commands.add_parser("demo", help="generate invented data, fit, freeze, evaluate and append one replay")
    demo.add_argument("--name", default="demo")
    fixture = commands.add_parser("generate", help="generate invented local CSV/source/event fixtures")
    fixture.add_argument("--dataset", required=True)
    fixture.add_argument("--sessions", type=int, default=220)
    fixture.add_argument("--tickers", type=int, default=10)
    run = commands.add_parser("run", help="fit train only, select on validation, freeze, then evaluate holdout")
    run.add_argument("--dataset", required=True)
    run.add_argument("--run", required=True)
    run.add_argument("--train-end", required=True)
    run.add_argument("--validation-end", required=True)
    run.add_argument("--fee-per-side", default="0")
    run.add_argument("--signal-threshold", type=float, default=0.0005)
    forward = commands.add_parser("forward", help="append a frozen OFFLINE replay; never calls fit")
    forward.add_argument("--dataset", required=True)
    forward.add_argument("--run", required=True)
    forward.add_argument("--as-of", required=True)
    forward.add_argument("--target-session", required=True)
    return root


def main(argv=None) -> int:
    args = parser().parse_args(argv)
    try:
        if args.command == "generate":
            folder = named_folder("datasets", args.dataset, create=True)
            result = generate(folder, sessions_count=args.sessions, tickers_count=args.tickers)
            result.update(dataset=args.dataset, output=str(folder))
        elif args.command == "run":
            result = run_experiment(args.dataset, args.run,
                                    Config(args.train_end, args.validation_end, args.fee_per_side, args.signal_threshold))
        elif args.command == "demo":
            dataset_folder = named_folder("datasets", args.name, create=True)
            info = generate(dataset_folder)
            result = run_experiment(args.name, args.name, Config(info["train_end"], info["validation_end"]))
            data = load_dataset(dataset_folder)
            output = named_folder("runs", args.name)
            freeze = read_json(confined(output / "freeze.json"))
            index = data.sessions.index(info["validation_end"])
            record = forward_record(data, freeze, data.sessions[index], data.sessions[index + 1], implementation_hash())
            result["forward_record_created"] = append_forward(output, record)
        else:
            data = load_dataset(named_folder("datasets", args.dataset))
            output = named_folder("runs", args.run)
            freeze = read_json(confined(output / "freeze.json"))
            record = forward_record(data, freeze, args.as_of, args.target_session, implementation_hash())
            created = append_forward(output, record)
            result = {"run": args.run, "target_session": args.target_session, "created": created,
                      "mode": record["mode"], "forward_eligible": False}
        from .data import canonical
        sys.stdout.write(canonical(result).decode())
        return 0
    except (ContractError, OSError) as exc:
        # Local operational errors only; no external response or credential content exists.
        print(f"small_mvp: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
