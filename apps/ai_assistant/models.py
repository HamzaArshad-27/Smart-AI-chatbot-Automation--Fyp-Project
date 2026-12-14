from django.conf import settings
from django.db import models

from apps.products.models import Product
from apps.ai_assistant.services.draft_images import draft_storage


class ChatHistory(models.Model):
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="ai_chat_history",
    )
    message = models.TextField()
    response = models.TextField()
    context_used = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "ai_chat_history"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "-created_at"]),
        ]

    def __str__(self):
        return f"{self.user.email} @ {self.created_at:%Y-%m-%d %H:%M}"


class UserProductInterest(models.Model):
    INTEREST_CHOICES = [
        ("view", "View"),
        ("like", "Like"),
        ("dislike", "Dislike"),
    ]

    user = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.CASCADE,
        related_name="product_interests",
    )
    product = models.ForeignKey(
        Product,
        on_delete=models.CASCADE,
        related_name="user_interests",
    )
    interest_type = models.CharField(max_length=10, choices=INTEREST_CHOICES)
    weight = models.FloatField(default=1.0)
    metadata = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "user_product_interests"
        ordering = ["-created_at"]
        indexes = [
            models.Index(fields=["user", "interest_type"]),
            models.Index(fields=["product", "interest_type"]),
        ]

    def __str__(self):
        return f"{self.user.email} -> {self.product_id} ({self.interest_type})"


class SellerProductDraft(models.Model):
    class Status(models.TextChoices):
        UPLOADED = 'uploaded', 'Uploaded'
        ANALYZING = 'analyzing', 'Analyzing'
        NEEDS_REVIEW = 'needs_review', 'Needs review'
        COLLECTING = 'collecting_information', 'Collecting information'
        READY = 'ready_for_confirmation', 'Ready for confirmation'
        CREATED = 'created', 'Created'
        SAVED = 'saved_as_product_draft', 'Saved as product draft'
        CANCELLED = 'cancelled', 'Cancelled'
        FAILED = 'failed', 'Failed'

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='seller_product_drafts')
    seller = models.ForeignKey('companies.Seller', on_delete=models.CASCADE, related_name='product_drafts')
    company = models.ForeignKey('companies.Company', on_delete=models.CASCADE, related_name='product_drafts')
    uploaded_image = models.FileField(upload_to='seller_drafts/', storage=draft_storage, blank=True)
    extracted_data = models.JSONField(default=dict, blank=True)
    confirmed_data = models.JSONField(default=dict, blank=True)
    conversation_state = models.JSONField(default=dict, blank=True)
    status = models.CharField(max_length=30, choices=Status.choices, default=Status.UPLOADED)
    currency = models.CharField(max_length=10, default='USD')
    created_product = models.ForeignKey(Product, null=True, blank=True, on_delete=models.SET_NULL, related_name='ai_drafts')
    revision = models.PositiveIntegerField(default=0)
    operation_token = models.CharField(max_length=32, blank=True)
    operation_expires_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-updated_at']
        indexes = [models.Index(fields=['user', 'status'])]


class SellerProductDraftImage(models.Model):
    draft = models.ForeignKey(SellerProductDraft, on_delete=models.CASCADE, related_name='images')
    image = models.FileField(upload_to='seller_drafts/', storage=draft_storage)
    position = models.PositiveIntegerField(default=0)
    is_primary = models.BooleanField(default=False)
    ocr_result = models.JSONField(default=dict, blank=True)
    vlm_result = models.JSONField(default=dict, blank=True)
    fused_data = models.JSONField(default=dict, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['position', 'id']
        constraints = [
            models.UniqueConstraint(fields=['draft', 'position'], name='unique_ai_draft_image_position'),
            models.UniqueConstraint(fields=['draft'], condition=models.Q(is_primary=True), name='unique_ai_draft_primary_image'),
        ]


class UserChatPreference(models.Model):
    """Track user preferences for personalization"""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='chat_preferences')
    category = models.CharField(max_length=100, blank=True, null=True)
    keyword = models.CharField(max_length=200, blank=True, null=True)
    viewed_products = models.ManyToManyField(Product, blank=True, related_name='viewed_by')
    interest_score = models.FloatField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = 'user_chat_preferences'
        indexes = [
            models.Index(fields=['user', 'category'], name='user_chat_p_user_id_bb138b_idx'),
            models.Index(fields=['user', 'keyword'], name='user_chat_p_user_id_5a1bf3_idx'),
        ]

class UserRecommendation(models.Model):
    """Store product recommendations for users"""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name='recommendations')
    product = models.ForeignKey(Product, on_delete=models.CASCADE, related_name='recommended_to')
    reason = models.CharField(max_length=255, blank=True)
    clicked = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = 'user_recommendations'
