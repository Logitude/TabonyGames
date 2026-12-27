from django.conf import settings
from django.shortcuts import render, redirect
from django.contrib.auth import login, authenticate
from django.contrib.sites.models import Site
from django.core.mail import send_mail
from django.contrib.auth.decorators import login_required
from django.contrib.auth import logout
from django.contrib import messages
from django.http import HttpResponse

from Nations.models import NationsPreferences
from Nations.forms import NationsPreferencesForm
from Games.forms import UserCreationFormWithEmail, ProfileSettings

import logging

logger = logging.getLogger(__name__)

def home(request):
    return render(request, 'home.html')

def welcome(user):
    hostname = Site.objects.get_current().domain
    subject = 'Welcome to Tabony Games!'
    body = f"""\
Welcome, {user.username}!

You now have an account at https://{hostname} where you can play the board game(s) that Charles J. Tabony (Logitude) has implemented.

Enjoy!
"""
    send_mail(subject, body, None, [user.email])

def inform_me(user):
    subject = 'New registration at Tabony Games!'
    body = f"""\
{user.username} signed up!
"""
    send_mail(subject, body, None, [settings.HELP_EMAIL])

def sign_up(request):
    if request.method == 'POST':
        form = UserCreationFormWithEmail(request.POST)
        if form.is_valid():
            form.save()
            username = form.cleaned_data.get('username')
            password = form.cleaned_data.get('password1')
            user = authenticate(username=username, password=password)
            login(request, user)
            for send in (welcome, inform_me):
                try:
                    send(user)
                except Exception:
                    logger.exception('Sign-up email %s for %s failed.', send.__name__, username)
            return redirect('home')
    else:
        form = UserCreationFormWithEmail()
    return render(request, 'registration/signup.html', {
        'form': form
    })

@login_required
def log_out(request):
    logout(request)
    return redirect('home')

@login_required
def profile(request):
    if request.method == 'POST':
        form = ProfileSettings(request.POST)
        nations_form = NationsPreferencesForm(request.POST)
        if form.is_valid() and nations_form.is_valid():
            user = request.user
            user.turn_notification_emails = form.cleaned_data.get('turn_notification_emails')
            user.dark_mode = form.cleaned_data.get('dark_mode')
            user.save()
            nations_preferences = NationsPreferences.objects.get_or_create(player=request.user)[0]
            nations_preferences.colors = nations_form.cleaned_data.get('colors')
            nations_preferences.symbols = nations_form.cleaned_data.get('symbols')
            nations_preferences.save()
            messages.success(request, 'Successfully updated settings.')
            return redirect('profile')
    else:
        nations_preferences = NationsPreferences.objects.get_or_create(player=request.user)[0]
        form = ProfileSettings(instance=request.user)
        nations_form = NationsPreferencesForm(instance=nations_preferences)
    return render(request, 'registration/profile.html', {
        'help_email_address': settings.HELP_EMAIL,
        'form': form,
        'nations_form': nations_form
    })

if settings.IN_PRODUCTION:
    def protected_static(request, path):
        response = HttpResponse(status=200)
        del response['Content-Type']
        response['X-Accel-Redirect'] = '/static/protected_files/' + path
        return response
