#!/usr/bin/env python3
"""Build/merge model catalog entries from checkpoint + yaml config pairs.

Automates what used to be manual research per model:
- architecture detected from yaml model-section signature fields
- target_stem from training.target_instrument / training.instruments / model.sources
- size_bytes and sha256 computed from the checkpoint file
- category fields taken from the catalog entries stored in the same directory
- author / publish_date cannot be derived; passed via CLI or left as TBD markers

Rescanning a model already in the catalog refreshes only file-derived fields
(relpath, config_relpath, size_bytes, sha256). Curated fields (author,
publish_date, target_stem, categories) are filled only when missing, unless the
meta json sets them explicitly.

Usage:
    python tools/build_model_catalog.py scan <dir> [--author NAME] [--date YYYY-MM-DD] [--check]
    python tools/build_model_catalog.py scan <dir> --meta meta.json [--check]

Scan mode walks <dir> recursively; every *.ckpt|*.pth|*.th file is a candidate
model. Use a same-stem YAML or the existing catalog config when absent. Directory layout
relative to <dir> becomes the relpath and drives category mapping.

With --check the merged catalog is NOT written; a diff report prints to stdout.
Meta json may supply per-file overrides:
    {"<relpath or filename>": {"author": "...", "publish_date": "...", "target_stem": "...",
                               "primary_category": "...", "primary_category_cn": "...",
                               "secondary_category": "...", "secondary_category_cn": "..."}}
A model in a directory without catalog entries needs the four category fields.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import posixpath
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import yaml

CATALOG_PATH = Path(__file__).resolve().parent.parent / "pymss" / "resources" / "model_catalog.json"

MODEL_SUFFIXES = {".ckpt", ".pth", ".th", ".chpt", ".pt"}

# --- tolerant yaml loader (MSST configs use !!python/tuple) ---


class MSSTLoader(yaml.SafeLoader):
    pass


def _unknown_constructor(loader, tag_suffix, node):
    if isinstance(node, yaml.SequenceNode):
        return loader.construct_sequence(node)
    if isinstance(node, yaml.MappingNode):
        return loader.construct_mapping(node)
    return loader.construct_scalar(node)


MSSTLoader.add_multi_constructor("tag:yaml.org,2002:python/", _unknown_constructor)


def load_msst_yaml(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        data = yaml.load(f, Loader=MSSTLoader)
    return data if isinstance(data, dict) else {}


# --- architecture detection (validated against 356 legacy configs) ---
# num_bands          -> mel_band_roformer (156/356)
# freqs_per_bands    -> bs_roformer       (109/356)
# band_SR/band_stride-> scnet             (25/356)
# num_scales/num_subbands -> mdx23c       (17/356)
# num_stems+nfft no roformer feats        -> demucs-ish / other -> unknown


def detect_architecture(model_cfg: dict) -> str:
    if not isinstance(model_cfg, dict) or not model_cfg:
        return "unknown"
    if "freqs_per_bands" in model_cfg:
        return "bs_roformer"
    if "num_bands" in model_cfg:
        return "mel_band_roformer"
    if "band_SR" in model_cfg or "band_stride" in model_cfg:
        return "scnet"
    if "num_scales" in model_cfg or "num_subbands" in model_cfg:
        return "mdx23c"
    if "nfft" in model_cfg and "num_dplayer" in model_cfg:
        return "scnet"
    if "bandit" in str(model_cfg.get("type", "")).lower():
        return "bandit"
    return "unknown"


def detect_target_stem(cfg: dict) -> str:
    training = cfg.get("training") or {}
    model_cfg = cfg.get("model") or {}
    target = training.get("target_instrument")
    instruments = training.get("instruments")
    sources = model_cfg.get("sources")
    if isinstance(target, str) and target:
        if isinstance(instruments, list) and len(instruments) > 1:
            others = [str(i) for i in instruments if str(i) != target]
            if others:
                return f"{target}/{'/'.join(others)}"
        return str(target)
    if isinstance(instruments, list) and instruments:
        return "/".join(str(i) for i in instruments)
    if isinstance(sources, list) and sources:
        return "/".join(str(s) for s in sources)
    return ""


# --- category mapping from repo directory layout ---
# The catalog is the source of truth: each model directory maps to the
# category labels most commonly used by the entries already stored in it.

CategoryLabels = tuple[str, str, str, str]


def category_index(catalog: dict) -> dict[str, CategoryLabels]:
    counts: dict[str, Counter] = defaultdict(Counter)
    for item in catalog["models"]:
        labels = (
            item.get("primary_category", ""),
            item.get("primary_category_cn", ""),
            item.get("secondary_category", ""),
            item.get("secondary_category_cn", ""),
        )
        counts[posixpath.dirname(item["relpath"])][labels] += 1
    return {directory: counter.most_common(1)[0][0] for directory, counter in counts.items()}


def categories_for(relpath: str, index: dict[str, CategoryLabels]) -> CategoryLabels | None:
    directory = posixpath.dirname(relpath)
    while directory:
        if directory in index:
            return index[directory]
        directory = posixpath.dirname(directory)
    return index.get("")


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


CATEGORY_FIELDS = ("primary_category", "primary_category_cn", "secondary_category", "secondary_category_cn")
# Fields measured from the files themselves; always refreshed on rescans.
FILE_FIELDS = ("relpath", "config_relpath", "size_bytes", "sha256")
# Curated fields: rescans only fill them when the catalog has no value yet,
# unless the meta json sets them explicitly.
CURATED_FIELDS = ("author", "publish_date", "target_stem", *CATEGORY_FIELDS)
PLACEHOLDER = "TBD"


def file_meta_for(meta: dict, relpath: str, name: str) -> dict:
    return meta.get(relpath) or meta.get(name) or {}


def read_config(path: Path, compute_hash: bool) -> tuple[dict, dict]:
    try:
        cfg = load_msst_yaml(path)
    except Exception as exc:
        print(f"  warn: yaml parse failed for {path.name}: {exc}", file=sys.stderr)
        cfg = {}
    metadata = {}
    if compute_hash:
        metadata = {"config_sha256": sha256_file(path), "config_size_bytes": path.stat().st_size}
    return cfg, metadata


def build_entry(model_path: Path, relpath: str, config_relpath: str, cfg: dict, file_meta: dict,
                categories: CategoryLabels | None, default_author: str, default_date: str,
                compute_hash: bool) -> dict:
    name = model_path.name
    model_cfg = cfg.get("model") or {}
    audio_cfg = cfg.get("audio") or {}
    arch = detect_architecture(model_cfg)
    stem = detect_target_stem(cfg)

    entry = {
        "name": name,
        "aliases": [name, name.rsplit(".", 1)[0]],
        "model_type": arch,
        "architecture": arch,
        "supported": arch != "unknown",
        "unsupported_reason": "" if arch != "unknown" else "architecture not detected from config",
        "relpath": relpath,
        "config_relpath": config_relpath,
        "auxiliary_relpaths": [],
        "size_bytes": model_path.stat().st_size,
        **dict(zip(CATEGORY_FIELDS, categories or ("", "", "", ""))),
        "target_stem": stem,
        "publish_date": default_date or PLACEHOLDER,
        "author": default_author or PLACEHOLDER,
    }
    entry.update({key: file_meta[key] for key in CURATED_FIELDS if file_meta.get(key)})
    if compute_hash:
        entry["sha256"] = sha256_file(model_path)
    notes = []
    if audio_cfg.get("chunk_size"):
        notes.append(f"chunk={audio_cfg['chunk_size']}")
    if audio_cfg.get("sample_rate"):
        notes.append(f"sr={audio_cfg['sample_rate']}")
    if notes:
        entry["notes"] = " ".join(notes)
    return entry


def scan(root: Path, catalog: dict, meta: dict, author: str, date: str, compute_hash: bool) -> tuple[list[dict], list[str]]:
    index = category_index(catalog)
    known = {item["name"]: item for item in catalog["models"]}
    configs = {}
    out, uncategorized = [], []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in MODEL_SUFFIXES:
            continue
        if ".src." in path.name or path.name.endswith(".part"):
            continue
        relpath = path.relative_to(root).as_posix()
        stem_yaml = path.with_suffix(".yaml")
        config_relpath = known.get(path.name, {}).get("config_relpath", "")
        if stem_yaml.is_file():
            config_relpath = stem_yaml.relative_to(root).as_posix()
        if config_relpath and config_relpath not in configs:
            config = root / config_relpath
            configs[config_relpath] = read_config(config, compute_hash) if config.is_file() else None
        config_data = configs.get(config_relpath)
        cfg, metadata = config_data or ({}, {})
        file_meta = file_meta_for(meta, relpath, path.name)
        categories = categories_for(relpath, index)
        if path.name not in known and categories is None and not all(file_meta.get(key) for key in CATEGORY_FIELDS):
            uncategorized.append(relpath)
        entry = build_entry(path, relpath, config_relpath, cfg, file_meta, categories, author, date, compute_hash)
        entry.update(metadata)
        out.append(entry)
        print(f"  {relpath}: arch={entry['architecture']} stem={entry['target_stem']!r} cfg={'yes' if config_data else 'NO'}")
    return out, uncategorized


def _is_missing(value) -> bool:
    return value in (None, "", PLACEHOLDER)


def merge_into_catalog(catalog: dict, new_entries: list[dict], meta: dict, check: bool) -> None:
    by_name = {m["name"]: m for m in catalog["models"]}
    added, updated, unchanged = [], [], []
    pending = {}
    config_metadata = {}
    for entry in new_entries:
        if entry.get("config_sha256"):
            config_metadata[entry["config_relpath"]] = {
                key: entry[key] for key in ("config_sha256", "config_size_bytes")
            }
        existing = by_name.get(entry["name"])
        if existing is None:
            catalog["models"].append(entry)
            added.append(entry["name"])
            continue
        explicit = file_meta_for(meta, entry["relpath"], entry["name"])
        # An empty value means the scan found nothing (e.g. no sibling yaml);
        # keep the catalog value instead of clearing it.
        changes = {key: entry[key] for key in FILE_FIELDS if entry.get(key)}
        for key in CURATED_FIELDS:
            if explicit.get(key) or (_is_missing(existing.get(key)) and not _is_missing(entry.get(key))):
                changes[key] = entry[key]
        pending[entry["name"]] = changes

    # A partial scan can refresh a YAML shared with checkpoints outside the scan.
    for name, existing in by_name.items():
        changes = pending.get(name, {})
        config_relpath = changes.get("config_relpath", existing.get("config_relpath"))
        if config_relpath in config_metadata:
            changes.update(config_metadata[config_relpath])
        elif name not in pending:
            continue
        diff_keys = [key for key, value in changes.items() if existing.get(key) != value]
        if diff_keys:
            existing.update({key: changes[key] for key in diff_keys})
            updated.append((name, diff_keys))
        else:
            unchanged.append(name)

    catalog["model_count"] = len(catalog["models"])
    catalog["supported_count"] = sum(1 for m in catalog["models"] if m.get("supported"))
    catalog["unsupported_count"] = catalog["model_count"] - catalog["supported_count"]

    print(f"\nmerge result: +{len(added)} added, ~{len(updated)} updated, ={len(unchanged)} unchanged")
    for name in added:
        print(f"  + {name}")
    for name, keys in updated:
        print(f"  ~ {name} (changed: {', '.join(keys)})")

    if check:
        print("\n--check mode: catalog NOT written")
        return
    if added or updated:
        # Revision used by pymss.catalog_remote to order downloaded catalogs
        # against the packaged one.
        catalog["updated_at"] = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    CATALOG_PATH.write_text(json.dumps(catalog, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"catalog written: {CATALOG_PATH}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    scan_p = sub.add_parser("scan", help="scan a directory of model files")
    scan_p.add_argument("directory", type=Path)
    scan_p.add_argument("--author", default="", help="default author for entries without meta override")
    scan_p.add_argument("--date", default="", help="default publish date YYYY-MM-DD")
    scan_p.add_argument("--meta", type=Path, help="json with per-file metadata overrides")
    scan_p.add_argument("--check", action="store_true", help="report only, do not write catalog")
    scan_p.add_argument("--no-hash", action="store_true", help="skip sha256 computation (faster for large trees)")
    args = parser.parse_args()

    if args.command == "scan":
        meta = {}
        if args.meta:
            meta = json.loads(args.meta.read_text(encoding="utf-8"))
        catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
        print(f"scanning {args.directory} ...")
        entries, uncategorized = scan(args.directory, catalog, meta, args.author, args.date, not args.no_hash)
        if not entries:
            print("no model files found")
            return 1
        if uncategorized:
            print("\nno catalog category matches these directories; set "
                  f"{', '.join(CATEGORY_FIELDS)} for them in --meta:", file=sys.stderr)
            for relpath in uncategorized:
                print(f"  {relpath}", file=sys.stderr)
            return 1
        merge_into_catalog(catalog, entries, meta, args.check)
    return 0


if __name__ == "__main__":
    sys.exit(main())
