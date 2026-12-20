"""All checks register themselves in base.REGISTRY when their module is imported."""

from . import common, group_replication, replication  # noqa: F401
from .base import REGISTRY, CheckContext, Issue, Node  # noqa: F401
