"""Stage official YAML defaults offline. Usage: batch_config_migration.py catalog.json source new_output"""

import argparse
import hashlib
import json
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path, PureWindowsPath

import yaml

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from pymss._catalog_config import CatalogLoader, validate_catalog_config

TARGETS = {
    "apollo",
    "bandit",
    "bandit_v2",
    "bs_roformer",
    "htdemucs",
    "mdx23c",
    "mel_band_roformer",
    "scnet",
    "vr",
}


def child(mapping, key):
    if not isinstance(mapping, yaml.MappingNode):
        raise ValueError(f"expected a mapping containing {key}")
    matches = [v for k, v in mapping.value if k.value == key]
    if len(matches) > 1:
        raise ValueError(f"duplicate {key}")
    return matches[0] if matches else None


def rewrite(raw, *, model_types=()):
    text = raw.decode("utf-8")
    loader = CatalogLoader(text)
    try:
        root = loader.get_single_node()
        section = child(root, "inference")
        value = child(section, "batch_size")
        data = loader.construct_document(root)
    finally:
        loader.dispose()
    for model_type in model_types:
        validate_catalog_config(data, model_type)
    inference = data["inference"]
    old = inference.get("batch_size")
    if "batch_size" in inference and (type(old) is not int or old < 1):
        raise ValueError("invalid inference.batch_size")
    if old == 1:
        return old, raw

    # Use YAML character offsets to preserve comments, line endings and unrelated keys.
    start = section.start_mark.index
    if value is not None:
        start, end = value.start_mark.index, value.end_mark.index
        if not text[start:end].isdecimal() or start < section.start_mark.index:
            raise ValueError("indirect or non-decimal batch_size")
        replacement = "1"
    elif section.flow_style:
        start = end = start + 1
        replacement = "batch_size: 1" + (", " if section.value else "")
    else:
        end = start
        newline = "\r\n" if "\r\n" in text else "\n"
        replacement = "batch_size: 1" + newline + " " * section.start_mark.column

    updated = text[:start] + replacement + text[end:]
    result = yaml.load(updated, Loader=CatalogLoader)
    expected = {**data, "inference": {**inference, "batch_size": 1}}
    if result != expected or type(result["inference"]["batch_size"]) is not int:
        raise ValueError("unexpected semantic change")
    return old, updated.encode("utf-8")


def migrate(catalog_path: Path, source: Path, output: Path):
    catalog = json.loads(catalog_path.read_bytes())
    groups = defaultdict(list)
    no_config = []
    for model in catalog["models"]:
        if path := model.get("config_relpath"):
            groups[path].append(model)
        else:
            no_config.append(model["name"])

    output.mkdir(parents=True, exist_ok=False)
    records, review = [], []
    for path, models in sorted(groups.items()):
        row = dict(config_relpath=path, models=[m["name"] for m in models], model_type=models[0]["model_type"])
        try:
            relative = PureWindowsPath(path)
            if relative.anchor or ".." in relative.parts or relative.suffix not in {".yaml", ".yml"}:
                raise ValueError("invalid config path")
            raw = (source / path).read_bytes()
            digest = hashlib.sha256(raw).hexdigest()
            row.update(old_sha256=digest, old_size_bytes=len(raw))
            active = [m for m in models if m["supported"] and not m["model_type"].startswith("legacy_")]
            if not active:
                data = yaml.load(raw, Loader=CatalogLoader)
                inference = data.get("inference") if isinstance(data, dict) else None
                old = inference.get("batch_size") if isinstance(inference, dict) else None
                row.update(
                    status="skipped",
                    old_batch_size=old,
                    new_batch_size=old,
                    new_sha256=digest,
                    new_size_bytes=len(raw),
                )
                records.append(row)
                continue
            if active != models or any(m["model_type"] not in TARGETS for m in models):
                raise ValueError("unknown or mixed model support")
            if any(m.get("config_sha256") and m["config_sha256"] != digest for m in models):
                raise ValueError("source hash differs from catalog")
            old, candidate = rewrite(raw, model_types={model["model_type"] for model in active})
        except (OSError, ValueError, yaml.YAMLError) as exc:
            review.append({**row, "reason": str(exc)})
            continue

        target = output / "candidate" / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(candidate)
        new_hash = hashlib.sha256(candidate).hexdigest()
        row.update(
            status="changed" if raw != candidate else "unchanged",
            old_batch_size=old,
            new_batch_size=1,
            new_sha256=new_hash,
            new_size_bytes=len(candidate),
        )
        records.append(row)
        if raw != candidate:
            for model in models:
                history = model.setdefault("legacy_config_sha256", [])
                if digest not in history:
                    history.append(digest)
                model.update(config_sha256=new_hash, config_size_bytes=len(candidate))

    summary = dict(
        models=len(catalog["models"]),
        unique_configs=len(groups),
        without_config=len(no_config),
        review=len(review),
        **Counter(r["status"] for r in records),
    )
    for stage in ("old", "new"):
        summary[stage] = Counter(str(r[f"{stage}_batch_size"] or "missing") for r in records if r["status"] != "skipped")
    if summary.get("changed") and not review:
        catalog["updated_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    report = dict(summary=summary, records=records, review=review, without_config=no_config)
    outputs = [("config_batch_migration.json", report)]
    if not review:
        outputs.append(("catalog.json", catalog))
    for name, content in outputs:
        (output / name).write_text(json.dumps(content, ensure_ascii=False, indent=2) + "\n", encoding="utf-8", newline="\n")
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    for arg in ("catalog", "source", "output"):
        parser.add_argument(arg, type=Path)
    args = parser.parse_args()
    summary = migrate(args.catalog, args.source, args.output)
    print(json.dumps(summary, indent=2))
    raise SystemExit(int(bool(summary["review"])))
