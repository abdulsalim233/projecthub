from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.utils.deconstruct import deconstructible


@deconstructible
class PrivateComplaintStorage(FileSystemStorage):
    def __init__(self):
        super().__init__(location=settings.PRIVATE_UPLOAD_ROOT)

    def url(self, name):
        raise ValueError("Complaint attachments are private and have no public URL.")
