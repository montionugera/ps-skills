"""Fail-open sccache wiring for gate subprocesses: inject only when the cache volume and binary exist."""
import os
import shutil
from pathlib import Path


def apply_sccache_env(env: dict[str, str] | None = None, *,
                      cache_root: Path = Path("/Volumes/MontM2/dev-cache")) -> dict[str, str]:
    result = dict(os.environ if env is None else env)
    if result.get("RUSTC_WRAPPER") or result.get("PSRW_NO_SCCACHE") == "1":
        return result
    try:
        mounted = cache_root.is_dir()
    except OSError:
        return result
    binary = shutil.which("sccache", path=result.get("PATH")) if mounted else None
    if binary:
        result["RUSTC_WRAPPER"] = binary
        if not result.get("SCCACHE_DIR"):
            result["SCCACHE_DIR"] = str(cache_root / "sccache")
    return result
