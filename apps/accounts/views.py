from django.conf import settings
from django.shortcuts import render, redirect, get_object_or_404
from django.contrib.auth import login, authenticate, logout
from django.contrib.auth.decorators import login_required
from django.contrib import messages
from django.utils import timezone
from django.urls import reverse
from django.views.decorators.cache import never_cache
from django.utils.http import url_has_allowed_host_and_scheme
from django.db import IntegrityError, transaction
from django.core.mail import EmailMessage
import secrets
import smtplib
from apps.companies.models import Company
from .models import User, OTP
from .forms import (
    UserRegistrationForm, UserLoginForm, UserProfileForm,
    OTPVerificationForm, ForgotPasswordForm, ResetPasswordForm
)
import logging

logger = logging.getLogger(__name__)

# ============================================
# HELPER FUNCTIONS
# ============================================

def generate_otp():
    """Generate a 6-digit OTP"""
    return f"{secrets.randbelow(1_000_000):06d}"

def send_otp_email(user, otp_code, purpose='verification'):
    """Send a one-time code to the account email address."""
    if (
        settings.EMAIL_BACKEND == 'django.core.mail.backends.smtp.EmailBackend'
        and not (settings.EMAIL_HOST_USER and settings.EMAIL_HOST_PASSWORD)
    ):
        logger.error("SMTP email is not configured; set EMAIL_HOST_USER and EMAIL_HOST_PASSWORD.")
        return False

    if purpose == 'verification':
        subject = 'Vendora - Email Verification OTP'
        action = 'verify your email address'
    else:
        subject = 'Vendora - Password Reset OTP'
        action = 'reset your password'

    message = f"""Hello {user.get_full_name() or user.email},

Use this code to {action}: {otp_code}

This code expires in 10 minutes. If you did not request it, you can ignore this email.

Vendora Team
"""
    try:
        email = EmailMessage(
            subject=subject,
            body=message,
            from_email=settings.DEFAULT_FROM_EMAIL,
            to=[user.email],
        )
        return email.send(fail_silently=False) == 1
    except (OSError, smtplib.SMTPException) as error:
        logger.error("One-time code email failed; check SMTP connectivity and credentials (%s).", error)
        return False


class EmailDeliveryError(Exception):
    """Raised when an account email could not be delivered."""

def get_redirect_url(user):
    """Get the appropriate redirect URL based on user role."""
    role_redirects = {
        'admin': 'dashboard:admin',
        'company': 'dashboard:company',
        'seller': 'dashboard:seller',
        'retailer': 'dashboard:retailer',
        'customer': 'dashboard:customer',
    }
    return reverse(role_redirects.get(user.role, 'dashboard:index'))


def create_company_profile(user, form_data=None):
    """Create or get company profile for a user"""
    try:
        company, created = Company.objects.get_or_create(
            user=user,
            defaults={
                'name': form_data.get('company_name', user.email.split('@')[0]) if form_data else user.email.split('@')[0],
                'email': user.email,
                'phone': form_data.get('company_phone', '') if form_data else '',
                'address': form_data.get('company_address', '') if form_data else '',
                'website': form_data.get('company_website', '') if form_data else '',
                'registration_number': f"REG-{user.id:06d}",
                'is_active': True
            }
        )
        return company
    except IntegrityError:
        return Company.objects.get(user=user)
    except Exception as e:
        print(f"Error creating company: {e}")
        return None


# ============================================
# AUTHENTICATION VIEWS
# ============================================

def register(request):
    """User registration view"""
    if request.user.is_authenticated:
        return redirect('core:home')
    
    if request.method == 'POST':
        form = UserRegistrationForm(request.POST, request.FILES)
        if form.is_valid():
            try:
                with transaction.atomic():
                    user = form.save(commit=False)
                    user.first_name = form.cleaned_data['first_name']
                    user.last_name = form.cleaned_data['last_name']
                    user.is_active = True
                    user.email_verified = False
                    user.is_approved = False
                    user.set_password(form.cleaned_data['password'])
                    user.save()

                    if user.role == 'company':
                        create_company_profile(user, form.cleaned_data)

                    otp_code = generate_otp()
                    OTP.objects.create(
                        user=user,
                        code=otp_code,
                        expires_at=timezone.now() + timezone.timedelta(minutes=10)
                    )
                    if not send_otp_email(user, otp_code, 'verification'):
                        raise EmailDeliveryError

                request.session['pending_user_id'] = user.id
                messages.success(request, 'Registration successful. Enter the verification code sent to your email.')
                return redirect('accounts:verify_otp')
            except EmailDeliveryError:
                logger.error("Registration email could not be delivered.")
                messages.error(
                    request,
                    'We could not send a verification email. Check your SMTP settings and try again.',
                )
            except IntegrityError:
                form.add_error('email', 'An account with this email already exists.')

        else:
            for field, errors in form.errors.items():
                for error in errors:
                    messages.error(request, f'{field}: {error}')
    else:
        form = UserRegistrationForm()
    
    return render(request, 'accounts/register.html', {
        'form': form,
    })


