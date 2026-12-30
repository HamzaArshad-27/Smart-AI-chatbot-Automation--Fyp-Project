"""Durable workflow boundaries, ownership, operation leases and idempotent confirmation."""
import logging
import uuid
from datetime import timedelta
from decimal import Decimal, ROUND_HALF_UP

from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import transaction
from django.http import Http404
from django.urls import reverse
from django.utils import timezone

from apps.ai_assistant.models import SellerProductDraft, SellerProductDraftImage
from apps.ai_assistant.seller_product_graph import seller_product_graph
from apps.ai_assistant.services.seller_draft_data import CONFIRMATIONS, SAVE_REQUESTS
from apps.products.models import Category
from apps.products.forms import ProductForm
from apps.core.currency import CURRENCY_RATES

logger = logging.getLogger(__name__)
STATE_KEYS = ('step', 'intent', 'missing_fields', 'uncertain_fields', 'proposed_category_id',
              'awaiting_field', 'ready_for_confirmation', 'last_response', 'reviewed_fields', 'manual_fields', 'image_review_required')


class DraftConflict(Exception):
    pass


def owned_draft(user, draft_id, lock=False):
    query = SellerProductDraft.objects.select_related('seller__company', 'seller__user', 'created_product')
    if lock:
        query = query.select_for_update(of=('self',))
    try:
        draft = query.get(pk=draft_id, user=user, seller__user=user,
                          company_id=user.seller_profile.company_id,
                          seller__company_id=user.seller_profile.company_id)
    except (SellerProductDraft.DoesNotExist, ValueError, TypeError):
        raise Http404('Draft not found')
    if draft.expires_at <= timezone.now() and draft.status not in {SellerProductDraft.Status.CREATED, SellerProductDraft.Status.SAVED}:
        raise DraftConflict('This draft expired. Start a new product draft.')
    return draft


def start_draft(user):
    seller = user.seller_profile
    draft = SellerProductDraft.objects.create(
        user=user, seller=seller, company=seller.company, currency=seller.company.currency,
        expires_at=timezone.now() + timedelta(days=settings.AI_PRODUCT_DRAFT_DAYS),
        conversation_state={'step': 'awaiting_image', 'messages': [], 'ready_for_confirmation': False,
                            'last_response': 'Upload a product image and I will prepare a draft. You can also enter name, category, description, price and stock manually.'},
    )
    logger.info('Draft created draft=%s seller=%s', draft.pk, seller.pk)
    return draft


def _preview_data(draft):
    product = draft.created_product
    if not product:
        return draft.confirmed_data
    # Saved products may have been edited through My Products. Preview their
    # current values before publishing, rather than showing a stale AI snapshot.
    data = {field: getattr(product, field) for field in ProductForm._meta.fields if field != 'category'}
    data['category'] = product.category_id
    rate = Decimal(str(CURRENCY_RATES.get(draft.currency, 1)))
    for field in ('price', 'compare_price', 'cost_per_item'):
        if data.get(field) is not None:
            data[field] = str((data[field] * rate).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP))
    data.update(product.attributes)
    return data


def serialize_draft(draft):
    from ..seller_product_graph import image_proposals

    state = draft.conversation_state
    product = draft.created_product
    proposals = image_proposals(draft.extracted_data)
    if state.get('proposed_category_id'):
        proposals['category'] = state['proposed_category_id']
    return {
        'id': draft.pk, 'revision': draft.revision, 'status': draft.status,
        'step': state.get('step', 'awaiting_image'), 'currency': draft.currency,
        'data': _preview_data(draft), 'extracted_data': draft.extracted_data,
        'proposals': {key: value for key, value in proposals.items() if key not in (state.get('reviewed_fields') or [])},
        'messages': state.get('messages', []), 'response': state.get('last_response', ''),
        'missing_fields': state.get('missing_fields', []),
        'ready_for_confirmation': bool(state.get('ready_for_confirmation')) and draft.status == SellerProductDraft.Status.READY,
        'can_publish_saved': draft.status == SellerProductDraft.Status.SAVED and bool(product),
        'categories': list(Category.objects.filter(is_active=True).values('id', 'name')),
        'image_url': reverse('ai_assistant:seller_image', args=[draft.pk]) if draft.uploaded_image or (product and product.images.exists()) else None,
        'busy': bool(draft.operation_token and draft.operation_expires_at and draft.operation_expires_at > timezone.now()),
        'product_url': reverse('products:detail', args=[product.slug]) if product and product.is_active else None,
        'manage_url': reverse('products:manage') if product else None,
        'product_id': draft.created_product_id,
        'product_name': product.name if product else None, 'sku': product.sku if product else None,
    }


