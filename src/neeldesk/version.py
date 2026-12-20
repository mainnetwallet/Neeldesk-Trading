"""Single source of truth for the NEELDESK code version.

The version participates in the ``preflight`` configuration hash, so any code
change that alters trading behaviour must bump it (see DECISIONS.md D-14).
"""

from __future__ import annotations

__version__ = "1.0.0"
CODE_VERSION = f"neeldesk-{__version__}"

__all__ = ["CODE_VERSION", "__version__"]
