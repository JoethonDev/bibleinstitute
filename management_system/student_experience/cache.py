"""Student-experience cache invalidation shared by models and the mode resolver.

This module imports no models, so ``models.py`` can import it at the top without
a models -> student_experience -> models cycle.
"""

import logging

from django.core.cache import cache

from .constants import STUDENT_EXPERIENCE_SETTINGS_CACHE_KEY

logger = logging.getLogger(__name__)


def invalidate_student_experience_mode_cache() -> None:
    try:
        cache.delete(STUDENT_EXPERIENCE_SETTINGS_CACHE_KEY)
    except Exception:
        logger.warning("Could not invalidate the student experience mode cache.")