def verify_otp(request):
    """OTP verification view"""
    user_id = request.session.get('pending_user_id')
    if not user_id:
        messages.warning(request, 'Please login or register first.')
        return redirect('accounts:login')
    
    user = get_object_or_404(User, id=user_id)
    
    # If already verified, redirect
    if user.email_verified:
        if user.is_approved:
            del request.session['pending_user_id']
            messages.info(request, 'Email already verified. Please login.')
            return redirect('accounts:login')
        messages.info(request, 'Your email is verified and your account is awaiting admin approval.')
        return redirect('accounts:pending_approval')
    
    if request.method == 'POST':
        form = OTPVerificationForm(request.POST)
        if form.is_valid():
            otp_code = form.cleaned_data['otp']
            otp = OTP.objects.filter(
                user=user,
                code=otp_code,
                is_used=False,
                expires_at__gt=timezone.now()
            ).first()

            if otp:
                otp.is_used = True
                otp.save(update_fields=['is_used'])
                user.email_verified = True
                user.save(update_fields=['email_verified'])
                messages.success(request, 'Email verified. Your account is now waiting for admin approval.')
                return redirect('accounts:pending_approval')
            messages.error(request, 'Invalid or expired OTP. Please try again.')
    else:
        form = OTPVerificationForm()
    
    return render(request, 'accounts/verify_otp.html', {
        'form': form,
        'email': user.email,
    })


def resend_otp(request):
    """Resend OTP to user"""
    user_id = request.session.get('pending_user_id')
    if not user_id:
        messages.warning(request, 'Session expired. Please register again.')
        return redirect('accounts:register')
    
    user = get_object_or_404(User, id=user_id)
    if user.email_verified:
        messages.info(request, 'This email is already verified.')
        return redirect('accounts:login')

    try:
        with transaction.atomic():
            OTP.objects.filter(user=user, is_used=False).update(is_used=True)
            otp_code = generate_otp()
            OTP.objects.create(
                user=user,
                code=otp_code,
                expires_at=timezone.now() + timezone.timedelta(minutes=10)
            )
            if not send_otp_email(user, otp_code, 'verification'):
                raise EmailDeliveryError
    except EmailDeliveryError:
        logger.error("Verification email could not be resent.")
        messages.error(request, 'We could not send the verification email. Please try again later.')
        return redirect('accounts:verify_otp')

    messages.success(request, 'A new verification code has been sent to your email.')
    return redirect('accounts:verify_otp')


def pending_approval(request, user_id=None):
    """Show pending approval status page"""
    user = None
    
    # Get user by ID from URL
    if user_id:
        user = get_object_or_404(User, id=user_id)
    
    # Get user from session
    if not user:
        session_user_id = request.session.get('pending_user_id')
        if session_user_id:
            user = get_object_or_404(User, id=session_user_id)
    
    # Get current logged-in user
    if not user and request.user.is_authenticated:
        user = request.user
    
    if not user:
        return redirect('accounts:login')
    
    # If user is already approved, redirect to login
    if user.is_approved:
        if 'pending_user_id' in request.session:
            del request.session['pending_user_id']
        messages.success(request, '✅ Your account has been approved! You can now log in.')
        return redirect('accounts:login')
    
    # If email not verified, redirect to OTP
    if not user.email_verified:
        request.session['pending_user_id'] = user.id
        messages.warning(request, 'Please verify your email first.')
        return redirect('accounts:verify_otp')
    
    return render(request, 'accounts/pending_approval.html', {'pending_user': user})


@never_cache
def login_view(request):
    """Login view"""
    if request.user.is_authenticated:
        return redirect('core:home')
    
    if request.method == 'POST':
        form = UserLoginForm(request.POST)
        if form.is_valid():
            email = form.cleaned_data['email'].lower().strip()
            password = form.cleaned_data['password']
            remember_me = form.cleaned_data.get('remember_me', False)

            user = authenticate(request, email=email, password=password)
            
            if user:
                # Check account status
                if not user.email_verified:
                    request.session['pending_user_id'] = user.id
                    messages.error(request, '⚠️ Please verify your email first. Check your inbox for OTP.')
                    return redirect('accounts:verify_otp')

                if not user.is_approved:
                    request.session['pending_user_id'] = user.id
                    messages.warning(request, 'Your email is verified. Your account is waiting for admin approval.')
                    return redirect('accounts:pending_approval')
                
                if not user.is_active:
                    messages.error(request, '🚫 Your account has been deactivated. Contact support.')
                    return redirect('accounts:login')
                
                # Login successful
                login(request, user)
                
                # Set session expiry if remember me
                if not remember_me:
                    request.session.set_expiry(0)  # Browser close = logout
                else:
                    request.session.set_expiry(1209600)  # 2 weeks
                
                messages.success(request, f'👋 Welcome back, {user.get_full_name() or user.email}!')
                
                # Honor a safe return URL, otherwise open the user's dashboard.
                next_url = request.GET.get('next', '')
                if next_url and url_has_allowed_host_and_scheme(
                    next_url,
                    allowed_hosts={request.get_host()},
                    require_https=request.is_secure(),
                ):
                    return redirect(next_url)
                return redirect(get_redirect_url(user))
            else:
                messages.error(request, '❌ Invalid email or password.')
    else:
        form = UserLoginForm()
    
    return render(request, 'accounts/login.html', {
        'form': form,
    })


