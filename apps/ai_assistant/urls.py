from django.urls import path

from apps.ai_assistant import views
from apps.ai_assistant import seller_views

app_name = "ai_assistant"

urlpatterns = [
    path('seller/product/', seller_views.assistant_page, name='seller_assistant'),
    path('seller/product/start/', seller_views.start_api, name='seller_start'),
    path('seller/product/upload/', seller_views.upload_api, name='seller_upload'),
    path('seller/product/chat/', seller_views.chat_api, name='seller_chat'),
    path('seller/product/draft/', seller_views.draft_api, name='seller_draft'),
    path('seller/product/confirm/', seller_views.confirm_api, name='seller_confirm'),
    path('seller/product/save/', seller_views.save_api, name='seller_save'),
    path('seller/product/publish/', seller_views.publish_api, name='seller_publish'),
    path('seller/product/cancel/', seller_views.cancel_api, name='seller_cancel'),
    path('seller/product/image/<int:draft_id>/', seller_views.image_api, name='seller_image'),
    path("chat/", views.chat_api, name="chat"),
    path("interest/", views.track_interest_api, name="track_interest"),
    path("data/refresh/", views.refresh_data_api, name="refresh_data"),  # For manual refresh
    path("data/stats/", views.get_stats_api, name="get_stats"),  # Get website stats
]