def _assert_editable(draft, revision, allow_saved=False):
    if draft.status in {SellerProductDraft.Status.CREATED, SellerProductDraft.Status.CANCELLED} or (draft.status == SellerProductDraft.Status.SAVED and not allow_saved):
        raise DraftConflict('This draft is closed. Start another product draft.')
    if draft.operation_token and draft.operation_expires_at and draft.operation_expires_at > timezone.now():
        raise DraftConflict('This draft is processing a request. Wait a moment and refresh.')
    if isinstance(revision, bool) or not isinstance(revision, int) or revision != draft.revision:
        raise DraftConflict('The draft changed. Refresh and review the latest draft before continuing.')


def _state(draft, action, message='', image=None):
    return {**{k: draft.conversation_state.get(k) for k in STATE_KEYS if k in draft.conversation_state},
            'draft': draft, 'draft_id': draft.pk, 'action': action, 'message': message, 'image': image,
            'confirmed_data': dict(draft.confirmed_data), 'extracted_data': dict(draft.extracted_data),
            'error': None, 'updates': {}, 'product_created': False, 'last_response': ''}


def _save_state(draft, state, message=''):
    history = list(draft.conversation_state.get('messages', []))
    if message:
        history.append({'role': 'user', 'text': message})
    history.append({'role': 'assistant', 'text': state.get('last_response', '')[:4000]})
    draft.confirmed_data = state.get('confirmed_data', draft.confirmed_data)
    draft.extracted_data = state.get('extracted_data', draft.extracted_data)
    draft.conversation_state = {k: state.get(k) for k in STATE_KEYS}
    draft.conversation_state['messages'] = history[-40:]
    if state.get('product_created'):
        draft.created_product_id = state['product_id']
        draft.status = SellerProductDraft.Status.CREATED if state.get('publish') else SellerProductDraft.Status.SAVED
    elif state.get('step') == 'cancelled':
        draft.status = SellerProductDraft.Status.CANCELLED
    elif state.get('step') == 'error':
        draft.status = SellerProductDraft.Status.FAILED
    elif state.get('ready_for_confirmation'):
        draft.status = SellerProductDraft.Status.READY
    elif state.get('awaiting_field') == 'category':
        draft.status = SellerProductDraft.Status.NEEDS_REVIEW
    else:
        draft.status = SellerProductDraft.Status.COLLECTING
    draft.operation_token = ''
    draft.operation_expires_at = None
    draft.revision += 1
    draft.save()
    if draft.images.exists() and draft.extracted_data:
        draft.images.filter(is_primary=True).update(
            ocr_result=draft.extracted_data.get('ocr_result', {}),
            vlm_result=draft.extracted_data.get('vlm_result', {}), fused_data=draft.extracted_data)
    logger.info('Draft updated draft=%s step=%s', draft.pk, state.get('step'))


def _delete_on_commit(storage, name):
    def remove():
        try:
            storage.delete(name)
        except Exception:
            logger.warning('Draft image cleanup failed')
    transaction.on_commit(remove)


def _close_or_confirm(user, draft_id, revision, message, final_action):
    copied_files = []
    try:
        with transaction.atomic():
            draft = owned_draft(user, draft_id, lock=True)
            if final_action in {'publish', 'save'} and draft.status == SellerProductDraft.Status.CREATED:
                return draft
            if final_action == 'save' and draft.status == SellerProductDraft.Status.SAVED:
                return draft
            _assert_editable(draft, revision, allow_saved=final_action == 'publish')
            if final_action in {'publish', 'save'}:
                logger.info('Confirmation received draft=%s', draft.pk)
            state = seller_product_graph.invoke(_state(draft, final_action, message))
            if state.get('error'):
                raise ValidationError(state['last_response'])
            if state.get('product_created') and not draft.created_product_id:
                from apps.products.models import ProductImage
                copied_files = [(row.image.storage, row.image.name) for row in
                                ProductImage.objects.filter(product_id=state['product_id'])]
            if draft.uploaded_image:
                _delete_on_commit(draft.uploaded_image.storage, draft.uploaded_image.name)
                draft.uploaded_image = ''
            for row in draft.images.all():
                if row.image.name:
                    _delete_on_commit(row.image.storage, row.image.name)
                    row.image = ''
                    row.save(update_fields=['image'])
            _save_state(draft, state, message)
        return draft
    except Exception:
        # Product service handles its own failures; this also covers failure to
        # save the authoritative draft after the product service succeeded.
        copied_files = copied_files or getattr(locals().get('draft'), '_product_files', [])
        for storage, name in copied_files:
            try:
                storage.delete(name)
            except OSError:
                logger.warning('Product image rollback cleanup failed')
        raise


