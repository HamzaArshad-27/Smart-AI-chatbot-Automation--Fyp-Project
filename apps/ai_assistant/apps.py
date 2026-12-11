from django.apps import AppConfig


class AiAssistantConfig(AppConfig):
    default_auto_field = "django.db.models.BigAutoField"
    name = "apps.ai_assistant"
    verbose_name = "AI Assistant"

    def ready(self):
        from django.conf import settings

        if settings.OCR_ENABLED:
            from .services.ocr_service import prepare_ocr

            prepare_ocr()
