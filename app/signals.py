import logging

from django.core.cache import cache
from django.db.models.signals import post_delete, post_save
from django.dispatch import receiver

from .models import ComplaintAttachment, Course
from .reference_data import COURSE_OPTIONS_CACHE_KEY

logger = logging.getLogger(__name__)


@receiver((post_save, post_delete), sender=Course, dispatch_uid="invalidate_course_options_cache")
def invalidate_course_options_cache(**kwargs):
    try:
        cache.delete(COURSE_OPTIONS_CACHE_KEY)
    except Exception as exc:
        logger.warning("Could not invalidate the course options cache: %s", exc)


@receiver(post_delete, sender=ComplaintAttachment, dispatch_uid="delete_complaint_attachment_file")
def delete_complaint_attachment_file(instance, **kwargs):
    if instance.file:
        instance.file.delete(save=False)