@login_required
def logout_view(request):
    """Logout view"""
    logout(request)
    messages.success(request, '👋 You have been logged out successfully.')
    return redirect('core:home')


# ============================================
# PASSWORD MANAGEMENT
# ============================================

def forgot_password(request):
    """Forgot password - send OTP"""
    if request.user.is_authenticated:
        return redirect('dashboard:index')
    
    if request.method == 'POST':
        form = ForgotPasswordForm(request.POST)
        if form.is_valid():
            email = form.cleaned_data['email'].lower().strip()
            
            try:
                user = User.objects.get(email=email)

                with transaction.atomic():
                    OTP.objects.filter(user=user, is_used=False).update(is_used=True)
                    otp_code = generate_otp()
                    OTP.objects.create(
                        user=user,
                        code=otp_code,
                        expires_at=timezone.now() + timezone.timedelta(minutes=10)
                    )
                    if not send_otp_email(user, otp_code, 'reset'):
                        raise EmailDeliveryError

                request.session['reset_user_id'] = user.id
                messages.success(request, 'A password reset code has been sent to your email.')
                return redirect('accounts:reset_password')
            except User.DoesNotExist:
                # Don't reveal if email exists (security)
                messages.error(request, '❌ No account found with this email address.')
            except EmailDeliveryError:
                logger.error("Password reset email could not be delivered.")
                messages.error(request, 'We could not send a password reset email. Please try again later.')
    else:
        form = ForgotPasswordForm()
    
    return render(request, 'accounts/forgot_password.html', {'form': form})


def reset_password(request):
    """Reset password with OTP"""
    user_id = request.session.get('reset_user_id')
    if not user_id:
        messages.warning(request, 'Session expired. Please request a new password reset.')
        return redirect('accounts:forgot_password')
    
    user = get_object_or_404(User, id=user_id)
    
    if request.method == 'POST':
        form = ResetPasswordForm(request.POST)
        if form.is_valid():
            otp_code = form.cleaned_data['otp']
            new_password = form.cleaned_data['new_password']
            
            otp = OTP.objects.filter(
                user=user,
                code=otp_code,
                is_used=False,
                expires_at__gt=timezone.now()
            ).first()

            if otp:
                with transaction.atomic():
                    otp.is_used = True
                    otp.save(update_fields=['is_used'])
                    user.set_password(new_password)
                    user.save(update_fields=['password'])

                # Clear session
                if 'reset_user_id' in request.session:
                    del request.session['reset_user_id']
                if 'reset_otp' in request.session:
                    del request.session['reset_otp']
                
                messages.success(request, '✅ Password reset successfully! Please login with your new password.')
                return redirect('accounts:login')
            else:
                messages.error(request, '❌ Invalid or expired OTP. Please try again.')
    else:
        form = ResetPasswordForm()
    
    return render(request, 'accounts/reset_password.html', {
        'form': form,
        'email': user.email,
    })


# ============================================
# PROFILE MANAGEMENT
# ============================================

@login_required
def profile(request):
    """User profile view"""
    company = getattr(request.user, 'company_profile', None)
    
    if request.method == 'POST':
        form = UserProfileForm(request.POST, request.FILES, instance=request.user)
        company_form = None
        if company:
            from apps.companies.forms import CompanyForm
            company_form = CompanyForm(request.POST, request.FILES, instance=company)
            
        if form.is_valid() and (not company_form or company_form.is_valid()):
            form.save()
            if company_form:
                company_form.save()
            messages.success(request, '✅ Profile updated successfully!')
            return redirect('accounts:profile')
    else:
        form = UserProfileForm(instance=request.user)
        company_form = None
        if company:
            from apps.companies.forms import CompanyForm
            company_form = CompanyForm(instance=company)
    
    context = {
        'form': form,
        'company_form': company_form,
        'profile_user': request.user,
        'company': company,
        'seller': getattr(request.user, 'seller_profile', None),
    }
    
    return render(request, 'accounts/profile.html', context)
