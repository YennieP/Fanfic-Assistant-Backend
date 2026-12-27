from django.urls import path
from .views import EvaluateView, FeedbackView, OverallRatingView, RateView

urlpatterns = [
    path('score/', EvaluateView.as_view()),
    path('score/<uuid:pk>/rate/', RateView.as_view()),
    path('score/<uuid:pk>/overall-rating/', OverallRatingView.as_view()),
    path('score/<uuid:pk>/feedback/', FeedbackView.as_view()),
]