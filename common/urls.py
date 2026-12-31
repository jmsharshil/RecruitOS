from django.urls import path
from .views import ExportFormatsView, EmailSuggestionsView

urlpatterns = [
    path('export-formats/', ExportFormatsView.as_view(), name='export-formats'),
    path('email-suggestions/', EmailSuggestionsView.as_view(), name='email-suggestions'),
]
