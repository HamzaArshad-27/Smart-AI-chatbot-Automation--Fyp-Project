"""Decode and re-encode uploads; temporary images are never public media."""
import io
import uuid
import warnings
from pathlib import Path

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured, ValidationError
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from PIL import Image, ImageOps, UnidentifiedImageError

FORMATS = {'JPEG': ('jpg', 'image/jpeg'), 'PNG': ('png', 'image/png'), 'WEBP': ('webp', 'image/webp')}
EXTENSIONS = {'JPEG': {'jpg', 'jpeg', 'jfif', 'jpe'}, 'PNG': {'png'}, 'WEBP': {'webp'}}


def draft_storage():
    location = Path(settings.AI_PRODUCT_DRAFT_ROOT).resolve()
    if location.is_relative_to(Path(settings.MEDIA_ROOT).resolve()) or location.is_relative_to(Path(settings.STATIC_ROOT).resolve()):
        raise ImproperlyConfigured('AI_PRODUCT_DRAFT_ROOT must be outside public media and static directories.')
    return FileSystemStorage(location=location)


def validate_product_image(upload):
    limit = settings.AI_PRODUCT_MAX_IMAGE_MB * 1024 * 1024
    if not upload:
        raise ValidationError('No image was received. Select the image again and retry.')
    if upload.size > limit:
        raise ValidationError(f'Choose an image smaller than {settings.AI_PRODUCT_MAX_IMAGE_MB} MB.')
    suffix = Path(upload.name).suffix.lower().lstrip('.')
    if suffix and suffix not in set().union(*EXTENSIONS.values()):
        raise ValidationError(f'The received file "{upload.name}" has extension .{suffix}. Choose a JPG, PNG, or WEBP image.')
    claimed_type = getattr(upload, 'content_type', None)
    claimed_type = {'image/jpg': 'image/jpeg', 'image/pjpeg': 'image/jpeg',
                    'application/octet-stream': None}.get(claimed_type, claimed_type)
    if claimed_type and claimed_type not in {v[1] for v in FORMATS.values()}:
        raise ValidationError('The upload must have an image MIME type.')
    upload.seek(0)
    raw = upload.read(limit + 1)
    if len(raw) > limit:
        raise ValidationError('Image exceeds the upload limit.')
    try:
        with warnings.catch_warnings():
            warnings.simplefilter('error', Image.DecompressionBombWarning)
            with Image.open(io.BytesIO(raw)) as source:
                fmt = source.format
                if fmt not in FORMATS or source.width * source.height > settings.AI_PRODUCT_MAX_IMAGE_PIXELS:
                    raise ValidationError('Unsupported image or image dimensions are too large.')
                ext, mime = FORMATS[fmt]
                # Missing filenames/extensions are common for pasted/Blob uploads.
                # Decoding and canonical re-encoding determine the stored format.
                if suffix and suffix not in EXTENSIONS[fmt]:
                    raise ValidationError('Image contents do not match its extension.')
                if claimed_type and claimed_type != mime:
                    raise ValidationError('Image contents do not match its MIME type.')
                source.verify()
            with Image.open(io.BytesIO(raw)) as source:
                image = ImageOps.exif_transpose(source)
                image.load()
                output = io.BytesIO()
                image.convert('RGB' if fmt == 'JPEG' else 'RGBA').save(output, format=fmt)
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValidationError('The file could not be decoded as a safe product image.') from exc
    if output.tell() > limit:
        raise ValidationError('Decoded image exceeds the upload limit.')
    result = ContentFile(output.getvalue(), name=f'{uuid.uuid4().hex}.{ext}')
    result.content_type = mime
    return result
