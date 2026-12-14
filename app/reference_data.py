import logging

from django.core.cache import cache

from .models import Course


COURSE_OPTIONS_CACHE_KEY = "reference-data:course-options:v1"
COURSE_OPTIONS_CACHE_TIMEOUT = 300
logger = logging.getLogger(__name__)


def get_course_options():
    try:
        cached_options = cache.get(COURSE_OPTIONS_CACHE_KEY)
    except Exception as exc:
        logger.warning("Course options cache is unavailable; reading from the database: %s", exc)
        return list(Course.objects.order_by("name").values("id", "name"))

    if cached_options is not None:
        return cached_options

    options = list(Course.objects.order_by("name").values("id", "name"))
    try:
        cache.set(COURSE_OPTIONS_CACHE_KEY, options, timeout=COURSE_OPTIONS_CACHE_TIMEOUT)
    except Exception as exc:
        logger.warning("Could not cache course options: %s", exc)
    return options