def _begin_turn(user, draft_id, revision, image):
    """Lease the draft and record the private image with rollback cleanup."""
    token = uuid.uuid4().hex
    new_file = None
    try:
        with transaction.atomic():
            draft = owned_draft(user, draft_id, lock=True)
            _assert_editable(draft, revision)
            draft.operation_token = token
            budget = (settings.AI_IMAGE_BUDGET + settings.SELLER_DESCRIPTION_TIMEOUT if image
                      else max(settings.OLLAMA_TIMEOUT * 2, settings.SELLER_DESCRIPTION_TIMEOUT))
            draft.operation_expires_at = timezone.now() + timedelta(seconds=budget + 15)
            if image is not None:
                old_name = draft.uploaded_image.name
                old_storage = draft.uploaded_image.storage
                draft.uploaded_image.save(image.name, image, save=False)
                new_file = (draft.uploaded_image.storage, draft.uploaded_image.name)
                if old_name:
                    _delete_on_commit(old_storage, old_name)
                for old_row in draft.images.all():
                    if old_row.image.name and old_row.image.name != old_name:
                        _delete_on_commit(old_row.image.storage, old_row.image.name)
                draft.images.all().delete()
                SellerProductDraftImage.objects.create(draft=draft, image=draft.uploaded_image.name, position=0, is_primary=True)
                replacement = bool(draft.extracted_data and draft.conversation_state.get('manual_fields'))
                reviewed = draft.conversation_state.get('manual_fields') or []
                draft.confirmed_data = {field:value for field,value in draft.confirmed_data.items() if field in reviewed}
                draft.extracted_data = {}
                draft.conversation_state = {'step': 'analyzing_image', 'messages': draft.conversation_state.get('messages', []),
                                            'reviewed_fields': reviewed,
                                            'manual_fields': reviewed, 'image_review_required': replacement,
                                            'ready_for_confirmation': False}
                draft.status = SellerProductDraft.Status.ANALYZING
                logger.info('Image uploaded draft=%s', draft.pk)
            draft.save()
    except Exception:
        if new_file:
            try:
                new_file[0].delete(new_file[1])
            except OSError:
                logger.warning('New draft image rollback cleanup failed')
        raise
    return draft, token


def process_turn(user, draft_id, *, action, revision, message='', image=None, review_values=None, notes=''):
    normalized = message.lower().strip().rstrip('.!')
    explicit_confirmation = action in {'confirm', 'publish'} or (action == 'chat' and normalized in CONFIRMATIONS)
    explicit_save = action == 'save' or (action == 'chat' and normalized in SAVE_REQUESTS)
    start_over = action == 'chat' and normalized in {'start over', 'restart', 'new product'}
    explicit_cancel = action == 'cancel' or (action == 'chat' and normalized in {'cancel', 'cancel draft', 'discard'}) or start_over
    if explicit_confirmation or explicit_save or explicit_cancel:
        final_action = 'publish' if explicit_confirmation else ('save' if explicit_save else 'cancel')
        _close_or_confirm(user, draft_id, revision, message, final_action)
        return start_draft(user) if start_over else owned_draft(user, draft_id)

    draft, token = _begin_turn(user, draft_id, revision, image)
    try:
        state = seller_product_graph.invoke({**_state(draft, action, message, image),
                                             'review_values': review_values or {}, 'notes': notes})
    except Exception as exc:
        logger.warning('Draft processing failure draft=%s kind=%s', draft_id, type(exc).__name__)
        state = _state(draft, action)
        state.update(step='error', ready_for_confirmation=False,
                     last_response='I could not process that request. Your draft is saved; retry or enter the details manually.')
    with transaction.atomic():
        current = owned_draft(user, draft_id, lock=True)
        if current.operation_token != token:
            raise DraftConflict('A newer request replaced this one. Refresh the draft.')
        _save_state(current, state, message or ('Uploaded a product image.' if image else ''))
    current = owned_draft(user, draft_id)
    current.generated_description = state.get('generated_description')
    current.review_error = state.get('error') == 'validation'
    return current
