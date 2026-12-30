from django.contrib import admin
from django.urls import path, include
from rest_framework_simplejwt.views import TokenObtainPairView, TokenRefreshView
from .health import liveness, readiness

handler500 = 'core.handler500.server_error'

urlpatterns = [
    path('health/', readiness, name='health-readiness'),
    path('health/live/', liveness, name='health-liveness'),
    path('admin/', admin.site.urls),
    path('api/auth/', include('users.urls')),
    path('api/', include('characters.urls')),
    path('api/', include('generation.urls')),
    path('api/token/', TokenObtainPairView.as_view(), name='token_obtain_pair'),
    path('api/token/refresh/', TokenRefreshView.as_view(), name='token_refresh'),
    path('api/evaluation/', include('evaluation.urls')), 
    path('api/examples/', include('examples.urls')),
    path('api/activity/', include('activity.urls')),
]
