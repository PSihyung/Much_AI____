from django.urls import path
from . import views

app_name = "asset"

urlpatterns = [
    path("", views.home, name="home"),
    path("assess/", views.assess, name="assess"),  # POST 처리
    path("demo-login/", views.demo_login, name="demo_login"),  # POST
    path("assess-mydata/", views.assess_mydata, name="assess_mydata"),  # POST
    path("assessments/", views.assessment_list, name="assessment_list"),
    path("assessments/<int:pk>/", views.assessment_detail, name="assessment_detail"),
]
