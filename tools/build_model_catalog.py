#!/usr/bin/env python3
"""Build/merge model catalog entries from checkpoint + yaml config pairs.

Automates what used to be manual research per model:
- architecture detected from yaml model-section signature fields
- target_stem from training.target_instrument / training.instruments / model.sources
- size_bytes and sha256 computed from the checkpoint file
- category fields derived from the repo directory layout (directory-is-catalog)
- author / publish_date cannot be derived; passed via CLI or left as TBD markers

Usage:
    python tools/build_model_catalog.py scan <dir> [--author NAME] [--date YYYY-MM-DD] [--check]
    python tools/build_model_catalog.py scan <dir> --meta meta.json [--check]

Scan mode walks <dir> recursively; every *.ckpt|*.pth|*.th file is a candidate
model. A sibling *.yaml with the same stem is its config. Directory layout
relative to <dir> becomes the relpath and drives category mapping.

With --check the merged catalog is NOT written; a diff report prints to stdout.
Meta json may supply per-file overrides:
    {"<relpath or filename>": {"author": "...", "publish_date": "...", "target_stem": "..."}}
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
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

CATEGORY_MAP = {
    "vocal/vocal_extraction": ("vocal", "人声", "vocal_extraction", "人声提取"),
    "vocal/vocal_instrumental_dual": ("vocal", "人声", "vocal_instrumental_dual", "人声/伴奏双输出"),
    "vocal/duet_vocal": ("vocal", "人声", "duet_vocal", "双人声分离"),
    "vocal/speech_vocal": ("vocal", "人声", "speech_vocal", "语音/歌声分离"),
    "vocal/vocal_gender_chorus": ("vocal", "人声", "vocal_gender_chorus", "性别/合唱人声"),
    "vocal/aspiration_breath": ("vocal", "人声", "aspiration_breath", "气声/呼吸声"),
    "karaoke": ("karaoke", "卡拉OK", "", ""),
    "instrumental": ("instrumental", "伴奏", "", ""),
    "music_stems/four_stem": ("music_stems", "乐器分轨", "four_stem", "四轨分轨"),
    "music_stems/six_stem": ("music_stems", "乐器分轨", "six_stem", "六轨分轨"),
    "music_stems/mega_53_stems": ("music_stems", "乐器分轨", "mega_53_stems", "53 乐器分轨"),
    "music_stems/drum_stems": ("music_stems", "乐器分轨", "drum_stems", "鼓组分轨"),
    "single_instrument/guitar": ("single_instrument", "单乐器", "guitar", "吉他"),
    "single_instrument/strings": ("single_instrument", "单乐器", "strings", "弦乐"),
    "single_instrument/wind": ("single_instrument", "单乐器", "wind", "管乐"),
    "single_instrument/drums_percussion": ("single_instrument", "单乐器", "drums_percussion", "鼓/打击乐"),
    "cleanup/audio_restoration": ("cleanup", "音频清理/修复", "audio_restoration", "音频/人声修复"),
    "cleanup/crowd_removal": ("cleanup", "音频清理/修复", "crowd_removal", "现场观众声消除"),
    "cleanup/noise_bleed_control": ("cleanup", "音频清理/修复", "noise_bleed_control", "噪声/串音抑制"),
    "reverb_echo_control/dereverb": ("reverb_echo_control", "混响/回声控制", "dereverb", "去混响"),
    "reverb_echo_control/dereverb_deecho": ("reverb_echo_control", "混响/回声控制", "dereverb_deecho", "去混响去回声"),
    "spatial/mono_stereo_duality": ("spatial", "空间/立体声", "mono_stereo_duality", "单声道/立体声分离"),
    "spatial/phantom_center_wide": ("spatial", "空间/立体声", "phantom_center_wide", "中央/宽声像提取"),
    "experimental_general": ("experimental_general", "实验性/通用", "", ""),
    "legacy_models": ("legacy_models", " legacy", "", ""),
    "legacy_vr": ("legacy_vr", "legacy VR", "", ""),
    "special": ("special", "特殊用途", "", ""),
}


def categories_for(relpath: str) -> tuple[str, str, str, str]:
    best = ("experimental_general", "实验性/通用", "", "")
    best_len = -1
    for prefix, cats in CATEGORY_MAP.items():
        if relpath.startswith(prefix + "/") or relpath.startswith(prefix) and "/" not in relpath[len(prefix):]:
            if len(prefix) > best_len:
                best = cats
                best_len = len(prefix)
    return best


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def build_entry(model_path: Path, relpath: str, config_path: Path | None, meta: dict, default_author: str, default_date: str, compute_hash: bool) -> dict:
    name = model_path.name
    cfg = {}
    if config_path and config_path.is_file():
        try:
            cfg = load_msst_yaml(config_path)
        except Exception as exc:
            print(f"  warn: yaml parse failed for {config_path.name}: {exc}", file=sys.stderr)
    model_cfg = cfg.get("model") or {}
    audio_cfg = cfg.get("audio") or {}
    arch = detect_architecture(model_cfg)
    stem = detect_target_stem(cfg)

    file_meta = meta.get(relpath) or meta.get(name) or {}
    primary, primary_cn, secondary, secondary_cn = categories_for(relpath)

    entry = {
        "name": name,
        "aliases": [name, name.rsplit(".", 1)[0]],
        "model_type": arch,
        "architecture": arch,
        "supported": arch != "unknown",
        "unsupported_reason": "" if arch != "unknown" else "architecture not detected from config",
        "relpath": relpath,
        "config_relpath": relpath.rsplit(".", 1)[0] + ".yaml" if config_path else "",
        "auxiliary_relpaths": [],
        "size_bytes": model_path.stat().st_size,
        "primary_category": primary,
        "primary_category_cn": primary_cn,
        "secondary_category": secondary,
        "secondary_category_cn": secondary_cn,
        "target_stem": file_meta.get("target_stem") or stem,
        "publish_date": file_meta.get("publish_date") or default_date or "TBD",
        "author": file_meta.get("author") or default_author or "TBD",
    }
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


def scan(root: Path, meta: dict, author: str, date: str, compute_hash: bool) -> list[dict]:
    entries = []
    for path in sorted(root.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in MODEL_SUFFIXES:
            continue
        if ".src." in path.name or path.name.endswith(".part"):
            continue
        relpath = path.relative_to(root).as_posix()
        stem_yaml = path.with_suffix(".yaml")
        config = stem_yaml if stem_yaml.is_file() else None
        entries.append((path, relpath, config))

    out = []
    for path, relpath, config in entries:
        entry = build_entry(path, relpath, config, meta, author, date, compute_hash)
        out.append(entry)
        print(f"  {relpath}: arch={entry['architecture']} stem={entry['target_stem']!r} cfg={'yes' if config else 'NO'}")
    return out


def merge_into_catalog(new_entries: list[dict], check: bool) -> None:
    catalog = json.loads(CATALOG_PATH.read_text(encoding="utf-8"))
    by_name = {m["name"]: m for m in catalog["models"]}
    added, updated, unchanged = [], [], []
    for entry in new_entries:
        existing = by_name.get(entry["name"])
        if existing is None:
            catalog["models"].append(entry)
            added.append(entry["name"])
        elif json.dumps({k: existing.get(k) for k in entry}, sort_keys=True) != json.dumps(entry, sort_keys=True):
            diff_keys = [k for k in entry if existing.get(k) != entry[k]]
            existing.update(entry)
            updated.append((entry["name"], diff_keys))
        else:
            unchanged.append(entry["name"])

    catalog["model_count"] = len(catalog["models"])
    catalog["supported_count"] = sum(1 for m in catalog["models"] if m.get("supported"))

    print(f"\nmerge result: +{len(added)} added, ~{len(updated)} updated, ={len(unchanged)} unchanged")
    for name in added:
        print(f"  + {name}")
    for name, keys in updated:
        print(f"  ~ {name} (changed: {', '.join(keys)})")

    if check:
        print("\n--check mode: catalog NOT written")
        return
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
        print(f"scanning {args.directory} ...")
        entries = scan(args.directory, meta, args.author, args.date, not args.no_hash)
        if not entries:
            print("no model files found")
            return 1
        merge_into_catalog(entries, args.check)
    return 0


if __name__ == "__main__":
    sys.exit(main())
