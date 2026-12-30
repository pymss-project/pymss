import re


DEFAULT_BATCH_SIZE = 1


def parse_batch_size(value: object) -> int | None:
    """Parse an override without confusing an inherited value with an explicit 1."""
    if value is None:
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text or text.lower() == "default":
            return None
        if re.fullmatch(r"[+]?[0-9]+(?:\.0*)?", text):
            value = int(text.partition(".")[0])
    if isinstance(value, float) and value.is_integer():
        value = int(value)
    if type(value) is not int or value <= 0:
        raise ValueError(f"batch_size must be 'Default' or a positive integer, got {value!r}")
    return value


def resolve_batch_size(value: object) -> int:
    """Apply the runtime default only after all higher-priority values are resolved."""
    return parse_batch_size(value) or DEFAULT_BATCH_SIZE


def normalize_batch_override(params: dict) -> dict:
    """Drop inheritance markers before merging a higher-priority parameter set."""
    overrides = dict(params)
    batch = parse_batch_size(overrides.pop("batch_size", None))
    if batch is not None:
        overrides["batch_size"] = batch
    return overrides
