from __future__ import annotations

import os
import tempfile


os.environ.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
# Keep the suite deterministic: never fetch the remote catalog or reuse a user cache.
os.environ.setdefault("PYMSS_CATALOG_OFFLINE", "1")
os.environ.setdefault("PYMSS_CATALOG_CACHE_DIR", os.path.join(tempfile.gettempdir(), "pymss-test-catalog-cache"))
