from django.conf import settings
from django.utils.functional import SimpleLazyObject

from Nations.views import number_of_turns as nations_turns

def in_production(request):
    return {'IN_PRODUCTION': settings.IN_PRODUCTION}

def turns(request):
    def nations_turns_wrapper():
        return {'Nations': nations_turns(request.user)}

    return {'turns': SimpleLazyObject(nations_turns_wrapper)}
