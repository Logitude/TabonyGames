from django.conf import settings

def in_production(request):
    return {'IN_PRODUCTION': settings.IN_PRODUCTION}
