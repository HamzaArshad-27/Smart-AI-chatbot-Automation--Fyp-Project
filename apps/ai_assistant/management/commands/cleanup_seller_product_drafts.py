"""Explicit retention cleanup; deletes drafts, never their created products."""
import logging

from django.core.management.base import BaseCommand
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from apps.ai_assistant.models import SellerProductDraft

logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = 'List expired seller product drafts; add --execute to remove their private uploads and draft records.'

    def add_arguments(self, parser):
        parser.add_argument('--execute', action='store_true')
        parser.add_argument('--limit', type=int, default=100)

    def handle(self, *args, **options):
        now = timezone.now()
        rows = SellerProductDraft.objects.filter(expires_at__lte=now).filter(
            Q(operation_token='') | Q(operation_expires_at__lte=now)).order_by('pk')
        ids = list(rows.values_list('pk', flat=True)[:max(0, options['limit'])])
        if not options['execute']:
            self.stdout.write(f'{len(ids)} expired drafts eligible; no records or files changed.')
            return
        removed = 0
        for draft_id in ids:
            with transaction.atomic():
                draft = SellerProductDraft.objects.select_for_update().filter(pk=draft_id, expires_at__lte=now).first()
                if not draft or (draft.operation_token and draft.operation_expires_at and draft.operation_expires_at > now):
                    continue
                storage, name = draft.uploaded_image.storage, draft.uploaded_image.name
                # Delete the file first: storage failures leave the row recoverable.
                if name:
                    storage.delete(name)
                for image in draft.images.all():
                    if image.image.name and image.image.name != name:
                        image.image.storage.delete(image.image.name)
                draft.delete()
                removed += 1
        logger.info('Expired seller drafts removed count=%s', removed)
        self.stdout.write(f'Removed {removed} expired drafts. Created products were retained.')
